import importlib.util
import io
import json
import os
from contextlib import closing
from pathlib import Path
import pwd
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
COMPANION_FILES = (
    ROOT / "bot-produk" / "knowledge.py",
    ROOT / "bot-produk" / "catalog.py",
    ROOT / "bot-produk" / "promotions.py",
    ROOT / "platform-chat-platform" / "deploy" / "catalog-snapshot.py",
    ROOT / "platform-chat-platform" / "deploy" / "catalog-receiver.py",
    ROOT / "platform-chat-platform" / "deploy" / "worker-products.py",
)
if not all(path.is_file() for path in COMPANION_FILES):
    raise unittest.SkipTest("Requires adjacent bot-produk and platform-chat-platform companion files.")
sys.path.insert(0, str(ROOT / "bot-produk"))
from knowledge import KnowledgeBase
from catalog import load_brands
from promotions import promotion_context, read_package


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "platform-chat-platform" / "deploy" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapshot = load("catalog_snapshot", "catalog-snapshot.py")
receiver = load("catalog_receiver", "catalog-receiver.py")
worker = load("worker_products", "worker-products.py")


class CatalogSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "source.sqlite3"
        self.brands = self.root / "brands.json"
        self.promotions = self.root / "promotions.json"
        self.kb = KnowledgeBase(self.db)
        ids = sorted(snapshot.BRANDS["workspace_b"])
        self.brands.write_text(json.dumps([
            {"id": brand, "name": brand, "url": "https://example.com", "enabled": True}
            for brand in ids
        ]))
        self.promotions.write_text(json.dumps({
            "schema_version": 1,
            "brands": {brand: {"brand": brand, "status": "failed", "items": []} for brand in ids},
        }))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO telegram_state VALUES (?, ?)", ("private-marker-test", 42))
        def validate_product(instance, directory):
            brands = load_brands(directory / "brands.json")
            self.assertEqual(set(brands), receiver.BRANDS[instance])
            self.assertEqual(set(read_package(directory / "promotions.json")["brands"]), set(brands))
            for brand in brands:
                promotion_context(brand, directory / "promotions.json")
        patcher = patch.object(receiver, "validate_product", side_effect=validate_product)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bundle(self, name):
        output = self.root / name
        generation = snapshot.create_bundle(self.db, self.brands, self.promotions, "workspace_b", output)
        return generation, output.read_bytes()

    def stage(self, generation, bundle):
        user = pwd.getpwuid(os.geteuid()).pw_name
        with patch.dict(receiver.USERS, {"workspace_b": user}), patch.object(receiver.os, "chown"):
            receiver.stage("workspace_b", generation, io.BytesIO(bundle), self.root / "releases")

    def test_snapshot_removes_private_rows_and_rejects_unknown_tables(self):
        generation, bundle = self.bundle("first.tar")
        self.assertNotIn(b"private-marker-test", bundle)
        self.stage(generation, bundle)
        data = self.root / "releases" / "workspace_b" / "generations" / generation / "knowledge.sqlite3"
        with closing(sqlite3.connect(data)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM telegram_state").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE unexpected_private (value TEXT)")
        with self.assertRaisesRegex(ValueError, "Skema"):
            self.bundle("unknown.tar")

    def test_changed_source_and_tampered_bundle_are_rejected(self):
        original = Path.read_bytes
        reads = 0

        def changing(path):
            nonlocal reads
            data = original(path)
            if path == self.promotions:
                reads += 1
                if reads == 2:
                    return data + b" "
            return data

        with patch.object(Path, "read_bytes", changing), self.assertRaisesRegex(RuntimeError, "berubah"):
            self.bundle("changed.tar")
        generation, bundle = self.bundle("valid.tar")
        with self.assertRaises(ValueError):
            self.stage("0" * 64, bundle)
        self.assertFalse((self.root / "releases" / "workspace_b" / "current").exists())

    def test_request_pins_generation_during_activation_and_cleanup(self):
        first, data = self.bundle("one.tar")
        self.stage(first, data)
        receiver.activate("workspace_b", first, self.root / "releases")
        base = self.root / "releases" / "workspace_b"
        provider = worker.GenerationProvider(base, "workspace_b")
        with provider.acquire() as (old, _):
            self.assertEqual(old.scans(), [])
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("INSERT INTO scans (brand, started_at, status) VALUES ('group-f', 'one', 'failed')")
            second, data = self.bundle("two.tar")
            self.stage(second, data)
            receiver.activate("workspace_b", second, self.root / "releases")
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("INSERT INTO scans (brand, started_at, status) VALUES ('group-g', 'two', 'failed')")
            third, data = self.bundle("three.tar")
            self.stage(third, data)
            old_path = base / "generations" / first
            os.utime(old_path, (time.time() - 7200,) * 2)
            receiver.activate("workspace_b", third, self.root / "releases")
            self.assertTrue(old_path.exists())
            self.assertEqual(old.scans(), [])
            with provider.acquire() as (current, _):
                self.assertEqual(len(current.scans()), 2)
        receiver.cleanup(base)
        self.assertFalse(old_path.exists())

    def test_request_retries_when_old_generation_disappears_before_lock(self):
        generation, data = self.bundle("current.tar")
        self.stage(generation, data)
        receiver.activate("workspace_b", generation, self.root / "releases")
        provider = worker.GenerationProvider(self.root / "releases" / "workspace_b", "workspace_b")
        current = "generations/" + generation
        with patch.object(provider, "current", side_effect=["generations/" + "f" * 64, current,
                                                            current, current]):
            with provider.acquire() as (kb, _):
                self.assertEqual(kb.scans(), [])

if __name__ == "__main__":
    unittest.main()
