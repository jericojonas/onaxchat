import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from app import create_app
from migrate_chat_ids import migrate_app, migrate_history, migrate_reporting_state, rewrite_state


class CanonicalIdentifierTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = create_app(Path(directory.name) / "chat.sqlite3")
        self.store = self.app.state.store
        self.client = httpx.AsyncClient(
            base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1)))
        self.addAsyncCleanup(self.client.aclose)
        self.headers = {"X-Requested-With": "chat-platform"}
        self.body = {"brand": "group-a", "name": "Synthetic", "login_id": "test1", "category": "Pertanyaan umum"}

    async def create(self, timestamp):
        with patch("app.now", return_value=timestamp):
            response = await self.client.post("/api/customer/chats", headers=self.headers, json=self.body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def auth(self, identity):
        return {**self.headers, "Authorization": "Bearer " + identity["token"],
                "X-Chat-Thread": identity["thread_id"]}

    async def close(self, identity):
        result = await self.client.post(f"/api/customer/chats/{identity['chat_id']}/close", headers=self.auth(identity))
        self.assertEqual(result.status_code, 200, result.text)

    async def fixture(self):
        old = await self.create("2026-11-23T12:00:00+00:00")
        await self.close(old)
        current = await self.create("2026-11-23T18:00:00+00:00")
        key = str(uuid4())
        response = await self.client.post(f"/api/customer/chats/{current['chat_id']}/messages",
            headers={**self.auth(current), "Idempotency-Key": key}, json={"text": "Pesan sintetis"})
        self.assertEqual(response.status_code, 200, response.text)
        await self.close(current)
        aliases = {"since": "2026-11-24", "chats": {current["chat_id"]: "C123456789"},
                   "threads": {current["thread_id"]: "T123456789"}}
        return old, current, aliases, key, response.json()["event_id"]

    async def test_migration_preserves_references_old_links_receipts_and_future_short_ids(self):
        old, current, aliases, key, event = await self.fixture()
        with self.store.connect() as db:
            db.begin_write()
            self.assertEqual(migrate_app(db, aliases, aliases["since"]), {"chats": 1, "threads": 1})
        with self.store.connect() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertIsNotNone(db.execute("SELECT id FROM chats WHERE id=?", (old["chat_id"],)).fetchone())
            self.assertIsNone(db.execute("SELECT id FROM chats WHERE id=?", (current["chat_id"],)).fetchone())
            self.assertEqual(db.execute("SELECT chat_id,thread_id FROM events WHERE id=?", (event,)).fetchone()[:],
                             ("C123456789", "T123456789"))
            db.begin_write()
            self.assertEqual(migrate_app(db, aliases, aliases["since"]), {"chats": 0, "threads": 0})
        detail = await self.client.get(
            f"/api/customer/chats/{current['chat_id']}?thread_id={current['thread_id']}", headers=self.auth(current))
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual((detail.json()["id"], detail.json()["thread"]["id"]), ("C123456789", "T123456789"))
        repeated = await self.client.post(f"/api/customer/chats/{current['chat_id']}/messages",
            headers={**self.auth(current), "Idempotency-Key": key}, json={"text": "Pesan sintetis"})
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json(), {"event_id": event})
        future = await self.create("2026-11-24T05:00:00+00:00")
        self.assertRegex(future["chat_id"], r"^C[A-Z0-9]{9}$")
        self.assertRegex(future["thread_id"], r"^T[A-Z0-9]{9}$")
        await self.close(future)
        visit = await self.client.post(f"/api/customer/chats/{future['chat_id']}/threads",
            headers={**self.auth(future), "Idempotency-Key": str(uuid4())},
            json={**self.body, "previous_thread_id": future["thread_id"]})
        self.assertEqual(visit.status_code, 200, visit.text)
        self.assertEqual(visit.json()["chat_id"], future["chat_id"])
        self.assertRegex(visit.json()["thread_id"], r"^T[A-Z0-9]{9}$")
        self.assertNotEqual(visit.json()["thread_id"], future["thread_id"])
        result = await self.client.post(f"/api/customer/chats/{old['chat_id']}/threads",
            headers={**self.auth(old), "Idempotency-Key": str(uuid4())},
            json={**self.body, "previous_thread_id": old["thread_id"]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertRegex(result.json()["chat_id"], r"^C[A-Z0-9]{9}$")
        self.assertRegex(result.json()["thread_id"], r"^T[A-Z0-9]{9}$")
        self.assertNotEqual(result.json()["chat_id"], old["chat_id"])

    async def test_failed_migration_rolls_back_ids_policy_and_aliases_together(self):
        _, current, aliases, _, _ = await self.fixture()
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with self.store.connect() as db:
                db.begin_write()
                migrate_app(db, aliases, aliases["since"])
                raise RuntimeError("interrupted")
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT id FROM chats WHERE id=?", (current["chat_id"],)).fetchone())
            self.assertEqual(db.execute("SELECT short_ids FROM chat_id_policy").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_identifier_aliases").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_today_thread_renames_its_parent_without_renaming_an_archived_thread(self):
        old = await self.create("2026-11-23T12:00:00+00:00")
        await self.close(old)
        with patch("app.now", return_value="2026-11-24T05:00:00+00:00"):
            result = await self.client.post(f"/api/customer/chats/{old['chat_id']}/threads",
                headers={**self.auth(old), "Idempotency-Key": str(uuid4())},
                json={**self.body, "previous_thread_id": old["thread_id"]})
        self.assertEqual(result.status_code, 200, result.text)
        current = {**old, "thread_id": result.json()["thread_id"]}
        await self.close(current)
        aliases = {"since": "2026-11-24", "chats": {old["chat_id"]: "C123456789"},
                   "threads": {current["thread_id"]: "T123456789"}}
        with self.store.connect() as db:
            db.begin_write()
            migrate_app(db, aliases, aliases["since"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT chat_id FROM threads WHERE id=?", (old["thread_id"],)).fetchone()[0],
                             "C123456789")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        archive = await self.client.get(f"/api/customer/chats/{old['chat_id']}?thread_id={old['thread_id']}",
                                        headers=self.auth(old))
        self.assertEqual(archive.status_code, 200, archive.text)
        self.assertEqual(archive.json()["thread"]["id"], old["thread_id"])

    async def test_incomplete_mapping_or_open_chat_is_rejected_without_writes(self):
        _, current, aliases, _, _ = await self.fixture()
        for invalid in ({**aliases, "threads": {}}, {**aliases, "chats": {}},
                        {**aliases, "since": "2026-11-23"}):
            with self.assertRaises(ValueError), self.store.connect() as db:
                db.begin_write()
                migrate_app(db, invalid, "2026-11-24")
        await self.create("2026-11-24T05:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "ditutup"), self.store.connect() as db:
            db.begin_write()
            migrate_app(db, aliases, aliases["since"])
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT id FROM chats WHERE id=?", (current["chat_id"],)).fetchone())

    async def test_pending_journal_blocks_migration(self):
        _, _, aliases, _, _ = await self.fixture()
        self.store.create_agent("Synthetic Bot", "synthetic-password", role="bot", groups=["group-a"])
        with self.store.connect() as db:
            agent = db.execute("SELECT id FROM agents WHERE name='Synthetic Bot'").fetchone()[0]
            db.execute("INSERT INTO machine_worker_journal VALUES (?,?,?,?,?)",
                       (agent, "synthetic", '["group-a"]', "{}", "pending"))
        with self.assertRaisesRegex(ValueError, "pending"), self.store.connect() as db:
            db.begin_write()
            migrate_app(db, aliases, aliases["since"])

    async def test_thread_start_replay_accepts_only_equivalent_legacy_or_canonical_identity(self):
        current = await self.create("2026-11-24T05:00:00+00:00")
        await self.close(current)
        key = str(uuid4())
        body = {**self.body, "previous_thread_id": current["thread_id"]}
        headers = {**self.auth(current), "Idempotency-Key": key}
        route = f"/api/customer/chats/{current['chat_id']}/threads"
        with patch("app.now", return_value="2026-11-24T06:00:00+00:00"):
            result = await self.client.post(route, headers=headers, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        reopened = {**current, "thread_id": result.json()["thread_id"]}
        await self.close(reopened)
        aliases = {"since": "2026-11-24", "chats": {current["chat_id"]: "C123456789"},
                   "threads": {current["thread_id"]: "T123456789", reopened["thread_id"]: "T987654321"}}
        with self.store.connect() as db:
            db.begin_write()
            migrate_app(db, aliases, aliases["since"])
        for previous in (current["thread_id"], "T123456789"):
            repeated = await self.client.post(route, headers=headers, json={**body, "previous_thread_id": previous})
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(repeated.json()["thread_id"], "T987654321")
        invalid = await self.client.post(route, headers=headers, json={**body, "name": "Changed form"})
        self.assertEqual(invalid.status_code, 409, invalid.text)

    def test_state_keys_and_identity_fields_change_but_customer_content_is_not_rewritten(self):
        chat, thread = str(uuid4()), str(uuid4())
        original = {chat: {"thread": thread, "text": chat, "password": thread, "consent": True},
                    f"{chat}:{thread}": {"chat_id": chat}, "unrelated": "unchanged"}
        updated = rewrite_state(original, {chat: "C123456789", thread: "T123456789"})
        self.assertEqual(updated["C123456789"], {
            "thread": "T123456789", "text": chat, "password": thread, "consent": True})
        self.assertEqual(updated["C123456789:T123456789"], {"chat_id": "C123456789"})
        self.assertIn(chat, original)


class HistoryIdentifierTests(unittest.TestCase):
    def test_history_today_and_checkpoint_identity_change_without_rewriting_archives_or_text(self):
        chat, thread = str(uuid4()), str(uuid4())
        aliases = {"since": "2026-11-24", "chats": {chat: "C123456789"}, "threads": {thread: "T123456789"}}
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE chat_events(chat TEXT,thread TEXT);
                CREATE TABLE chat_watch(chat TEXT,thread TEXT);
                CREATE TABLE requests(rid TEXT,day TEXT,data TEXT);
                CREATE TABLE days(day TEXT,version INTEGER);
                CREATE TABLE report_state(name TEXT,payload TEXT);
            """)
            for table in ("chat_events", "chat_watch"):
                db.execute(f"INSERT INTO {table} VALUES (?,?)", (chat, thread))
            payload = json.dumps({"Chat ID": chat, "Thread ID": thread, "text": chat})
            for day in ("2026-11-23", "2026-11-24"):
                db.execute("INSERT INTO requests VALUES (?,?,?)", (day, day, payload))
                db.execute("INSERT INTO days VALUES (?,1)", (day,))
            db.execute("INSERT INTO report_state VALUES (?,?)",
                       ("sheet_checkpoint.json", json.dumps({"2026-11-24": {thread: "digest"}})))
            db.execute("INSERT INTO report_state VALUES (?,?)",
                       ("native_sheet_state.json", json.dumps({"revisions": {thread: 3}})))
            migrate_history(db, aliases)
            migrate_reporting_state(db, aliases)
            self.assertEqual(tuple(db.execute("SELECT * FROM chat_events").fetchone()),
                             ("C123456789", "T123456789"))
            self.assertEqual(db.execute("SELECT data FROM requests WHERE day='2026-11-23'").fetchone()[0], payload)
            self.assertEqual(json.loads(db.execute(
                "SELECT data FROM requests WHERE day='2026-11-24'").fetchone()[0]),
                {"Chat ID": "C123456789", "Thread ID": "T123456789", "text": chat})
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM days ORDER BY day")],
                             [("2026-11-23", 1), ("2026-11-24", 2)])
            state = json.loads(db.execute(
                "SELECT payload FROM report_state WHERE name='native_sheet_state.json'").fetchone()[0])
            self.assertEqual(state, {"revisions": {"T123456789": 3}, "canonical_ids_since": "2026-11-24"})
