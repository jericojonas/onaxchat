"""Run existing public/API scenarios against a migrated, isolated PostgreSQL schema."""

from contextlib import ExitStack
from ipaddress import ip_address
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import uuid

import pg8000.dbapi
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from access_restrictions import ACCESS_SCHEMA, AccessRestrictions
from database import connect_postgres, postgres_config, quote_identifier
from control_storage import observation, pause_if_idle
from postgres_migration import import_snapshot, sqlite_schema
from history_index import INDEXES as HISTORY_INDEXES, sqlite_triggers, upgrade_postgres
from group_logo_migration import upgrade_postgres as upgrade_group_logo_schema
from storage import Store
import test_chat
import test_machine
from trusted_domains import DOMAIN_SCHEMA, synchronize


class PostgresFixture:
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pg_config = Path(os.environ["CHAT_HA_TEST_CONFIG"])
        config = postgres_config(self.pg_config)
        if config["database"] != "postgres":
            raise RuntimeError("API parity tests must not use a production customer database.")
        self.pg_schema = "ha_api_" + uuid.uuid4().hex
        self.pg_source = self.app.state.store.path
        if self._testMethodName == "test_compatible_recovery_keeps_roster_chat_state_and_pending_journal":
            test_machine.create_app(self.pg_source, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                                    multi_ai_enabled=True)
        with self.app.state.store.connect() as source:
            source.execute(ACCESS_SCHEMA)
            source.execute(DOMAIN_SCHEMA)
        connection = connect_postgres(self.pg_config)
        try:
            host = connection.execute("SELECT host(inet_server_addr())").fetchone()[0]
            with connection:
                connection.execute(f"CREATE SCHEMA {quote_identifier(self.pg_schema)}")
        finally:
            connection.close()
        self.addCleanup(self.drop_pg_schema)
        engine = create_engine(URL.create(
            "postgresql+psycopg", username=config["user"], password=config["password"],
            host=host, port=config["port"], database=config["database"]), hide_parameters=True)
        try:
            with engine.begin() as target:
                import_snapshot(self.pg_source, target, schema_name=self.pg_schema)
        finally:
            engine.dispose()
        factory = patch("storage.connect_postgres", side_effect=self.namespace_connection)
        factory.start()
        self.addCleanup(factory.stop)
        Store(self.pg_source, postgres_config=self.pg_config)
        self.app.state.store.postgres_config = self.pg_config
        module = test_chat if isinstance(self, test_chat.ChatTests) else test_machine
        original = module.create_app

        def reopen(path, **options):
            if Path(path) == self.pg_source:
                options["postgres_config"] = self.pg_config
            return original(path, **options)

        reopen_patch = patch.object(module, "create_app", side_effect=reopen)
        reopen_patch.start()
        self.addCleanup(reopen_patch.stop)

    def namespace_connection(self, path, **options):
        connection = connect_postgres(path, **options)
        with connection:
            connection.execute(f"SET search_path TO {quote_identifier(self.pg_schema)}")
        return connection

    def drop_pg_schema(self):
        connection = connect_postgres(self.pg_config)
        try:
            with connection:
                connection.execute(f"DROP SCHEMA {quote_identifier(self.pg_schema)} CASCADE")
        finally:
            connection.close()


