from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import uuid

import pg8000.dbapi

from database import DatabaseUnavailable, connect_postgres, postgres_config, quote_identifier


class PrimarySelectionTests(unittest.TestCase):
    def test_chat_writes_notify_only_on_commit_and_other_writes_stay_silent(self):
        from database import CHANGE_CHANNEL, PostgresConnection

        def run(statements, fail=False):
            raw = MagicMock()
            calls = raw.cursor.return_value.execute.call_args_list
            try:
                with PostgresConnection(raw) as db:
                    for statement in statements:
                        db.execute(statement)
                    if fail:
                        raise RuntimeError("synthetic")
            except RuntimeError:
                pass
            notified = [call for call in calls if "pg_notify" in call.args[0]]
            return notified, raw

        notified, raw = run(["INSERT INTO events (id) VALUES (?)", "UPDATE sessions SET last_seen=?"])
        self.assertEqual([call.args for call in notified], [("SELECT pg_notify(?, '')", (CHANGE_CHANNEL,))])
        raw.commit.assert_called_once()
        for statement in ("  update chat_typing SET text=?", "DELETE FROM thread_tags WHERE tag=?",
                          "UPDATE chats SET status=?"):
            self.assertEqual(len(run([statement])[0]), 1, statement)
        for statement in ("UPDATE sessions SET last_seen=?", "UPDATE agent_status_history SET observed_until=?",
                          "SELECT * FROM events", "INSERT INTO website_pages(url) VALUES (?)"):
            self.assertEqual(run([statement])[0], [], statement)
        notified, raw = run(["INSERT INTO events (id) VALUES (?)"], fail=True)
        self.assertEqual(notified, [])
        raw.rollback.assert_called_once()

    def test_bounded_write_lock_resets_timeout_and_tracks_only_committed_writes(self):
        from database import COMMITTED_WRITES, WRITE_LOCK, PostgresConnection

        raw = MagicMock()
        db = PostgresConnection(raw)
        db.write_wait_ms = 2000
        commits = []
        token = COMMITTED_WRITES.set(commits)
        try:
            with db:
                db.begin_write()
                db.execute("SELECT 1")
            self.assertEqual(commits, [])
            self.assertEqual([call.args for call in raw.cursor.return_value.execute.call_args_list[:3]], [
                ("SET LOCAL lock_timeout = '2000ms'", ()),
                ("SELECT pg_advisory_xact_lock(?)", (WRITE_LOCK,)),
                ("SET LOCAL lock_timeout TO DEFAULT", ())])
            with self.assertRaises(RuntimeError), db:
                db.execute("UPDATE sessions SET last_seen=?", (1,))
                raise RuntimeError("synthetic")
            self.assertEqual(commits, [])
            with db:
                db.execute(" insert into sessions(id) VALUES (?)", ("synthetic",))
            self.assertEqual(commits, [True])
        finally:
            COMMITTED_WRITES.reset(token)

    def test_commit_waits_for_quorum_longer_than_socket_timeout_then_restores_it(self):
        import socket
        from database import COMMIT_WAIT_SECONDS, PostgresConnection

        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        left.settimeout(10)
        raw = MagicMock()
        raw._usock = left
        during = []
        raw.commit.side_effect = lambda: during.append(left.gettimeout())
        with PostgresConnection(raw) as db:
            db.execute("UPDATE sessions SET last_seen=?", (1,))
        self.assertEqual(during, [COMMIT_WAIT_SECONDS])
        self.assertEqual(left.gettimeout(), 10)
        self.assertGreater(COMMIT_WAIT_SECONDS, 26)

        raw.commit.side_effect = TimeoutError("synthetic")
        with self.assertRaises(TimeoutError), PostgresConnection(raw):
            pass
        self.assertEqual(left.gettimeout(), 10)

    def setUp(self):
        self.cache = patch.dict("database._PREFERRED_HOSTS", {}, clear=True)
        self.cache.start()
        self.addCleanup(self.cache.stop)
        self.connections = patch("database._IDLE_CONNECTIONS", [])
        self.connections.start()
        self.addCleanup(self.connections.stop)

    def config(self, **overrides):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "database.json"
        path.write_text(json.dumps({
            "hosts": ["10.0.0.1"], "port": 5440, "database": "postgres",
            "user": "test", "password": "unused-test-value", "timeout": 1, **overrides,
        }))
        return path

    def test_postgres_config_accepts_private_hosts_and_rejects_public_or_loopback_hosts(self):
        for host in ("10.0.0.1", "172.20.0.1", "192.168.1.10"):
            with self.subTest(host=host):
                self.assertEqual(postgres_config(self.config(hosts=[host]))["hosts"], [host])
        for host in ("8.8.8.8", "127.0.0.1", "2001:db8::1", "not-an-ip"):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "Host database"):
                postgres_config(self.config(hosts=[host]))

    def test_reconnects_to_same_primary_when_cached_socket_has_expired(self):
        expired, fresh = MagicMock(), MagicMock()
        for connection in (expired, fresh):
            connection.cursor.return_value.fetchone.return_value = (False, True)
        path = self.config()
        with patch("database.pg8000.dbapi.connect", side_effect=[expired, fresh]) as connect:
            connect_postgres(path).close()
            expired.cursor.return_value.execute.side_effect = pg8000.dbapi.InterfaceError("expired")
            with self.assertLogs("database", level="WARNING"):
                current = connect_postgres(path)
            self.assertIs(current.connection, fresh)
            current.close()
        self.assertEqual(connect.call_count, 2)
        expired.close.assert_called_once()

    def test_cached_primary_is_rejected_if_synchronous_protection_changes(self):
        connection = MagicMock()
        connection.cursor.return_value.fetchone.return_value = (False, True)
        path = self.config()
        with patch("database.pg8000.dbapi.connect", return_value=connection) as connect:
            connect_postgres(path).close()
            connection.cursor.return_value.fetchone.return_value = (False, False)
            with self.assertRaises(DatabaseUnavailable):
                connect_postgres(path)
        connect.assert_called_once()
        connection.close.assert_called_once()

    def test_different_credentials_or_database_cannot_borrow_cached_session(self):
        connections = [MagicMock() for _ in range(3)]
        for connection in connections:
            connection.cursor.return_value.fetchone.return_value = (False, True)
        with patch("database.pg8000.dbapi.connect", side_effect=connections) as connect:
            for index, config in enumerate(({}, {"password": "rotated-test-value"}, {"database": "other_test"})):
                lease = connect_postgres(self.config(**config))
                self.assertIs(lease.connection, connections[index])
                lease.close()
        self.assertEqual(connect.call_count, 3)

    def test_overlapping_borrowers_are_exclusive_and_idle_connections_are_bounded(self):
        connections = [MagicMock() for _ in range(18)]
        for connection in connections:
            connection.cursor.return_value.fetchone.return_value = (False, True)
        path = self.config()
        with patch("database.pg8000.dbapi.connect", side_effect=connections) as connect:
            leases = [connect_postgres(path) for _ in connections]
        self.assertEqual(len({id(lease.connection) for lease in leases}), len(leases))
        for lease in leases:
            lease.close()
        self.assertEqual(sum(connection.close.call_count for connection in connections), 2)
        # Koneksi HA tidak mencoba TLS; pg8000 tidak lagi memuat CA sistem setiap koneksi
        self.assertIs(connect.call_args.kwargs["ssl_context"], False)

    def test_failed_session_reset_discards_connection_and_surfaces_error(self):
        connection = MagicMock()
        connection.autocommit = False
        connection.cursor.return_value.fetchone.return_value = (False, True)
        with patch("database.pg8000.dbapi.connect", return_value=connection):
            lease = connect_postgres(self.config())
        connection.cursor.return_value.execute.side_effect = pg8000.dbapi.ProgrammingError("reset failed")
        with self.assertRaisesRegex(pg8000.dbapi.ProgrammingError, "reset failed"):
            lease.close()
        connection.close.assert_called_once()
        self.assertFalse(connection.autocommit)
        from database import _IDLE_CONNECTIONS
        self.assertEqual(_IDLE_CONNECTIONS, [])

    def test_reuses_connection_without_repeating_driver_initialization(self):
        connection = MagicMock()
        connection.autocommit = False
        connection.cursor.return_value.fetchone.return_value = (False, True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.json"
            path.write_text(json.dumps({
                "hosts": ["10.0.0.1"], "port": 5440, "database": "postgres",
                "user": "test", "password": "unused-test-value", "timeout": 1,
            }))
            with patch("database.pg8000.dbapi.connect", return_value=connection) as connect:
                first = connect_postgres(path)
                first.close()
                second = connect_postgres(path)
                try:
                    self.assertIs(second.connection, connection)
                    connect.assert_called_once()
                    connection.cursor.return_value.execute.assert_any_call("DISCARD ALL")
                    self.assertFalse(connection.autocommit)
                    with self.assertRaises(pg8000.dbapi.InterfaceError):
                        first.execute("SELECT 1")
                finally:
                    second.close()

    def test_reuses_discovery_hint_but_rechecks_role_after_takeover(self):
        first = MagicMock()
        first.cursor.return_value.fetchone.side_effect = [(False, True), (False, True), (True, True)]
        promoted = MagicMock()
        promoted.cursor.return_value.fetchone.return_value = (False, True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.json"
            path.write_text(json.dumps({
                "hosts": ["10.0.0.1", "10.0.0.2"], "port": 5440, "database": "postgres",
                "user": "test", "password": "unused-test-value", "timeout": 1,
            }))
            with patch("database.pg8000.dbapi.connect", side_effect=[
                    pg8000.dbapi.InterfaceError("old host powered off"), first, promoted]) as connect:
                connect_postgres(path).close()
                connect_postgres(path).close()
                connect_postgres(path).close()
        self.assertEqual([call.kwargs["host"] for call in connect.call_args_list],
                         ["10.0.0.1", "10.0.0.2", "10.0.0.1"])
        first.close.assert_called_once()
        promoted.cursor.return_value.fetchone.assert_called_once()

    def test_refuses_a_primary_without_synchronous_commit_protection(self):
        connection = MagicMock()
        connection.cursor.return_value.fetchone.return_value = (False, False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.json"
            path.write_text(json.dumps({
                "hosts": ["10.0.0.1"], "port": 5440, "database": "postgres",
                "user": "test", "password": "unused-test-value", "timeout": 1,
            }))
            with patch("database.pg8000.dbapi.connect", return_value=connection):
                with self.assertRaisesRegex(DatabaseUnavailable, "10.0.0.1"):
                    connect_postgres(path)
        connection.close.assert_called_once()

    def test_closes_connection_when_role_probe_fails_unexpectedly(self):
        connection = MagicMock()
        connection.cursor.return_value.execute.side_effect = pg8000.dbapi.ProgrammingError("probe failed")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.json"
            path.write_text(json.dumps({
                "hosts": ["10.0.0.1"], "port": 5440, "database": "postgres",
                "user": "test", "password": "unused-test-value", "timeout": 1,
            }))
            with patch("database.pg8000.dbapi.connect", return_value=connection):
                with self.assertRaises(pg8000.dbapi.ProgrammingError):
                    connect_postgres(path)
        connection.close.assert_called_once()


@unittest.skipUnless(os.environ.get("CHAT_HA_TEST_CONFIG"), "requires the isolated HA test database")
class PostgresIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.config = Path(os.environ["CHAT_HA_TEST_CONFIG"])
        if json.loads(self.config.read_text())["database"] != "postgres":
            raise RuntimeError("HA integration tests must not use a production chat database.")
        self.schema = "ha_test_" + uuid.uuid4().hex
        self.prefix = quote_identifier(self.schema)
        self.db = connect_postgres(self.config)
        self.db.execute(f"CREATE SCHEMA {self.prefix}")
        self.db.connection.commit()

    def tearDown(self):
        self.db.connection.rollback()
        self.db.execute(f"DROP SCHEMA {self.prefix} CASCADE")
        self.db.connection.commit()
        self.db.close()

    def test_parameter_binding_and_rollback_preserve_values(self):
        table = self.prefix + ".messages"
        with self.db:
            self.db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, content TEXT, data BYTEA, flag INTEGER)")
            self.db.execute(f"INSERT INTO {table} VALUES (?,?,?,?)", (1, "literal ? and ' quote", b"\x00\xff", True))
        with self.assertRaisesRegex(ValueError, "abort"), self.db:
            self.db.execute(f"INSERT INTO {table} VALUES (?,?,?,?)", (2, "not committed", None, False))
            raise ValueError("abort")
        row = self.db.execute(f"SELECT *, '? literal' AS literal FROM {table}").fetchone()
        self.assertEqual(dict(row), {
            "id": 1, "content": "literal ? and ' quote", "data": b"\x00\xff",
            "flag": 1, "literal": "? literal",
        })
        self.assertEqual(self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1)
        aggregate = self.db.execute(
            f"SELECT SUM(CAST(id AS BIGINT)) AS total,EXISTS(SELECT 1 FROM {table}) AS present FROM {table}"
        ).fetchone()
        self.assertEqual(dict(aggregate), {"total": 1, "present": 1})
        self.assertIs(type(aggregate["total"]), int)
        self.assertIs(type(aggregate["present"]), int)

    def test_import_preserves_binary_rows_cursor_gaps_and_mutation_triggers(self):
        from sqlalchemy import create_engine
        from sqlalchemy.engine import URL
        from access_restrictions import ACCESS_SCHEMA
        from postgres_migration import import_snapshot
        from storage import Store
        from trusted_domains import DOMAIN_SCHEMA

        config = json.loads(self.config.read_text())
        host = self.db.execute("SELECT host(inet_server_addr())").fetchone()[0]
        engine = create_engine(URL.create(
            "postgresql+psycopg", username=config["user"], password=config["password"],
            host=host, port=config["port"], database=config["database"]), hide_parameters=True)
        try:
            with tempfile.TemporaryDirectory() as directory:
                source = Store(Path(directory) / "source.sqlite3")
                source.create_agent("CaseUser", "synthetic-only-password", role="admin")
                with source.connect() as db:
                    agent = db.execute("SELECT id FROM agents WHERE name='CaseUser'").fetchone()[0]
                    db.execute(ACCESS_SCHEMA)
                    db.execute(DOMAIN_SCHEMA)
                    db.execute(
                        "INSERT INTO chats(id,customer_token_hash,brand,customer_name,login_id,category,status,"
                        "agent_id,created_at,updated_at) VALUES "
                        "('chat','synthetic','general','Synthetic','test','Pertanyaan umum','active',?,?,?)",
                        (agent, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
                    db.execute(
                        "INSERT INTO threads(id,chat_id,sequence,created_at,customer_name,login_id,category,agent_id) "
                        "VALUES ('thread','chat',1,?,'Synthetic','test','Pertanyaan umum',?)",
                        ("2026-01-01T00:00:00+00:00", agent))
                    db.execute("UPDATE chats SET current_thread_id='thread' WHERE id='chat'")
                    for sequence, event in ((3, "first"), (17, "second")):
                        db.execute(
                            "INSERT INTO events(rowid,id,chat_id,thread_id,author,kind,content,created_at) "
                            "VALUES (?,?,'chat','thread','Synthetic','message',?,?)",
                            (sequence, event, "question ? and ' quote", "2026-01-01T00:00:00+00:00"))
                    db.execute("INSERT INTO files VALUES ('second','image/png',?)", (b"\x00\xffbinary",))
                    trigger = db.execute(
                        "SELECT sql FROM sqlite_master WHERE name='signal_events_insert'").fetchone()[0]
                    db.execute("DROP TRIGGER signal_events_insert")
                    db.execute(trigger.replace("revision+1", "revision+2"))
                with self.assertRaisesRegex(ValueError, "trigger definitions changed"):
                    with engine.begin() as connection:
                        import_snapshot(source.path, connection, schema_name=self.schema)
                with source.connect() as db:
                    db.execute("DROP TRIGGER signal_events_insert")
                    db.execute(trigger)
                with engine.begin() as connection:
                    imported = import_snapshot(source.path, connection, schema_name=self.schema)
                self.assertEqual(imported["events"]["rows"], 2)
                self.assertEqual(imported["files"]["rows"], 1)
                with self.db:
                    self.db.execute(f"SET search_path TO {self.prefix}")
                rows = self.db.execute("SELECT rowid,id FROM events ORDER BY rowid").fetchall()
                self.assertEqual([tuple(row) for row in rows], [(3, "first"), (17, "second")])
                self.assertEqual(self.db.execute("SELECT data FROM files").fetchone()[0], b"\x00\xffbinary")
                revision = self.db.execute("SELECT revision FROM chat_revisions WHERE chat_id='chat'").fetchone()[0]
                with self.db:
                    sequence = self.db.execute(
                        "INSERT INTO events(id,chat_id,thread_id,author,kind,content,created_at) VALUES "
                        "('third','chat','thread','Synthetic','message','next',?) RETURNING rowid",
                        ("2026-01-01T00:00:01+00:00",)).fetchone()[0]
                self.assertEqual(sequence, 18)
                self.assertEqual(
                    self.db.execute("SELECT revision FROM chat_revisions WHERE chat_id='chat'").fetchone()[0],
                    revision + 1)
                with self.db:
                    self.db.execute("UPDATE chats SET status='closed' WHERE id='chat'")
                self.assertEqual(self.db.execute("SELECT status FROM routing_history").fetchone()[0], "closed")
                with self.db, closing(sqlite3.connect(Path(directory) / "restored.sqlite3")) as restored:
                    self.db.backup(restored)
                    self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(restored.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(
                        restored.execute("SELECT rowid,id FROM events ORDER BY rowid").fetchall(),
                        [(3, "first"), (17, "second"), (18, "third")])
                    self.assertEqual(restored.execute("SELECT data FROM files").fetchone()[0], b"\x00\xffbinary")
                with self.assertRaises(pg8000.dbapi.IntegrityError), self.db:
                    self.db.execute(
                        "INSERT INTO agents(id,name,salt,password_hash) VALUES ('duplicate','caseuser',?,'unused')",
                        (b"synthetic",))
        finally:
            engine.dispose()

    def test_write_transactions_serialize_after_a_prior_read(self):
        table = self.prefix + ".counter"
        with self.db:
            self.db.execute(f"CREATE TABLE {table} (value INTEGER NOT NULL)")
            self.db.execute(f"INSERT INTO {table} VALUES (0)")
        entered, finished = threading.Event(), threading.Event()
        failures = []

        def increment():
            other = connect_postgres(self.config)
            try:
                other.execute(f"SELECT value FROM {table}").fetchone()
                entered.set()
                with other:
                    other.begin_write()
                    value = other.execute(f"SELECT value FROM {table}").fetchone()[0]
                    other.execute(f"UPDATE {table} SET value=?", (value + 1,))
            except Exception as error:
                failures.append(error)
            finally:
                other.close()
                finished.set()

        self.db.begin_write()
        self.db.execute(f"UPDATE {table} SET value=1")
        thread = threading.Thread(target=increment)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(finished.wait(0.1))
        finally:
            self.db.connection.commit()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        if failures:
            raise failures[0]
        self.assertEqual(self.db.execute(f"SELECT value FROM {table}").fetchone()[0], 2)

    def test_lock_yielding_transaction_releases_a_writer_before_deadlock_detection(self):
        from database import LockUnavailable

        with self.db:
            self.db.execute(f"SET search_path TO {self.prefix}")
            self.db.execute("CREATE TABLE chat_revisions (chat_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
            self.db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, chat_id TEXT NOT NULL)")
            self.db.execute("CREATE TABLE chat_typing (thread_id TEXT, actor_id TEXT, chat_id TEXT NOT NULL, "
                            "PRIMARY KEY(thread_id,actor_id))")
            self.db.execute(
                "CREATE FUNCTION signal() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN "
                "INSERT INTO chat_revisions VALUES(CASE WHEN TG_OP='DELETE' THEN OLD.chat_id ELSE NEW.chat_id END,1) "
                "ON CONFLICT(chat_id) DO UPDATE SET revision=chat_revisions.revision+1; RETURN NULL; END $$")
            for table in ("events", "chat_typing"):
                self.db.execute(f"CREATE TRIGGER signal_{table} AFTER INSERT OR DELETE ON {table} "
                                "FOR EACH ROW EXECUTE FUNCTION signal()")
            self.db.execute("INSERT INTO chat_typing VALUES ('thread','agent','chat')")
        typing_waiting, outcome = threading.Event(), []

        def stop_typing():
            other = connect_postgres(self.config)
            try:
                with other:
                    other.execute(f"SET search_path TO {self.prefix}")
                with other:
                    other.yield_locks(100)
                    typing_waiting.set()
                    other.execute("DELETE FROM chat_typing WHERE thread_id='thread' AND actor_id='agent'")
                outcome.append("committed")
            except LockUnavailable:
                outcome.append("yielded")
            finally:
                other.close()

        thread = threading.Thread(target=stop_typing)
        with self.db:
            # Urutan kirim pesan: event mengunci chat_revisions dulu, lalu menghapus typing pengirim.
            self.db.begin_write()
            self.db.execute("INSERT INTO events VALUES ('message','chat')")
            thread.start()
            self.assertTrue(typing_waiting.wait(5))
            threading.Event().wait(0.05)
            started = time.monotonic()
            deleted = self.db.execute("DELETE FROM chat_typing WHERE thread_id='thread' AND actor_id='agent'")
            elapsed = time.monotonic() - started
            self.assertEqual(deleted.rowcount, 1)
        thread.join(5)
        self.assertEqual(outcome, ["yielded"])
        self.assertLess(elapsed, 0.5)
        self.assertEqual(self.db.execute("SELECT revision FROM chat_revisions").fetchone()[0], 3)

    def test_sqlite_export_preserves_event_cursor_gaps_and_binary_data(self):
        other = self.prefix + "."
        schema = {
            "tables": [
                {"name": "events", "columns": ["id", "content"], "types": {"id": "TEXT", "content": "TEXT"},
                 "sql": "CREATE TABLE events (id TEXT PRIMARY KEY, content TEXT)"},
                {"name": "files", "columns": ["event_id", "data"], "types": {"event_id": "TEXT", "data": "BLOB"},
                 "sql": "CREATE TABLE files (event_id TEXT PRIMARY KEY REFERENCES events(id), data BLOB)"},
            ], "indexes": [], "views": [], "triggers": [],
        }
        with self.db:
            self.db.execute(f"CREATE TABLE {other}events (id TEXT PRIMARY KEY, content TEXT, rowid BIGINT UNIQUE)")
            self.db.execute(f"CREATE TABLE {other}files (event_id TEXT PRIMARY KEY REFERENCES {other}events(id), data BYTEA)")
            self.db.execute(f"CREATE TABLE {other}chat_ha_schema (id INTEGER PRIMARY KEY, schema_json TEXT)")
            self.db.execute(f"INSERT INTO {other}chat_ha_schema VALUES (1,?)", (json.dumps(schema),))
            self.db.executemany(f"INSERT INTO {other}events VALUES (?,?,?)", [
                ("first", "hello", 3), ("second", "after a cursor gap", 17)])
            self.db.execute(f"INSERT INTO {other}files VALUES (?,?)", ("second", b"\x00\xffbinary"))
        with self.db:
            self.db.execute(f"SET search_path TO {self.prefix}")
        with sqlite3.connect(":memory:") as target:
            self.db.backup(target)
            self.assertEqual(target.execute("SELECT rowid,id FROM events ORDER BY rowid").fetchall(),
                             [(3, "first"), (17, "second")])
            self.assertEqual(target.execute("SELECT data FROM files").fetchone()[0], b"\x00\xffbinary")
            self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])


class ChangeFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_wakes_only_streams_whose_chats_or_groups_changed(self):
        from change_feed import ChangeFeed

        feed = ChangeFeed(store=None)
        customer = feed.subscribe(lambda changed: "chat-a" in changed)
        group_agent = feed.subscribe(lambda changed: any({"group-a"} & brands for brands in changed.values()))
        other_agent = feed.subscribe(lambda changed: any({"group-b"} & brands for brands in changed.values()))
        feed._wake({"chat-a": {"group-a"}})
        self.assertEqual([customer.event.is_set(), group_agent.event.is_set(), other_agent.event.is_set()],
                         [True, True, False])
        for subscription in (customer, group_agent):
            subscription.event.clear()
        feed._wake({"chat-b": {"group-c", "group-b"}})
        self.assertEqual([customer.event.is_set(), group_agent.event.is_set(), other_agent.event.is_set()],
                         [False, False, True])
        feed.unsubscribe(other_agent)
        other_agent.event.clear()
        feed._wake(None)
        self.assertEqual([customer.event.is_set(), group_agent.event.is_set(), other_agent.event.is_set()],
                         [True, True, False])
