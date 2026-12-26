import contextlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import domain_sync_service
from storage import Store
from trusted_domains import MAX_BYTES, fetch_domains, parse_domains, synchronize


class DomainSyncTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / "chat.sqlite3")
        self.save("group-a", ["https://group-a.example", "https://manual.example", "https://legacy.example"])
        self.save("group-b", ["https://group-b.example"])
        self.feed = parse_domains(b"group-a.example\ngroup-a-new.example\ngroup-b.example\nlegacy.example\n")

    def save(self, widget_id, origins):
        self.store.save_widget(widget_id, title=widget_id, greeting="Welcome", group_id=widget_id,
                               select_group=False, allowed_groups=[], categories=["Pertanyaan umum"],
                               category_required=True, embed_origins=origins, welcome_message="Keep me")

    def origins(self, widget_id="group-a"):
        return set(self.store.widget(widget_id)["embed_origins"])

    def test_managed_add_remove_and_readd_preserve_manual_domains_and_other_settings(self):
        before = self.store.widget("group-a")
        result = synchronize(self.store, self.feed | {"https://short.example", "https://group-f.example"})
        self.assertEqual(result["skipped_unmapped"], ["https://group-f.example", "https://short.example"])
        self.assertEqual(result["widgets"]["group-a"]["added"], ["https://group-a-new.example"])
        after = self.store.widget("group-a")
        self.assertEqual({key: value for key, value in before.items() if key != "embed_origins"},
                         {key: value for key, value in after.items() if key != "embed_origins"})
        reduced = self.feed - {"https://group-a.example", "https://legacy.example"}
        synchronize(self.store, reduced)
        self.assertEqual(self.origins(), {"https://manual.example", "https://group-a-new.example"})
        synchronize(self.store, self.feed)
        self.assertIn("https://legacy.example", self.origins())
        self.assertEqual(synchronize(self.store, self.feed)["widgets"]["group-a"]["added"], [])

    def test_incomplete_feed_and_origin_overflow_roll_back_all_widgets(self):
        synchronize(self.store, self.feed)
        before = {key: self.origins(key) for key in ("group-a", "group-b")}
        for feed in ({"https://group-a.example"},
                     self.feed | {f"https://group-a{i}.example" for i in range(31)}):
            with self.assertRaises(ValueError):
                synchronize(self.store, feed)
            self.assertEqual({key: self.origins(key) for key in before}, before)
        with self.store.connect() as db:
            known = db.execute("SELECT managed_origins FROM widget_domain_sync WHERE widget_id='group-a'").fetchone()[0]
        self.assertNotIn("group-a0.com", known)

    def test_ambiguous_manual_domains_and_unmapped_subdomains_are_not_auto_assigned(self):
        self.save("group-b", ["https://group-b.example", "https://manual.example"])
        result = synchronize(self.store, self.feed | {"https://manual.example", "https://group-a.other.example"})
        self.assertEqual(result["skipped_ambiguous"], ["https://manual.example"])
        self.assertEqual(result["skipped_unmapped"], ["https://group-a.other.example"])
        self.assertIn("https://manual.example", self.origins())
        self.assertIn("https://manual.example", self.origins("group-b"))

    def test_dry_run_does_not_change_origins_or_create_managed_state(self):
        before = self.origins()
        self.assertTrue(synchronize(self.store, self.feed, dry_run=True)["dry_run"])
        self.assertEqual(self.origins(), before)
        with self.store.connect() as db:
            self.assertIsNone(db.execute(
                "SELECT name FROM sqlite_master WHERE name='widget_domain_sync'").fetchone())

    def test_unrelated_manual_widget_is_not_enrolled_or_modified(self):
        self.save("group-c", ["https://separate.example"])
        result = synchronize(self.store, self.feed)
        self.assertNotIn("group-c", result["widgets"])
        self.assertEqual(self.origins("group-c"), {"https://separate.example"})

    def test_feed_validation_and_network_failure_never_return_an_empty_success(self):
        self.assertEqual(parse_domains(b"# source\ngroup-a.example\ngroup-a.example\n"),
                         {"https://group-a.example"})
        for content in (b"", b"# empty\n", b"*.example.com", b"https://example.com",
                        b"1.2.3.4", b"<html>error</html>", b"\xff", b"x" * (MAX_BYTES + 1)):
            with self.subTest(content=content[:40]), self.assertRaises(ValueError):
                parse_domains(content)
        with patch("trusted_domains.httpx.stream", side_effect=httpx.ConnectError("unavailable")):
            with self.assertRaises(httpx.ConnectError):
                fetch_domains()
        response = httpx.Response(200, content=b"x" * (MAX_BYTES + 1),
                                  request=httpx.Request("GET", "https://example.test"))
        with patch("trusted_domains.httpx.stream", return_value=contextlib.closing(response)):
            with self.assertRaises(ValueError):
                fetch_domains()

    def test_timer_uses_instance_backend_and_never_inherits_a_foreign_config(self):
        for options in ([], ["--postgres-config", "/private/workspace_b.json"]):
            with self.subTest(options=options), \
                    patch.object(sys, "argv", ["domain_sync_service", "chat-platform-workspace_b"]), \
                    patch.dict(os.environ, {"CHAT_POSTGRES_CONFIG": "/foreign.json"}), \
                    patch.object(domain_sync_service, "backend_options", return_value=options) as backend, \
                    patch.object(domain_sync_service.os, "execve") as execute:
                domain_sync_service.main()
                backend.assert_called_once_with("chat-platform-workspace_b.service")
                arguments = execute.call_args.args[1]
                self.assertIn("/var/lib/chat-platform-workspace_b/chat.sqlite3", arguments)
                self.assertEqual(arguments[-len(options):] if options else [], options)
                self.assertNotIn("CHAT_POSTGRES_CONFIG", execute.call_args.args[2])

    def test_timer_uses_its_own_credential_namespace_only_for_an_active_postgres_app(self):
        arguments = ["domain_sync_service", "chat-platform", "--postgres-config",
                     "/run/credentials/sync/ha-app"]
        with patch.object(sys, "argv", arguments), \
                patch.object(domain_sync_service, "backend_options",
                             return_value=["--postgres-config", "/run/credentials/app/ha-app"]), \
                patch.object(domain_sync_service.os, "execve") as execute:
            domain_sync_service.main()
            self.assertEqual(execute.call_args.args[1][-2:], arguments[-2:])
        for options, path in (([], "/run/credentials/sync/ha-app"),
                              (["--postgres-config", "/app/config"], "relative.json")):
            with self.subTest(options=options, path=path), \
                    patch.object(sys, "argv", [*arguments[:-1], path]), \
                    patch.object(domain_sync_service, "backend_options", return_value=options), \
                    patch.object(domain_sync_service.os, "execve") as execute:
                with self.assertRaises(ValueError):
                    domain_sync_service.main()
                execute.assert_not_called()