@unittest.skipUnless(os.environ.get("CHAT_HA_TEST_CONFIG"), "requires the isolated HA database")
class PostgresChatTests(PostgresFixture, test_chat.ChatTests):
    async def test_group_logo_schema_migration_is_additive_and_idempotent(self):
        store = self.app.state.store
        with store.connect() as db:
            db.execute("DROP TABLE chat_group_logos")
            schema = json.loads(db.execute(
                "SELECT schema_json FROM chat_ha_schema WHERE id=1").fetchone()[0])
            schema["tables"] = [item for item in schema["tables"] if item["name"] != "chat_group_logos"]
            db.execute("UPDATE chat_ha_schema SET schema_json=? WHERE id=1", (json.dumps(schema),))

        config = postgres_config(self.pg_config)
        with store.connect() as db:
            host = db.execute("SELECT host(inet_server_addr())").fetchone()[0]
        engine = create_engine(URL.create(
            "postgresql+psycopg", username=config["user"], password=config["password"],
            host=host, port=config["port"], database=config["database"]), hide_parameters=True)
        try:
            with engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {quote_identifier(self.pg_schema)}")
                self.assertTrue(upgrade_group_logo_schema(db))
            with engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {quote_identifier(self.pg_schema)}")
                self.assertFalse(upgrade_group_logo_schema(db))
        finally:
            engine.dispose()

        group_id = store.groups()[0]["id"]
        photo = b"\x89PNG\r\n\x1a\nsynthetic"
        store.save_group_logo(group_id, photo)
        self.assertEqual(store.group_logo(group_id)["data"], photo)

    async def test_history_upgrade_rolls_back_safely_and_preserves_export_and_reader_acl(self):
        source = sqlite3.connect(self.pg_source)
        try:
            for name in sqlite_triggers():
                source.execute(f"DROP TRIGGER {quote_identifier(name)}")
            for statement in HISTORY_INDEXES:
                source.execute(f"DROP INDEX {quote_identifier(statement.split()[5])}")
            source.execute("DROP TABLE inbox_clock")
            source.execute("DROP TABLE inbox_counts")
            source.execute("ALTER TABLE chats DROP COLUMN inbox_started_at")
            source.execute("ALTER TABLE chats DROP COLUMN inbox_started_day")
            source.commit()
            legacy = sqlite_schema(source)
        finally:
            source.close()
        config = postgres_config(self.pg_config)
        engine = create_engine(URL.create(
            "postgresql+psycopg", username=config["user"], password=config["password"],
            host=config["hosts"][0], port=config["port"], database=config["database"]), hide_parameters=True)
        schema = quote_identifier(self.pg_schema)
        reader = quote_identifier("history_reader_" + uuid.uuid4().hex)
        reader_created = False
        try:
            with engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                rows = db.exec_driver_sql(
                    "SELECT t.tgname,c.relname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                    "WHERE c.relnamespace=current_schema()::regnamespace AND NOT t.tgisinternal "
                    "AND left(t.tgname,8)='history_'").fetchall()
                for name, table in rows:
                    db.exec_driver_sql(f"DROP TRIGGER {quote_identifier(name)} ON {quote_identifier(table)}")
                for statement in HISTORY_INDEXES:
                    db.exec_driver_sql(f"DROP INDEX {quote_identifier(statement.split()[5])}")
                for name in ("inbox_search_chats", "inbox_search_events", "inbox_search_tags"):
                    db.exec_driver_sql(f"DROP INDEX {name}")
                db.exec_driver_sql("DROP TABLE inbox_clock,inbox_counts")
                db.exec_driver_sql("ALTER TABLE chats DROP COLUMN inbox_started_at,DROP COLUMN inbox_started_day")
                db.execute(text("UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1"),
                           {"schema": json.dumps(legacy)})
                db.exec_driver_sql(f"CREATE ROLE {reader} NOLOGIN")
                db.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {reader}")
                db.exec_driver_sql(f"GRANT SELECT ON chats TO {reader}")
            reader_created = True
            with self.assertRaisesRegex(RuntimeError, "synthetic migration failure"):
                with engine.begin() as db:
                    db.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                    with patch("history_index.install_postgres", side_effect=RuntimeError("synthetic migration failure")):
                        upgrade_postgres(db)
            with engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                self.assertIsNone(db.exec_driver_sql("SELECT to_regclass('inbox_clock')").scalar_one())
                upgrade_postgres(db)
            data = (await self.first.get("/api/agent/inbox?pagination=cursor")).json()
            self.assertEqual(data["total"], 1)
            self.assertEqual(data["counts"]["open"], 1)
            with engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                db.exec_driver_sql(f"SET LOCAL ROLE {reader}")
                self.assertEqual(db.exec_driver_sql("SELECT SUM(amount) FROM inbox_counts").scalar_one(), 1)
            destination = self.pg_source.parent / "upgraded-export.sqlite3"
            with self.app.state.store.connect() as db, sqlite3.connect(destination) as sqlite:
                db.backup(sqlite)
            exported = Store(destination)
            with exported.connect() as db:
                self.assertEqual(db.execute("SELECT SUM(amount) FROM inbox_counts").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM chats").fetchone()[0], 1)
        finally:
            if reader_created:
                with engine.begin() as db:
                    db.exec_driver_sql(f"DROP OWNED BY {reader}")
                    db.exec_driver_sql(f"DROP ROLE {reader}")
            engine.dispose()

    async def test_domains_and_access_work_without_schema_creation_privileges(self):
        role = quote_identifier("ha_qa_" + uuid.uuid4().hex)
        schema = quote_identifier(self.pg_schema)
        admin = connect_postgres(self.pg_config)
        created = False
        try:
            with admin:
                admin.execute(f"CREATE ROLE {role} NOLOGIN")
                admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
                admin.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}")
                admin.execute(f"GRANT USAGE,SELECT,UPDATE ON ALL SEQUENCES IN SCHEMA {schema} TO {role}")
            created = True

            def restricted_connection(path, **options):
                db = self.namespace_connection(path, **options)
                with ExitStack() as cleanup:
                    cleanup.callback(db.close)
                    with db:
                        db.execute(f"SET ROLE {role}")
                    cleanup.pop_all()
                    return db

            store = self.app.state.store
            with patch("storage.connect_postgres", side_effect=restricted_connection):
                store.save_widget("group-a", title="Kaisar", greeting="Welcome", group_id="group-a",
                                  select_group=False, allowed_groups=[], categories=["Pertanyaan umum"],
                                  category_required=True, embed_origins=["https://group-a.example"], welcome_message="")
                synchronize(store, {"https://group-a.example", "https://group-a-new.example"})
                restrictions = AccessRestrictions(store, ["8.8.8.8"], None, "example.test")
                self.assertTrue(restrictions.allows(ip_address("8.8.8.8")))
                self.assertFalse(restrictions.allows(ip_address("1.1.1.1")))
                with self.assertRaises(pg8000.dbapi.DatabaseError):
                    with store.connect() as db:
                        db.execute("CREATE TABLE forbidden_schema_change (id INTEGER)")
        finally:
            try:
                if created:
                    with admin:
                        admin.execute(f"DROP OWNED BY {role}")
                        admin.execute(f"DROP ROLE {role}")
            finally:
                admin.close()

    async def test_trusted_domains_dry_run_never_persists_on_postgres(self):
        store = self.app.state.store
        store.save_widget("group-a", title="Kaisar", greeting="Welcome", group_id="group-a",
                          select_group=False, allowed_groups=[], categories=["Pertanyaan umum"],
                          category_required=True, embed_origins=["https://group-a.example"], welcome_message="")
        domains = {"https://group-a.example", "https://group-a-new.example"}
        self.assertTrue(synchronize(store, domains, dry_run=True)["dry_run"])
        self.assertEqual(store.widget("group-a")["embed_origins"], ["https://group-a.example"])
        with store.connect() as db:
            self.assertIsNone(db.execute(
                "SELECT widget_id FROM widget_domain_sync WHERE widget_id=?", ("group-a",)).fetchone())
        self.assertFalse(synchronize(store, domains)["dry_run"])
        self.assertIn("https://group-a-new.example", store.widget("group-a")["embed_origins"])


