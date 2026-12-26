"""Opt-in migration test against a separately initialized local PostgreSQL cluster."""

import json
import hashlib
import os
from pathlib import Path
import unittest
import uuid

if os.environ.get("KNOWLEDGE_TEST_PG_URL"):
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from database import quote_identifier
    from document_knowledge_migration import upgrade_postgres as upgrade_document
    from document_knowledge_history_migration import backfill_initial, upgrade_postgres as upgrade_history
    from group_logo_migration import _table_access
    from knowledge_migration import upgrade_postgres
    from ai_settings_migration import upgrade_postgres as upgrade_ai_settings
    from ai_multi_migration import upgrade_postgres as upgrade_multi_ai
    from ai_vault_migration import upgrade_postgres as upgrade_ai_vault


@unittest.skipUnless(os.environ.get("KNOWLEDGE_TEST_PG_URL"), "requires an isolated local PostgreSQL cluster")
class KnowledgeMigrationTests(unittest.TestCase):
    def setUp(self):
        url = make_url(os.environ["KNOWLEDGE_TEST_PG_URL"])
        expected = Path(os.environ["KNOWLEDGE_TEST_PG_DATADIR"]).resolve(strict=True)
        if (url.get_backend_name() != "postgresql" or url.host != "127.0.0.1"
                or url.port in (None, 5432, 5440)):
            raise RuntimeError("Tes migrasi memerlukan cluster loopback terisolasi pada port khusus.")
        self.engine = create_engine(url, hide_parameters=True)
        self.addCleanup(self.engine.dispose)
        with self.engine.connect() as db:
            actual = Path(db.exec_driver_sql("SHOW data_directory").scalar_one()).resolve(strict=True)
        if actual != expected:
            raise RuntimeError("Direktori cluster PostgreSQL uji tidak cocok.")
        self.schema = "knowledge_test_" + uuid.uuid4().hex
        self.quoted = quote_identifier(self.schema)
        with self.engine.begin() as db:
            db.exec_driver_sql(f"CREATE SCHEMA {self.quoted}")
        self.addCleanup(self.drop_schema)

    def drop_schema(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"DROP SCHEMA {self.quoted} CASCADE")

    def test_vault_migration_is_additive_idempotent_and_rejects_bad_schema(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("CREATE TABLE machine_runtime_control (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY, version INTEGER, schema_json TEXT)")
            db.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                       {"schema": json.dumps({"tables": [], "indexes": [], "views": [], "triggers": []})})
            self.assertTrue(upgrade_ai_vault(db))
            self.assertEqual(_table_access(db, "employee_ai_vault"), _table_access(db, "machine_runtime_control"))
            db.exec_driver_sql("INSERT INTO employee_ai_vault VALUES ('synthetic','token','ciphertext')")
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            self.assertFalse(upgrade_ai_vault(db))
            self.assertEqual(db.exec_driver_sql("SELECT ciphertext FROM employee_ai_vault").scalar_one(), "ciphertext")
            schema = json.loads(db.exec_driver_sql("SELECT schema_json FROM chat_ha_schema").scalar_one())
            self.assertEqual([item["name"] for item in schema["tables"]], ["employee_ai_vault"])
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("ALTER TABLE employee_ai_vault DROP CONSTRAINT employee_ai_vault_kind_check")
        with self.assertRaises(ValueError):
            with self.engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
                upgrade_ai_vault(db)

    def test_multi_ai_migration_is_additive_idempotent_and_rejects_bad_schema(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("CREATE TABLE agents (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE machine_runtime_control (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY, version INTEGER, schema_json TEXT)")
            db.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                       {"schema": json.dumps({"tables": [], "indexes": [], "views": [], "triggers": []})})
            db.exec_driver_sql("INSERT INTO agents VALUES ('synthetic-agent')")
            self.assertTrue(upgrade_multi_ai(db))
            db.exec_driver_sql("INSERT INTO employee_ai_agent_settings VALUES ('synthetic-agent',1,'ciphertext')")
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            self.assertFalse(upgrade_multi_ai(db))
            self.assertEqual(db.exec_driver_sql("SELECT ciphertext FROM employee_ai_agent_settings").scalar_one(),
                             "ciphertext")
            schema = json.loads(db.exec_driver_sql("SELECT schema_json FROM chat_ha_schema").scalar_one())
            self.assertEqual({item["name"] for item in schema["tables"]}, {
                "employee_ai_roster", "employee_ai_roster_proposals",
                "employee_ai_agent_settings", "employee_ai_agent_proposals"})
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("ALTER TABLE employee_ai_roster_proposals DROP CONSTRAINT "
                               "employee_ai_roster_proposals_status_check")
        with self.assertRaises(ValueError):
            with self.engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
                upgrade_multi_ai(db)

    def test_ai_settings_migration_is_additive_idempotent_and_rejects_bad_schema(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("CREATE TABLE agents (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE machine_runtime_control (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY, version INTEGER, schema_json TEXT)")
            db.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                       {"schema": json.dumps({"tables": [], "indexes": [], "views": [], "triggers": []})})
            self.assertTrue(upgrade_ai_settings(db))
            db.exec_driver_sql("INSERT INTO employee_ai_settings VALUES (1,1,'encrypted-fixture')")
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            self.assertFalse(upgrade_ai_settings(db))
            self.assertEqual(db.exec_driver_sql("SELECT ciphertext FROM employee_ai_settings").scalar_one(),
                             "encrypted-fixture")
            schema = json.loads(db.exec_driver_sql("SELECT schema_json FROM chat_ha_schema").scalar_one())
            self.assertEqual({item["name"] for item in schema["tables"]},
                             {"employee_ai_settings", "employee_ai_proposals"})
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("ALTER TABLE employee_ai_proposals DROP CONSTRAINT employee_ai_proposals_status_check")
        with self.assertRaises(ValueError):
            with self.engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
                upgrade_ai_settings(db)

    def test_additive_idempotent_migration_and_incompatible_schema_rejected(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("CREATE TABLE agents (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE machine_runtime_control (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY, version INTEGER, schema_json TEXT)")
            db.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                       {"schema": json.dumps({"tables": [], "indexes": [], "views": [], "triggers": []})})
            db.exec_driver_sql("INSERT INTO agents VALUES ('synthetic-owner')")
            self.assertTrue(upgrade_postgres(db))
            db.exec_driver_sql("INSERT INTO employee_knowledge_settings(id,family,owner_id) "
                               "VALUES (1,'workspace_a','synthetic-owner')")
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            self.assertFalse(upgrade_postgres(db))
            self.assertEqual(db.exec_driver_sql(
                "SELECT family,owner_id,revision,content FROM employee_knowledge_settings").fetchone(),
                ("workspace_a", "synthetic-owner", 0, ""))
            schema = json.loads(db.exec_driver_sql("SELECT schema_json FROM chat_ha_schema").scalar_one())
            self.assertEqual({item["name"] for item in schema["tables"]},
                             {"employee_knowledge_settings", "employee_knowledge_proposals"})
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("ALTER TABLE employee_knowledge_proposals DROP CONSTRAINT "
                               "employee_knowledge_proposals_status_check")
        with self.assertRaises(ValueError):
            with self.engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
                upgrade_postgres(db)

    def test_document_migration_is_additive_idempotent_and_rejects_bad_schema(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("CREATE TABLE agents (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE machine_runtime_control (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY, version INTEGER, schema_json TEXT)")
            db.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                       {"schema": json.dumps({"tables": [], "indexes": [], "views": [], "triggers": []})})
            db.exec_driver_sql("INSERT INTO agents VALUES ('synthetic-owner')")
            self.assertTrue(upgrade_document(db))
            db.exec_driver_sql("INSERT INTO employee_knowledge_document VALUES (1,0,'synthetic')")
            self.assertEqual(_table_access(db, "employee_knowledge_document"),
                             _table_access(db, "machine_runtime_control"))
            self.assertEqual(_table_access(db, "employee_knowledge_document_proposals"),
                             _table_access(db, "machine_runtime_control"))
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            self.assertFalse(upgrade_document(db))
            self.assertEqual(db.exec_driver_sql(
                "SELECT revision,content FROM employee_knowledge_document").fetchone(), (0, "synthetic"))
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("ALTER TABLE employee_knowledge_document_proposals DROP CONSTRAINT "
                               "employee_knowledge_document_proposals_status_check")
        with self.assertRaises(ValueError):
            with self.engine.begin() as db:
                db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
                upgrade_document(db)

    def test_history_migration_recovers_only_proven_bases_and_preserves_old_schema(self):
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            db.exec_driver_sql("CREATE TABLE agents (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE machine_runtime_control (id TEXT PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY, version INTEGER, schema_json TEXT)")
            db.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                       {"schema": json.dumps({"tables": [], "indexes": [], "views": [], "triggers": []})})
            db.exec_driver_sql("INSERT INTO agents VALUES ('synthetic-owner')")
            upgrade_postgres(db)
            upgrade_document(db)
            db.exec_driver_sql("INSERT INTO employee_knowledge_settings(id,family,owner_id) "
                               "VALUES (1,'workspace_a','synthetic-owner')")
            db.exec_driver_sql("INSERT INTO employee_knowledge_document VALUES (1,2,'versi dua')")
            db.exec_driver_sql(
                "INSERT INTO employee_knowledge_document_proposals"
                "(id,base_revision,content,author_id,created_at,status,published_revision) VALUES "
                "('p0',0,'versi satu','synthetic-owner',1,'approved',1),"
                "('p1',1,'versi dua','synthetic-owner',2,'approved',2),"
                "('pending',2,'berikutnya','synthetic-owner',3,'pending',NULL),"
                "('unknown',9,'tidak diketahui','synthetic-owner',4,'rejected',NULL)")
            self.assertTrue(upgrade_history(db))
            self.assertEqual(dict(db.exec_driver_sql(
                "SELECT proposal_id,content FROM employee_knowledge_document_bases").fetchall()),
                {"p1": "versi satu", "pending": "versi dua"})
            self.assertEqual(_table_access(db, "employee_knowledge_document_bases"),
                             _table_access(db, "employee_knowledge_document_proposals"))
            seed = "versi awal"
            sha = hashlib.sha256(seed.encode()).hexdigest()
            with self.assertRaises(ValueError):
                backfill_initial(db, "workspace_b", seed, sha)
            with self.assertRaises(ValueError):
                backfill_initial(db, "workspace_a", seed, "0" * 64)
            self.assertEqual(backfill_initial(db, "workspace_a", seed, sha), 1)
            self.assertEqual(backfill_initial(db, "workspace_a", seed, sha), 0)
        with self.engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {self.quoted}")
            self.assertFalse(upgrade_history(db))
            self.assertFalse(upgrade_document(db))
            self.assertEqual(db.exec_driver_sql(
                "SELECT content FROM employee_knowledge_document_bases WHERE proposal_id='p0'").scalar_one(),
                "versi awal")
            self.assertEqual(db.exec_driver_sql(
                "SELECT revision,content FROM employee_knowledge_document").fetchone(), (2, "versi dua"))
            schema = json.loads(db.exec_driver_sql("SELECT schema_json FROM chat_ha_schema").scalar_one())
            self.assertIn("employee_knowledge_document_bases", [item["name"] for item in schema["tables"]])
            with self.assertRaises(ValueError):
                backfill_initial(db, "workspace_a", "salah", hashlib.sha256(b"salah").hexdigest())