@unittest.skipUnless(os.environ.get("CHAT_HA_TEST_CONFIG"), "requires the isolated HA database")
class PostgresMachineTests(PostgresFixture, test_machine.MachineTests):
    def state(self):
        with self.store.connect() as db:
            return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                    for table in ("agents", "sessions", "login_attempts", "chats", "threads", "events", "files",
                                  "requests", "handoff_waits")}

    async def test_worker_journal_works_without_schema_creation_privileges(self):
        role = quote_identifier("ha_qa_" + uuid.uuid4().hex)
        schema = quote_identifier(self.pg_schema)
        admin = connect_postgres(self.pg_config)
        created = False
        try:
            with admin:
                admin.execute(f"CREATE ROLE {role} NOLOGIN")
                admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
                admin.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}")
                admin.execute(f"GRANT USAGE,SELECT,UPDATE ON ALL SEQUENCES IN SCHEMA {schema} TO {role}")
            created = True

            def restricted_connection(path, **options):
                db = self.namespace_connection(path, **options)
                with ExitStack() as cleanup:
                    cleanup.callback(db.close)
                    with db:
                        db.execute(f"SET ROLE {role}")
                    cleanup.pop_all()
                    return db

            with patch("storage.connect_postgres", side_effect=restricted_connection):
                await self.test_worker_journal_preserves_intent_and_fences_old_worker_after_takeover()
        finally:
            try:
                if created:
                    with admin:
                        admin.execute(f"DROP OWNED BY {role}")
                        admin.execute(f"DROP ROLE {role}")
            finally:
                admin.close()

    async def test_control_pause_uses_postgres_and_refuses_assigned_chat_atomically(self):
        with self.store.connect() as db:
            db.begin_write()
            agent = db.execute("SELECT id FROM agents WHERE name=?", ("Bot Uji",)).fetchone()[0]
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (agent,))
            db.execute("UPDATE chats SET agent_id=?,status='active' WHERE id=?",
                       (agent, self.chat["chat_id"]))
        with self.store.connect() as db:
            db.begin_read()
            self.assertEqual(observation(db, "Bot Uji")["active_chats"], 1)
        with self.assertRaisesRegex(RuntimeError, "chat aktif"):
            with self.store.connect() as db:
                db.begin_write()
                pause_if_idle(db, "Bot Uji")
        with self.store.connect() as db:
            db.begin_write()
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?", (agent,)).fetchone()[0], 1)
            db.execute("UPDATE chats SET status='closed' WHERE id=?", (self.chat["chat_id"],))
            pause_if_idle(db, "Bot Uji")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?", (agent,)).fetchone()[0], 0)


def load_tests(loader, tests, pattern):
    chat = [
        "test_welcome_message_is_configurable_once_per_visit_and_not_an_agent_response",
        "test_custom_widget_form_snapshot_validation_and_embedding_policy",
        "test_tags_are_visit_scoped_searchable_and_not_employee_events",
        "test_whispers_are_participant_only_idempotent_and_not_native_turns",
        "test_private_canned_import_is_isolated_atomic_and_role_guarded",
        "test_traffic_tokens_page_redaction_scopes_and_proactive_invites",
        "test_cross_group_transfer_note_is_private_authored_and_atomic",
        "test_reports_measure_new_queue_tags_and_observed_status_without_fake_history",
        "test_read_receipts_are_monotonic_persistent_and_public_only",
        "test_reactions_toggle_idempotently_without_leaking_private_notes",
        "test_pdf_and_exact_ten_megabyte_image_are_safe_authenticated_attachments",
        "test_roster_import_preserves_accounts_and_scopes_photos",
        "test_customer_close_authenticates_and_preserves_thread_history",
        "test_customer_can_close_assigned_chat",
        "test_customer_typing_preview_is_owner_only_ephemeral_and_not_an_employee_turn",
        "test_typing_is_scoped_expires_and_does_not_change_employee_events",
        "test_trusted_domains_dry_run_never_persists_on_postgres",
        "test_domains_and_access_work_without_schema_creation_privileges",
    ]
    machine = [
        "test_machine_reads_only_granted_group_without_private_data_or_presence",
        "test_presence_fences_other_workers_tokens_and_old_actions_after_takeover",
        "test_shared_short_lease_expires_and_fences_old_worker_at_thirty_seconds",
        "test_reply_is_atomic_idempotent_after_restart_and_rejects_reused_or_stale_intent",
        "test_employee_context_and_image_access_are_explicit_owned_and_public_ip_only",
        "test_employee_silent_ack_is_private_idempotent_and_rechecked_not_replayed",
        "test_employee_handoff_delivers_its_message_and_private_note_exactly_once",
        "test_presence_pause_and_expiry_do_not_fall_back_to_browser_and_backup_is_clean",
        "test_control_pause_uses_postgres_and_refuses_assigned_chat_atomically",
        "test_shared_off_survives_app_restart_and_cannot_be_overridden_by_worker",
        "test_shared_off_refuses_active_chat_without_changing_desired_state_or_presence",
        "test_worker_state_survives_takeover_but_rejects_stale_lease_and_group_changes",
        "test_two_workers_recover_independently_after_lease_takeover",
        "test_compatible_recovery_keeps_roster_chat_state_and_pending_journal",
        "test_worker_state_concurrent_creates_have_one_winner_and_require_employee_scope",
        "test_worker_journal_preserves_intent_and_fences_old_worker_after_takeover",
        "test_worker_journal_works_without_schema_creation_privileges",
    ]
    return unittest.TestSuite([
        *(PostgresChatTests(name) for name in chat),
        *(PostgresMachineTests(name) for name in machine),
    ])
