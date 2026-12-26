import base64
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

import httpx

import ai_agent_settings
import ai_provider_probe
import ai_roster
import ai_settings
import ai_vault
from app import create_app
from control_storage import persist_credential


class AISettingsKeyTests(unittest.TestCase):
    def test_multi_agent_environment_flag_is_opt_in(self):
        program = """
import asyncio
import httpx
import app

store = app.app.state.store
store.create_agent("AI Owner A", "password-ujian-aman", role="admin", groups=["group-a"])
store.set_ai_identity("AI Owner A", True)
store.configure_knowledge_owner("workspace_a")

async def check():
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                 transport=httpx.ASGITransport(app=app.app)) as client:
        headers = {"X-Requested-With": "chat-platform"}
        login = await client.post("/api/agent/login", headers=headers,
                                  json={"name": "AI Owner A", "password": "password-ujian-aman"})
        login.raise_for_status()
        print((await client.get("/api/admin/ai-roster")).status_code)

asyncio.run(check())
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = root / "key"
            key.write_bytes(b"k" * 32)
            key.chmod(0o600)
            for enabled, expected in (("", "503"), ("1", "200")):
                with self.subTest(enabled=enabled):
                    environment = {key: value for key, value in os.environ.items()
                                   if not key.startswith("CHAT_")}
                    environment.update({
                        "CHAT_DATABASE": str(root / f"chat-{expected}.sqlite3"),
                        "CHAT_KNOWLEDGE_ENABLED": "1",
                        "CHAT_AI_SETTINGS_KEY_FILE": str(key),
                        "CHAT_MULTI_AI_ENABLED": enabled,
                    })
                    result = subprocess.run(
                        [sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1],
                        env=environment, capture_output=True, text=True, check=True)
                    self.assertEqual(result.stdout.strip(), expected)

    def test_systemd_credential_requires_private_root_directory(self):
        path = Path("/run/credentials/chat-platform.service/ai-settings-key")
        stream = mock.MagicMock()
        stream.__enter__.return_value = stream
        stream.fileno.return_value = 10
        stream.read.return_value = b"k" * 32
        info = SimpleNamespace(st_mode=0o100440, st_uid=0, st_gid=0)
        directory = SimpleNamespace(st_mode=0o040550, st_uid=0, st_gid=0)
        with mock.patch.object(Path, "open", return_value=stream), \
                mock.patch("ai_settings.os.fstat", return_value=info), \
                mock.patch.object(Path, "lstat", return_value=directory), \
                mock.patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": str(path.parent)}):
            self.assertEqual(ai_settings.load_key(path), b"k" * 32)
            directory.st_mode = 0o040555
            with self.assertRaises(ValueError):
                ai_settings.load_key(path)
            directory.st_mode = 0o040550
            info.st_gid = 42
            with self.assertRaises(ValueError):
                ai_settings.load_key(path)
            info.st_gid = 0
            with mock.patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": "/tmp"}):
                with self.assertRaises(ValueError):
                    ai_settings.load_key(path)

    def test_ordinary_key_rejects_group_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "key"
            path.write_bytes(b"k" * 32)
            path.chmod(0o600)
            self.assertEqual(ai_settings.load_key(path), b"k" * 32)
            path.chmod(0o640)
            with self.assertRaises(ValueError):
                ai_settings.load_key(path)


class AISettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = create_app(Path(self.directory.name) / "chat.sqlite3",
                              knowledge_enabled=True, ai_settings_key=b"k" * 32,
                              ai_vault_enabled=True,
                              ai_legacy_keys={"gemini": "synthetic-legacy-key"})
        self.store = self.app.state.store
        self.headers = {"X-Requested-With": "chat-platform"}
        for name, role in (("AI Owner A", "admin"), ("Admin Lain", "admin"), ("Agen Uji", "agent")):
            self.store.create_agent(name, "password-ujian-aman", role=role, groups=["group-a"])
        self.store.set_ai_identity("AI Owner A", True)
        self.store.configure_knowledge_owner("workspace_a")
        self.owner = await self.login("AI Owner A")
        self.admin = await self.login("Admin Lain")
        self.agent = await self.login("Agen Uji")
        self.secret = "synthetic-super-secret-token"

    async def login(self, name):
        client = httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                   transport=httpx.ASGITransport(app=self.app))
        self.addAsyncCleanup(client.aclose)
        result = await client.post("/api/agent/login", headers=self.headers,
                                   json={"name": name, "password": "password-ujian-aman"})
        self.assertEqual(result.status_code, 200)
        return client

    async def propose(self, revision=0, key=None):
        return await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers,
            json={"base_revision": revision, "slots": [
                {"provider": "openai", "model": "model-1", "key": self.secret if key is None else key}]})

    async def test_vault_keeps_named_secrets_encrypted_and_reusable(self):
        with self.store.connect() as db:
            db.execute(ai_vault.SCHEMA)
        vault = ai_vault.Vault(ai_settings.AISettings(b"k" * 32))
        session = self.admin.cookies["agent_session"]
        provider_id = vault.add_provider(self.store, session, "Provider sintetis")
        token_id = vault.add_token(self.store, session, name="Token bersama", provider_id=provider_id,
                                   protocol="openai", endpoint="https://api.openai.com", key=self.secret)
        vault.add_token(self.store, session, name="Token pendek", provider_id=provider_id,
                        protocol="openai", endpoint="https://api.openai.com", key="abc")
        result = vault.list_admin(self.store, session)
        self.assertNotIn(self.secret, json.dumps(result))
        self.assertEqual(next(item for item in result["tokens"] if item["id"] == token_id)["suffix"], "oken")
        self.assertIsNone(next(item for item in result["tokens"] if item["name"] == "Token pendek")["suffix"])
        self.assertEqual(vault.resolve(self.store, session, token_id)["key"], self.secret)
        self.assertEqual(vault.resolve(self.store, session, token_id)["key"], self.secret)
        with self.assertRaises(ValueError):
            vault.add_token(self.store, session, name="Lain", provider_id=provider_id,
                            protocol="openai", endpoint="https://api.openai.com", key=self.secret)
        with self.store.connect() as db:
            rows = db.execute("SELECT ciphertext FROM employee_ai_vault").fetchall()
            self.assertTrue(all(self.secret not in row["ciphertext"] for row in rows))

    async def test_named_token_can_be_proposed_and_requires_owner_approval(self):
        provider = await self.admin.post("/api/admin/ai-vault/providers", headers=self.headers,
                                         json={"name": "Provider uji"})
        self.assertEqual(provider.status_code, 200, provider.text)
        token = await self.admin.post("/api/admin/ai-vault/tokens", headers=self.headers, json={
            "name": "Token uji", "provider_id": provider.json()["id"], "protocol": "openai",
            "endpoint": "https://api.openai.com", "key": self.secret})
        self.assertEqual(token.status_code, 200, token.text)
        listing = await self.admin.get("/api/admin/ai-vault")
        self.assertNotIn(self.secret, listing.text)
        self.assertEqual((await self.agent.get("/api/admin/ai-vault")).status_code, 403)
        body = {"base_revision": 0, "slots": [
            {"provider": "openai", "model": "model-1", "token_id": token.json()["id"]}]}
        with mock.patch("app.ai_provider_probe.list_models", new=mock.AsyncMock(return_value=["model-1"])) as models:
            catalog = await self.admin.post("/api/admin/ai-settings/models", headers=self.headers,
                json={"slot": 1, "provider": "openai", "token_id": token.json()["id"]})
            self.assertEqual(catalog.status_code, 200, catalog.text)
            models.assert_awaited_once_with("openai", self.secret)
            self.assertNotIn(self.secret, catalog.text)
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()) as verify:
            proposal = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers, json=body)
            self.assertEqual(proposal.status_code, 200, proposal.text)
            self.assertEqual(verify.await_args.args[0][0]["key"], self.secret)
            pending = (await self.owner.get("/api/admin/ai-settings")).json()["proposals"][0]["slots"][0]
            self.assertEqual(pending["token_name"], "Token uji")
            self.assertEqual(pending["provider_name"], "Provider uji")
            self.assertEqual((await self.review(self.admin, proposal.json()["id"])).status_code, 403)
            self.assertEqual((await self.review(self.owner, proposal.json()["id"])).status_code, 200)
            self.assertEqual(verify.await_count, 2)
        active = (await self.admin.get("/api/admin/ai-settings")).json()["slots"][0]
        self.assertEqual(active["token_id"], token.json()["id"])
        self.assertEqual(active["token_name"], "Token uji")
        self.assertEqual(active["provider_name"], "Provider uji")
        self.assertEqual(len((await self.admin.get("/api/admin/ai-vault")).json()["tokens"]), 1)

    async def test_vault_rejects_unapproved_endpoint_and_protocol_mismatch(self):
        denied = await self.admin.post("/api/admin/ai-vault/tokens", headers=self.headers, json={
            "name": "Token", "provider_id": "builtin-openai", "protocol": "openai",
            "endpoint": "http://127.0.0.1:8123", "key": self.secret})
        self.assertEqual(denied.status_code, 422)
        self.assertNotIn(self.secret, denied.text)
        token = await self.admin.post("/api/admin/ai-vault/tokens", headers=self.headers, json={
            "name": "Token", "provider_id": "builtin-openai", "protocol": "openai", "endpoint": "",
            "key": self.secret})
        body = {"base_revision": 0, "slots": [
            {"provider": "gemini", "model": "model-1", "token_id": token.json()["id"]}]}
        result = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers, json=body)
        self.assertEqual(result.status_code, 422)

    async def test_custom_endpoint_cannot_reuse_legacy_key_implicitly(self):
        body = {"base_revision": 0, "slots": [{"provider": "gemini", "model": "fixture",
                  "key": "", "endpoint": "http://127.0.0.1:8123"}]}
        with (mock.patch.dict(os.environ, {"CHAT_AI_ALLOWED_ORIGINS": "http://127.0.0.1:8123"}),
              mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()) as verify):
            result = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers, json=body)
        self.assertEqual(result.status_code, 422)
        verify.assert_not_awaited()

    async def test_revoked_custom_endpoint_can_still_be_inspected_and_rejected(self):
        body = {"name": "Token proxy", "provider_id": "builtin-openai", "protocol": "openai",
                "endpoint": "http://127.0.0.1:8123", "key": self.secret}
        with (mock.patch.dict(os.environ, {"CHAT_AI_ALLOWED_ORIGINS": "http://127.0.0.1:8123"}),
              mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock())):
            token = await self.admin.post("/api/admin/ai-vault/tokens", headers=self.headers, json=body)
            proposal = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers, json={
                "base_revision": 0, "slots": [{"provider": "openai", "model": "fixture",
                                                 "token_id": token.json()["id"]}]})
            self.assertEqual(proposal.status_code, 200, proposal.text)
        with mock.patch.dict(os.environ, {"CHAT_AI_ALLOWED_ORIGINS": ""}):
            view = await self.owner.get("/api/admin/ai-settings")
            self.assertEqual(view.status_code, 200, view.text)
            self.assertEqual(view.json()["proposals"][0]["slots"][0]["endpoint"], "http://127.0.0.1:8123")
            self.assertEqual((await self.review(self.owner, proposal.json()["id"], "reject")).status_code, 200)

    async def test_named_token_is_shared_across_owner_and_additional_agent(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True, ai_vault_enabled=True)
        with self.store.connect() as db:
            target = db.execute("SELECT id FROM agents WHERE name='Agen Uji'").fetchone()["id"]
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.admin.cookies) as admin, \
                httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                  cookies=self.owner.cookies) as owner:
            token = await admin.post("/api/admin/ai-vault/tokens", headers=self.headers, json={
                "name": "Bersama", "provider_id": "builtin-openai", "protocol": "openai", "endpoint": "",
                "key": self.secret})
            token_id = token.json()["id"]
            payload = {"base_revision": 0, "slots": [{"provider": "openai", "model": "fixture",
                                                       "token_id": token_id}]}
            paths = [("/api/admin/ai-settings", "/api/admin/ai-settings"),
                     (f"/api/admin/ai-agents/{target}", "/api/admin/ai-agents")]
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                for path, review_path in paths:
                    proposal = await admin.post(path + "/proposals", headers=self.headers, json=payload)
                    self.assertEqual(proposal.status_code, 200, proposal.text)
                    self.assertEqual((await owner.post(f"{review_path}/proposals/{proposal.json()['id']}/review",
                        headers=self.headers, json={"decision": "approve"})).status_code, 200)
                for path, _ in paths:
                    endpoint = path if path.endswith("/ai-settings") else path + "/settings"
                    response = await admin.get(endpoint)
                    self.assertNotIn(self.secret, response.text)
                    self.assertEqual(response.json()["slots"][0]["token_id"], token_id)

    async def test_custom_endpoint_catalog_never_sends_active_token_to_default_provider(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True, ai_vault_enabled=True)
        with self.store.connect() as db:
            target = db.execute("SELECT id FROM agents WHERE name='Agen Uji'").fetchone()["id"]
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.owner.cookies) as owner:
            with (mock.patch.dict(os.environ, {"CHAT_AI_ALLOWED_ORIGINS": "http://127.0.0.1:8123"}),
                  mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()),
                  mock.patch("app.ai_provider_probe.list_models", new=mock.AsyncMock(return_value=["fixture"])) as listing):
                token = await owner.post("/api/admin/ai-vault/tokens", headers=self.headers, json={
                    "name": "Proxy", "provider_id": "builtin-openai", "protocol": "openai",
                    "endpoint": "http://127.0.0.1:8123", "key": self.secret})
                token_id = token.json()["id"]
                paths = [("/api/admin/ai-settings", "/api/admin/ai-settings"),
                         (f"/api/admin/ai-agents/{target}", "/api/admin/ai-agents")]
                for path, review_path in paths:
                    proposal = await owner.post(path + "/proposals", headers=self.headers, json={
                        "base_revision": 0, "slots": [{"provider": "openai", "model": "fixture",
                                                       "token_id": token_id}]})
                    self.assertEqual(proposal.status_code, 200, proposal.text)
                    result = await owner.post(f"{review_path}/proposals/{proposal.json()['id']}/review",
                                              headers=self.headers, json={"decision": "approve"})
                    self.assertEqual(result.status_code, 200, result.text)
                    listing.reset_mock()
                    body = {"slot": 1, "provider": "openai", "key": ""}
                    self.assertEqual((await owner.post(path + "/models", headers=self.headers, json=body)).status_code, 409)
                    self.assertEqual((await owner.get(path + "/models?slot=1&provider=openai")).status_code, 409)
                    listing.assert_not_awaited()
                    result = await owner.post(path + "/models", headers=self.headers,
                                              json={**body, "token_id": token_id})
                    self.assertEqual(result.status_code, 200, result.text)
                    listing.assert_awaited_once_with("openai", self.secret, endpoint="http://127.0.0.1:8123")

    async def review(self, client, identity, decision="approve"):
        return await client.post(f"/api/admin/ai-settings/proposals/{identity}/review",
                                 headers=self.headers, json={"decision": decision})

    async def test_approval_secret_masking_conflict_and_reuse(self):
        self.assertEqual((await self.agent.get("/api/admin/ai-settings")).status_code, 403)
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()) as verify:
            first = await self.propose()
            second = await self.propose(key="another-synthetic-secret")
            self.assertEqual(first.status_code, 200, first.text)
            identity = first.json()["id"]
            self.assertEqual((await self.review(self.admin, identity)).status_code, 403)
            self.assertEqual((await self.review(self.owner, identity)).status_code, 200)
            self.assertEqual((await self.review(self.owner, second.json()["id"])).status_code, 409)
            self.assertEqual((await self.propose(0)).status_code, 409)
            info = await self.admin.get("/api/admin/ai-settings")
            self.assertEqual(info.headers["cache-control"], "no-store")
            self.assertNotIn(self.secret, info.text)
            self.assertNotIn("another-synthetic-secret", info.text)
            self.assertEqual(info.json()["revision"], 1)
            self.assertFalse(info.json()["slots"][0]["token_changed"])
            self.assertEqual(verify.await_count, 3)
            updated = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers,
                json={"base_revision": 1, "slots": [{"provider": "openai", "model": "model-2", "key": ""}]})
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(verify.await_args.args[0][0]["key"], self.secret)
            info = await self.owner.get("/api/admin/ai-settings")
            proposal = next(p for p in info.json()["proposals"] if p["id"] == updated.json()["id"])
            self.assertFalse(proposal["slots"][0]["token_changed"])
        with self.store.connect() as db:
            active = db.execute("SELECT ciphertext FROM employee_ai_settings").fetchone()[0]
            proposals = list(db.execute("SELECT id,ciphertext,changes,status FROM employee_ai_proposals"))
        self.assertNotIn(self.secret, active)
        self.assertTrue(all(self.secret not in row["ciphertext"] for row in proposals))
        approved = next(row for row in proposals if row["status"] == "approved")
        cipher = ai_settings.AISettings(b"k" * 32)
        history = cipher._decrypt("workspace_a", ai_settings._proposal_identity(approved["id"], approved["changes"]),
                                  approved["ciphertext"])
        self.assertNotIn(self.secret, json.dumps(history))

    async def test_failed_probe_does_not_save_or_activate(self):
        with mock.patch("app.ai_provider_probe.verify",
                        new=mock.AsyncMock(side_effect=ai_provider_probe.ProbeError("gagal"))):
            response = await self.propose()
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(self.secret, response.text)
        info = (await self.owner.get("/api/admin/ai-settings")).json()
        self.assertEqual(info["revision"], 0)
        self.assertEqual(info["proposals"], [])

    async def test_first_proposal_reuses_worker_key_for_empty_token_only_before_approval(self):
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()) as verify:
            missing = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers,
                json={"base_revision": 0, "slots": [{"provider": "gemini", "model": "g-1", "key": ""},
                                                     {"provider": "openai", "model": "o-1", "key": ""}]})
            self.assertEqual(missing.status_code, 422)
            self.assertIn("slot 2", missing.text)
            first = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers,
                json={"base_revision": 0, "slots": [{"provider": "gemini", "model": "g-1", "key": ""},
                                                     {"provider": "openai", "model": "o-1", "key": self.secret}]})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual([slot["key"] for slot in verify.await_args.args[0]],
                             ["synthetic-legacy-key", self.secret])
            self.assertNotIn("synthetic-legacy-key", first.text)
            self.assertEqual((await self.review(self.owner, first.json()["id"])).status_code, 200)
            # After approval, an empty token means the approved slot key, never the worker key.
            changed = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers,
                json={"base_revision": 1, "slots": [{"provider": "gemini", "model": "g-2", "key": ""}]})
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertEqual(verify.await_args.args[0][0]["key"], "synthetic-legacy-key")
            moved = await self.admin.post("/api/admin/ai-settings/proposals", headers=self.headers,
                json={"base_revision": 1, "slots": [{"provider": "openai", "model": "o-2", "key": self.secret},
                                                     {"provider": "gemini", "model": "g-2", "key": ""}]})
            self.assertEqual(moved.status_code, 422)

    async def test_model_catalog_uses_only_active_slot_key_and_requires_admin(self):
        url = "/api/admin/ai-settings/models?slot=1&provider=gemini"
        self.assertEqual((await self.agent.get(url)).status_code, 403)
        with mock.patch("app.ai_provider_probe.list_models", new=mock.AsyncMock(return_value=["fixture"])) as listing:
            response = await self.admin.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"provider": "gemini", "models": ["fixture"]})
            self.assertEqual(response.headers["cache-control"], "no-store")
            listing.assert_awaited_once_with("gemini", "synthetic-legacy-key")
            self.assertNotIn("synthetic-legacy-key", response.text)
            response = await self.admin.get("/api/admin/ai-settings/models?slot=2&provider=gemini")
            self.assertEqual(response.status_code, 200)
            listing.assert_awaited_with("gemini", "synthetic-legacy-key")
            self.assertEqual((await self.admin.get("/api/admin/ai-settings/models?slot=2&provider=openai")).status_code, 409)
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                identity = (await self.propose()).json()["id"]
                self.assertEqual((await self.review(self.owner, identity)).status_code, 200)
            self.assertEqual((await self.admin.get(url)).status_code, 200)
            listing.assert_awaited_with("gemini", "synthetic-legacy-key")
            response = await self.admin.get("/api/admin/ai-settings/models?slot=1&provider=openai")
            self.assertEqual(response.status_code, 200)
            listing.assert_awaited_with("openai", self.secret)
            self.assertNotIn(self.secret, response.text)

    async def test_model_catalog_accepts_unsaved_typed_token_without_storing_it(self):
        url = "/api/admin/ai-settings/models"
        body = {"slot": 2, "provider": "openai", "key": "typed-synthetic-key"}
        self.assertEqual((await self.agent.post(url, headers=self.headers, json=body)).status_code, 403)
        with mock.patch("app.ai_provider_probe.list_models", new=mock.AsyncMock(return_value=["fixture"])) as listing:
            response = await self.admin.post(url, headers=self.headers, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {"provider": "openai", "models": ["fixture"], "in_use": []})
            self.assertEqual(response.headers["cache-control"], "no-store")
            listing.assert_awaited_once_with("openai", "typed-synthetic-key")
            self.assertNotIn("typed-synthetic-key", response.text)
            response = await self.admin.post(url, headers=self.headers, json={**body, "key": ""})
            self.assertEqual(response.status_code, 409)
            response = await self.admin.post(url, headers=self.headers, json={**body, "key": "bad key"})
            self.assertEqual(response.status_code, 409)
            response = await self.admin.post(url, headers=self.headers,
                                              json={"slot": 1, "provider": "gemini", "key": ""})
            self.assertEqual(response.status_code, 200)
            listing.assert_awaited_with("gemini", "synthetic-legacy-key")
            self.assertEqual(listing.await_count, 2)
        info = (await self.owner.get("/api/admin/ai-settings")).json()
        self.assertEqual((info["revision"], info["proposals"]), (0, []))

    async def test_approval_rechecks_provider_and_worker_requires_lease(self):
        grant = self.store.issue_machine_token(
            "AI Owner A", groups=["group-a"], label="Uji",
            scopes=["chats:read", "employee:run", "presence:write"])
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=self.app),
            headers={"Authorization": "Bearer " + grant["token"], "X-Worker-ID": str(uuid4())}) as worker:
            self.assertNotEqual((await worker.get("/api/machine/ai-settings")).status_code, 200)
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                identity = (await self.propose()).json()["id"]
            with mock.patch("app.ai_provider_probe.verify",
                            new=mock.AsyncMock(side_effect=ai_provider_probe.ProbeError("gagal"))):
                result = await self.review(self.owner, identity)
            self.assertEqual(result.status_code, 422)
            self.assertEqual((await self.owner.get("/api/admin/ai-settings")).json()["revision"], 0)
            self.assertEqual((await worker.post("/api/machine/presence", headers=self.headers,
                                                json={"worker_id": worker.headers["X-Worker-ID"],
                                                      "accepting": True})).status_code, 200)
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                self.assertEqual((await self.review(self.owner, identity)).status_code, 200)
            config = await worker.get("/api/machine/ai-settings")
            self.assertEqual(config.status_code, 200, config.text)
            self.assertEqual(config.json()["slots"][0]["key"], self.secret)
            self.assertEqual(config.headers["cache-control"], "no-store")

    async def test_ciphertext_is_bound_to_family_and_record(self):
        cipher = ai_settings.AISettings(b"k" * 32)
        slots = [{"provider": "gemini", "model": "model-1", "key": self.secret}]
        sealed = cipher._seal("workspace_a", "proposal:test", slots)
        with self.assertRaises(ValueError):
            cipher._open("workspace_b", "proposal:test", sealed)
        with self.assertRaises(ValueError):
            cipher._open("workspace_a", "active:1", sealed)

    async def test_cannot_start_without_correct_key_after_approval(self):
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
            identity = (await self.propose()).json()["id"]
            self.assertEqual((await self.review(self.owner, identity)).status_code, 200)
        path = self.store.path
        with self.assertRaisesRegex(ValueError, "memerlukan kunci"):
            create_app(path, knowledge_enabled=True)
        with self.assertRaisesRegex(ValueError, "tidak dapat dibaca"):
            create_app(path, knowledge_enabled=True, ai_settings_key=b"x" * 32)
        create_app(path, knowledge_enabled=True, ai_settings_key=b"k" * 32)

    async def test_admin_can_be_disabled_without_losing_approved_worker_configuration(self):
        grant = self.store.issue_machine_token(
            "AI Owner A", groups=["group-a"], label="Uji",
            scopes=["chats:read", "employee:run", "presence:write"])
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
            identity = (await self.propose()).json()["id"]
            self.assertEqual((await self.review(self.owner, identity)).status_code, 200)
        staged = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                            ai_settings_admin_enabled=False)
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                     transport=httpx.ASGITransport(app=staged),
                                     cookies=self.owner.cookies) as owner, \
                httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                  transport=httpx.ASGITransport(app=staged),
                                  headers={"Authorization": "Bearer " + grant["token"],
                                           "X-Worker-ID": str(uuid4())}) as worker:
            self.assertFalse((await owner.get("/api/admin/config")).json()["ai_settings_enabled"])
            self.assertEqual((await owner.get("/api/admin/ai-settings")).status_code, 503)
            self.assertEqual((await owner.post("/api/admin/ai-settings/proposals", headers=self.headers,
                                               json={"base_revision": 1, "slots": []})).status_code, 503)
            self.assertEqual((await owner.post(f"/api/admin/ai-settings/proposals/{identity}/review",
                                               headers=self.headers, json={"decision": "approve"})).status_code, 503)
            self.assertTrue((await worker.get("/api/machine/me")).json()["ai_settings_enabled"])
            self.assertEqual((await worker.post("/api/machine/presence", headers=self.headers,
                                                json={"worker_id": worker.headers["X-Worker-ID"],
                                                      "accepting": True})).status_code, 200)
            self.assertEqual((await worker.get("/api/machine/ai-settings")).json()["slots"][0]["key"],
                             self.secret)

    async def test_tampering_with_proposal_summary_is_rejected(self):
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
            identity = (await self.propose()).json()["id"]
            with self.store.connect() as db:
                db.execute("UPDATE employee_ai_proposals SET changes=? WHERE id=?", ("[]", identity))
            self.assertEqual((await self.owner.get("/api/admin/ai-settings")).status_code, 503)
            self.assertEqual((await self.review(self.owner, identity)).status_code, 503)

    async def test_roster_requires_owner_approval_and_rechecks_account_and_revision(self):
        with self.store.connect() as db:
            db.execute(ai_roster.ROSTER_SCHEMA)
            db.execute(ai_roster.PROPOSALS_SCHEMA)
            db.execute(ai_agent_settings.SETTINGS_SCHEMA)
            db.execute(ai_agent_settings.PROPOSALS_SCHEMA)
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
        admin = self.admin.cookies["agent_session"]
        owner = self.owner.cookies["agent_session"]
        initial = ai_roster.read_admin(self.store, admin)
        self.assertEqual(initial["agent_ids"], [ids["AI Owner A"]])
        selected = [ids["AI Owner A"], ids["Agen Uji"]]
        proposal = ai_roster.propose(self.store, admin, selected, 0)
        stale = ai_roster.propose(self.store, admin, [ids["Agen Uji"]], 0)
        with self.assertRaises(PermissionError):
            ai_roster.review(self.store, admin, proposal, True)
        with self.store.connect() as db:
            db.execute("UPDATE agents SET suspended=1 WHERE id=?", (ids["Agen Uji"],))
        with self.assertRaises(ValueError):
            ai_roster.review(self.store, owner, proposal, True)
        with self.store.connect() as db:
            db.execute("UPDATE agents SET suspended=0 WHERE id=?", (ids["Agen Uji"],))
            db.execute("UPDATE agents SET name='Agen Uji Diganti' WHERE id=?", (ids["Agen Uji"],))
        with self.assertRaises(ai_roster.RosterConflict):
            ai_roster.review(self.store, owner, proposal, True)
        with self.store.connect() as db:
            db.execute("UPDATE agents SET name='Agen Uji' WHERE id=?", (ids["Agen Uji"],))
        self.assertEqual(ai_roster.review(self.store, owner, proposal, True), 1)
        self.assertEqual(ai_roster.read_admin(self.store, admin)["agent_ids"], selected)
        with self.assertRaises(ai_roster.RosterConflict):
            ai_roster.review(self.store, owner, stale, True)
        self.assertIsNone(ai_roster.review(self.store, owner, stale, False))
        with self.assertRaises(ValueError):
            ai_roster.propose(self.store, admin, selected + selected, 1)
        with self.assertRaises(ValueError):
            ai_roster.propose(self.store, admin, [ids["Agen Uji"]] * 2, 1)

    async def test_agent_settings_are_approved_and_encrypted_per_account(self):
        with self.store.connect() as db:
            for schema in (ai_roster.ROSTER_SCHEMA, ai_roster.PROPOSALS_SCHEMA,
                           ai_agent_settings.SETTINGS_SCHEMA, ai_agent_settings.PROPOSALS_SCHEMA):
                db.execute(schema)
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
        admin = self.admin.cookies["agent_session"]
        owner = self.owner.cookies["agent_session"]
        config = ai_agent_settings.AgentAISettings(ai_settings.AISettings(b"k" * 32))
        target = ids["Agen Uji"]
        slots = [{"provider": "openai", "model": "model-1", "key": self.secret}]
        family, account, verified, summary = config.prepare_proposal(self.store, admin, target, slots, 0)
        proposal = config.propose(self.store, admin, family, account, verified, summary, 0)
        with self.assertRaises(PermissionError):
            config.review(self.store, admin, proposal, True)
        self.assertEqual(config.prepare_review(self.store, owner, proposal)[1], slots)
        with self.store.connect() as db:
            db.execute("UPDATE agents SET name='Agen Berubah' WHERE id=?", (target,))
        with self.assertRaises(ai_settings.AISettingsConflict):
            config.review(self.store, owner, proposal, True)
        with self.store.connect() as db:
            db.execute("UPDATE agents SET name='Agen Uji' WHERE id=?", (target,))
        self.assertEqual(config.review(self.store, owner, proposal, True), 1)
        self.assertNotIn(self.secret, json.dumps(config.read_admin(self.store, admin, target)))
        with self.store.connect() as db:
            active = db.execute("SELECT ciphertext FROM employee_ai_agent_settings WHERE agent_id=?",
                                (target,)).fetchone()[0]
            self.assertNotIn(self.secret, active)
            with self.assertRaises(ValueError):
                config.cipher._open("workspace_a", ai_agent_settings._active_identity(ids["AI Owner A"], 1), active)
            with self.assertRaises(PermissionError):
                config.read_machine(db, {"id": target, "scopes": ["employee:run"]})
        roster = ai_roster.propose(self.store, admin, [ids["AI Owner A"], target], 0)
        ai_roster.review(self.store, owner, roster, True)
        with self.store.connect() as db:
            self.assertEqual(config.read_machine(db, {"id": target, "scopes": ["employee:run"]})["slots"], slots)
            with self.assertRaises(PermissionError):
                config.read_machine(db, {"id": target, "scopes": ["chats:read"]})
            with self.assertRaises(PermissionError):
                config.read_machine(db, {"id": ids["Admin Lain"], "scopes": ["employee:run"]})
        updated = [{"provider": "openai", "model": "model-2", "key": ""}]
        _, _, reused, _ = config.prepare_proposal(self.store, admin, target, updated, 1)
        self.assertEqual(reused[0]["key"], self.secret)
        with self.assertRaises(ValueError):
            config.prepare_proposal(self.store, admin, ids["Admin Lain"], updated, 0)

    async def test_agent_settings_reject_tampered_proposal_metadata(self):
        with self.store.connect() as db:
            db.execute(ai_agent_settings.SETTINGS_SCHEMA)
            db.execute(ai_agent_settings.PROPOSALS_SCHEMA)
            target = db.execute("SELECT id FROM agents WHERE name='Agen Uji'").fetchone()[0]
        admin = self.admin.cookies["agent_session"]
        owner = self.owner.cookies["agent_session"]
        config = ai_agent_settings.AgentAISettings(ai_settings.AISettings(b"k" * 32))
        family, account, slots, summary = config.prepare_proposal(
            self.store, admin, target, [{"provider": "gemini", "model": "fixture", "key": self.secret}], 0)
        proposal = config.propose(self.store, admin, family, account, slots, summary, 0)
        with self.store.connect() as db:
            db.execute("UPDATE employee_ai_agent_proposals SET author_id=? WHERE id=?",
                       (db.execute("SELECT id FROM agents WHERE name='AI Owner A'").fetchone()[0], proposal))
        with self.assertRaises(ValueError):
            config.prepare_review(self.store, owner, proposal)
        with self.assertRaises(ValueError):
            config.review(self.store, owner, proposal, True)

    async def test_roster_changes_wait_for_active_chat_and_pending_journal(self):
        with self.store.connect() as db:
            db.execute(ai_roster.ROSTER_SCHEMA)
            db.execute(ai_roster.PROPOSALS_SCHEMA)
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
        admin, owner = self.admin.cookies["agent_session"], self.owner.cookies["agent_session"]
        response = await self.admin.post("/api/customer/chats", headers=self.headers, json={
            "brand": "group-a", "name": "Pelanggan Uji", "login_id": "demo", "category": "Pertanyaan umum"})
        self.assertEqual(response.status_code, 200, response.text)
        chat_id = response.json()["chat_id"]
        target = ids["Agen Uji"]
        proposal = ai_roster.propose(self.store, admin, [ids["AI Owner A"], target], 0)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET agent_id=?,status='inactive' WHERE id=?", (target, chat_id))
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (target,))
        with self.assertRaises(ai_roster.RosterConflict):
            ai_roster.review(self.store, owner, proposal, True)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?", (target,)).fetchone()[0], 1)
            db.execute("UPDATE chats SET status='closed' WHERE id=?", (chat_id,))
            db.execute("INSERT INTO machine_worker_journal VALUES (?,?,?,?,'pending')",
                       (target, "a" * 64, '["group-a"]', "{}"))
        with self.assertRaises(ai_roster.RosterConflict):
            ai_roster.review(self.store, owner, proposal, True)
        with self.store.connect() as db:
            db.execute("UPDATE machine_worker_journal SET status='done' WHERE agent_id=?", (target,))
        self.assertEqual(ai_roster.review(self.store, owner, proposal, True), 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?", (target,)).fetchone()[0], 0)

    async def test_qwen_agent_proposal_requires_opt_in_and_owner_approval(self):
        with self.store.connect() as db:
            target = db.execute("SELECT id FROM agents WHERE name='Agen Uji'").fetchone()["id"]
        path = f"/api/admin/ai-agents/{target}"
        payload = {"base_revision": 0, "slots": [
            {"provider": "qwen", "model": "qwen3.5:9b-q4_K_M", "key": self.secret}]}
        disabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                              multi_ai_enabled=True)
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True, ai_qwen_enabled=True)
        with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()) as verify:
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                         transport=httpx.ASGITransport(app=disabled),
                                         cookies=self.admin.cookies) as admin:
                self.assertFalse((await admin.get("/api/admin/config")).json()["ai_qwen_enabled"])
                response = await admin.post(path + "/proposals", headers=self.headers, json=payload)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(self.secret, response.text)
                verify.assert_not_awaited()
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                         transport=httpx.ASGITransport(app=enabled),
                                         cookies=self.admin.cookies) as admin, \
                    httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                      transport=httpx.ASGITransport(app=enabled),
                                      cookies=self.owner.cookies) as owner:
                self.assertTrue((await admin.get("/api/admin/config")).json()["ai_qwen_enabled"])
                owner_slots = {"base_revision": 0, "slots": payload["slots"]}
                rejected = await admin.post("/api/admin/ai-settings/proposals", headers=self.headers, json=owner_slots)
                self.assertEqual(rejected.status_code, 422)
                self.assertIn("agen AI tambahan", rejected.text)
                catalog = await admin.post("/api/admin/ai-settings/models", headers=self.headers,
                                           json={"slot": 1, "provider": "qwen", "key": self.secret})
                self.assertEqual(catalog.status_code, 409)
                verify.assert_not_awaited()
                proposed = await admin.post(path + "/proposals", headers=self.headers, json=payload)
                self.assertEqual(proposed.status_code, 200, proposed.text)
                review_url = f"/api/admin/ai-agents/proposals/{proposed.json()['id']}/review"
                self.assertEqual((await admin.post(review_url, headers=self.headers,
                                                   json={"decision": "approve"})).status_code, 403)
                self.assertEqual((await owner.post(review_url, headers=self.headers,
                                                   json={"decision": "approve"})).status_code, 200)
                info = await admin.get(path + "/settings")
                self.assertEqual(info.json()["revision"], 1)
                self.assertNotIn(self.secret, info.text)
            self.assertEqual(verify.await_count, 2)
            with self.store.connect() as db:
                encrypted = db.execute("SELECT ciphertext FROM employee_ai_agent_proposals").fetchone()["ciphertext"]
            self.assertNotIn(self.secret, encrypted)

    async def test_multi_ai_admin_api_is_opt_in_and_requires_owner_approval(self):
        self.assertEqual((await self.admin.get("/api/admin/ai-roster")).status_code, 503)
        self.assertFalse((await self.admin.get("/api/admin/config")).json()["multi_ai_enabled"])
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True)
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.admin.cookies) as admin, \
                httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                  cookies=self.owner.cookies) as owner:
            with self.store.connect() as db:
                ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
            target = ids["Agen Uji"]
            path = f"/api/admin/ai-agents/{target}"
            payload = {"base_revision": 0, "slots": [
                {"provider": "openai", "model": "fixture", "key": self.secret}]}
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                proposed = await admin.post(path + "/proposals", headers=self.headers, json=payload)
                self.assertEqual(proposed.status_code, 200, proposed.text)
                review_url = f"/api/admin/ai-agents/proposals/{proposed.json()['id']}/review"
                self.assertEqual((await admin.post(review_url, headers=self.headers,
                                                   json={"decision": "approve"})).status_code, 403)
                self.assertEqual((await owner.post(review_url, headers=self.headers,
                                                   json={"decision": "approve"})).status_code, 200)
            info = await admin.get(path + "/settings")
            self.assertEqual(info.status_code, 200, info.text)
            self.assertNotIn(self.secret, info.text)
            self.assertEqual(info.json()["revision"], 1)
            self.assertEqual(info.headers["cache-control"], "no-store")
            with self.assertRaisesRegex(ValueError, "mendukung multiagen"):
                create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32)
            with self.assertRaisesRegex(ValueError, "tidak dapat dibaca"):
                create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"x" * 32,
                           multi_ai_enabled=True)
            roster = await admin.post("/api/admin/ai-roster/proposals", headers=self.headers, json={
                "base_revision": 0, "agent_ids": [ids["AI Owner A"], target]})
            self.assertEqual(roster.status_code, 200, roster.text)
            review_url = f"/api/admin/ai-roster/proposals/{roster.json()['id']}/review"
            self.assertEqual((await owner.post(review_url, headers=self.headers,
                                               json={"decision": "approve"})).status_code, 200)
            self.assertEqual((await admin.get("/api/admin/ai-roster")).json()["agent_ids"],
                             [ids["AI Owner A"], target])
            self.store.set_ai_identity("Agen Uji", True)
            grant = self.store.issue_machine_token(
                "Agen Uji", groups=["group-a"], label="Uji",
                scopes=["chats:read", "employee:run", "presence:write"])
            worker_id = str(uuid4())
            async with httpx.AsyncClient(
                    base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                    headers={"Authorization": "Bearer " + grant["token"], "X-Worker-ID": worker_id}) as worker:
                self.assertEqual((await worker.get("/api/machine/knowledge")).status_code, 409)
                self.assertEqual((await worker.post("/api/machine/presence", headers=self.headers,
                                                     json={"worker_id": worker_id, "accepting": True})).status_code, 200)
                self.assertEqual((await worker.get("/api/machine/knowledge")).json()["family"], "workspace_a")
                configuration = await worker.get("/api/machine/ai-settings")
                self.assertEqual(configuration.status_code, 200, configuration.text)
                self.assertEqual(configuration.json()["slots"][0]["key"], self.secret)
                roster = await admin.post("/api/admin/ai-roster/proposals", headers=self.headers, json={
                    "base_revision": 1, "agent_ids": [ids["AI Owner A"]]})
                review_url = f"/api/admin/ai-roster/proposals/{roster.json()['id']}/review"
                self.assertEqual((await owner.post(review_url, headers=self.headers,
                                                   json={"decision": "approve"})).status_code, 200)
                self.assertEqual((await worker.get("/api/machine/knowledge")).status_code, 403)
                self.assertEqual((await worker.get("/api/machine/ai-settings")).status_code, 403)
                self.assertEqual((await worker.post("/api/machine/presence", headers=self.headers,
                                                     json={"worker_id": worker_id, "accepting": True})).status_code, 403)
            with self.assertRaisesRegex(ValueError, "mendukung multiagen"):
                create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32)
            recovered = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                                   multi_ai_enabled=True)
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                    transport=httpx.ASGITransport(app=recovered), cookies=self.owner.cookies) as restored:
                self.assertEqual((await restored.get(path + "/settings")).json()["revision"], 1)
                self.assertEqual((await restored.get("/api/admin/ai-roster")).json()["agent_ids"],
                                 [ids["AI Owner A"]])

    async def test_agent_model_catalog_falls_back_to_worker_key_only_for_valid_accounts(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True, ai_legacy_keys={"gemini": "synthetic-legacy-key"})
        with self.store.connect() as db:
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.admin.cookies) as admin:
            url = f"/api/admin/ai-agents/{ids['Agen Uji']}/models"
            with mock.patch("app.ai_provider_probe.list_models", new=mock.AsyncMock(return_value=["fixture"])) as listing:
                response = await admin.post(url, headers=self.headers, json={"slot": 1, "provider": "gemini"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("synthetic-legacy-key", response.text)
                listing.assert_awaited_once_with("gemini", "synthetic-legacy-key")
                response = await admin.post(url, headers=self.headers, json={"slot": 1, "provider": "openai"})
                self.assertEqual(response.status_code, 409)
                owner_url = f"/api/admin/ai-agents/{ids['AI Owner A']}/models"
                response = await admin.post(owner_url, headers=self.headers, json={"slot": 1, "provider": "gemini"})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(listing.await_count, 1)
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()) as verify:
                response = await admin.post(f"/api/admin/ai-agents/{ids['Agen Uji']}/proposals", headers=self.headers,
                    json={"base_revision": 0, "slots": [{"provider": "gemini", "model": "g-1", "key": ""}]})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(verify.await_args.args[0][0]["key"], "synthetic-legacy-key")

    async def test_agent_list_marks_approved_roster_members_as_ai(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True)
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.owner.cookies) as owner:
            people = {p["login_name"]: p for p in (await owner.get("/api/agent/agents")).json()}
            self.assertTrue(people["AI Owner A"]["ai_roster"])
            self.assertFalse(people["Agen Uji"]["ai_roster"])
            roster = await owner.post("/api/admin/ai-roster/proposals", headers=self.headers, json={
                "base_revision": 0, "agent_ids": [people["AI Owner A"]["id"], people["Agen Uji"]["id"]]})
            self.assertEqual(roster.status_code, 200, roster.text)
            people = {p["login_name"]: p for p in (await owner.get("/api/agent/agents")).json()}
            self.assertFalse(people["Agen Uji"]["ai_roster"])
            review = await owner.post(f"/api/admin/ai-roster/proposals/{roster.json()['id']}/review",
                                      headers=self.headers, json={"decision": "approve"})
            self.assertEqual(review.status_code, 200, review.text)
            people = {p["login_name"]: p for p in (await owner.get("/api/agent/agents")).json()}
            self.assertTrue(people["Agen Uji"]["ai_roster"])
            self.assertFalse(people["Agen Uji"]["is_ai"])
            self.assertFalse(people["Admin Lain"]["ai_roster"])
        people = {p["login_name"]: p for p in (await self.admin.get("/api/agent/agents")).json()}
        self.assertFalse(any(person["ai_roster"] for person in people.values()))

    async def test_owner_controls_ai_acc_without_stopping_worker_or_active_chat(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True)
        self.store.set_ai_identity("Agen Uji", True)
        grant = self.store.issue_machine_token("Agen Uji", groups=["group-a"], label="ACC synthetic",
                                               scopes=["chats:read", "presence:write", "employee:run"])
        with self.store.connect() as db:
            owner_id = db.execute("SELECT id FROM agents WHERE name='AI Owner A'").fetchone()[0]
            db.execute("INSERT INTO employee_ai_roster VALUES (1,1,?)", (json.dumps([owner_id, grant["agent_id"]]),))
            persist_credential(db, "Agen Uji", grant, enabled=True)
            db.execute("UPDATE machine_control_policy SET enabled=1")
            db.execute("INSERT INTO machine_presence VALUES (?,?,?,?)",
                       (grant["agent_id"], grant["id"], str(uuid4()), time.time()))
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.owner.cookies) as owner:
            chat = await owner.post("/api/customer/chats", headers=self.headers, json={
                "brand": "group-a", "name": "Pelanggan Uji", "login_id": "demo", "category": "Pertanyaan umum"})
            self.assertEqual(chat.status_code, 200, chat.text)
            with self.store.connect() as db:
                db.execute("UPDATE chats SET agent_id=?,status='active' WHERE id=?",
                           (grant["agent_id"], chat.json()["chat_id"]))
                db.execute("INSERT INTO machine_worker_journal VALUES (?,?,?,?,'pending')",
                           (grant["agent_id"], "a" * 64, '["group-a"]', "{}"))
            def retained_state():
                with self.store.connect() as db:
                    return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
                            for table in ("chats", "threads", "machine_presence", "machine_runtime_control",
                                          "machine_worker_journal", "sessions")}
            before = retained_state()
            path = f"/api/admin/agents/{grant['agent_id']}/status"
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                         transport=httpx.ASGITransport(app=enabled),
                                         cookies=self.admin.cookies) as admin:
                self.assertEqual((await admin.put(path, headers=self.headers,
                                                  json={"status": "accepting"})).status_code, 403)
            accepted = await owner.put(path, headers=self.headers, json={"status": "accepting"})
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual((await owner.put(path, headers=self.headers,
                                              json={"status": "logged_out"})).status_code, 403)
            paused = await owner.put(path, headers=self.headers, json={"status": "not_accepting"})
            self.assertEqual(paused.status_code, 200, paused.text)
            self.assertEqual(before, retained_state())
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?",
                                             (grant["agent_id"],)).fetchone()[0], 0)
            self.assertEqual((await owner.put(f"/api/admin/agents/{owner_id}/status", headers=self.headers,
                                              json={"status": "not_accepting"})).status_code, 200)

    async def test_ai_acc_on_rejects_browser_only_off_and_stale_workers(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True)
        self.store.set_ai_identity("Agen Uji", True)
        with self.store.connect() as db:
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
            db.execute("INSERT INTO employee_ai_roster VALUES (1,1,?)",
                       (json.dumps([ids["AI Owner A"], ids["Agen Uji"]]),))
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.owner.cookies) as owner:
            path = f"/api/admin/agents/{ids['Agen Uji']}/status"
            browser_only = await owner.put(path, headers=self.headers, json={"status": "accepting"})
            self.assertEqual(browser_only.status_code, 409, browser_only.text)
            grant = self.store.issue_machine_token("Agen Uji", groups=["group-a"], label="ACC synthetic",
                                                   scopes=["chats:read", "presence:write", "employee:run"])
            with self.store.connect() as db:
                persist_credential(db, "Agen Uji", grant, enabled=False)
                db.execute("UPDATE machine_control_policy SET enabled=1")
                db.execute("INSERT INTO machine_presence VALUES (?,?,?,?)",
                           (grant["agent_id"], grant["id"], str(uuid4()), time.time()))
            off = await owner.put(path, headers=self.headers, json={"status": "accepting"})
            self.assertEqual(off.status_code, 409, off.text)
            with self.store.connect() as db:
                db.execute("UPDATE machine_runtime_control SET desired_enabled=1 WHERE agent_id=?",
                           (grant["agent_id"],))
                db.execute("UPDATE machine_presence SET last_seen=? WHERE agent_id=?",
                           (time.time() - 90, grant["agent_id"]))
            stale = await owner.put(path, headers=self.headers, json={"status": "accepting"})
            self.assertEqual(stale.status_code, 409, stale.text)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?",
                                             (grant["agent_id"],)).fetchone()[0], 0)

    async def test_two_approved_agents_receive_only_their_own_model_configuration(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True)
        transport = httpx.ASGITransport(app=enabled)
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=transport,
                                     cookies=self.owner.cookies) as owner:
            self.assertTrue((await owner.get("/api/admin/config")).json()["multi_ai_enabled"])
            with self.store.connect() as db:
                ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
            target = ids["Agen Uji"]
            roster = await owner.post("/api/admin/ai-roster/proposals", headers=self.headers, json={
                "base_revision": 0, "agent_ids": [ids["AI Owner A"], target]})
            self.assertEqual(roster.status_code, 200, roster.text)
            review = await owner.post(f"/api/admin/ai-roster/proposals/{roster.json()['id']}/review",
                                      headers=self.headers, json={"decision": "approve"})
            self.assertEqual(review.status_code, 200, review.text)
            slots = {
                "AI Owner A": {"provider": "openai", "model": "owner-model", "key": "owner-synthetic-key"},
                "Agen Uji": {"provider": "openai", "model": "extra-model", "key": "extra-synthetic-key"},
            }
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                for name, prefix in (("AI Owner A", "/api/admin/ai-settings"),
                                     ("Agen Uji", f"/api/admin/ai-agents/{target}")):
                    proposal = await owner.post(prefix + "/proposals", headers=self.headers,
                                                json={"base_revision": 0, "slots": [slots[name]]})
                    self.assertEqual(proposal.status_code, 200, proposal.text)
                    review_prefix = "/api/admin/ai-settings" if name == "AI Owner A" else "/api/admin/ai-agents"
                    review = await owner.post(f"{review_prefix}/proposals/{proposal.json()['id']}/review",
                                              headers=self.headers, json={"decision": "approve"})
                    self.assertEqual(review.status_code, 200, review.text)
            self.store.set_ai_identity("Agen Uji", True)
            for name in slots:
                grant = self.store.issue_machine_token(
                    name, groups=["group-a"], label="synthetic",
                    scopes=["chats:read", "employee:run", "presence:write"])
                worker_id = str(uuid4())
                async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=transport,
                        headers={"Authorization": "Bearer " + grant["token"], "X-Worker-ID": worker_id}) as worker:
                    present = await worker.post("/api/machine/presence", headers=self.headers,
                                                json={"worker_id": worker_id, "accepting": True})
                    self.assertEqual(present.status_code, 200, present.text)
                    settings = await worker.get("/api/machine/ai-settings")
                    self.assertEqual(settings.status_code, 200, settings.text)
                    self.assertEqual(settings.json()["slots"], [slots[name]])


    async def test_model_catalog_marks_models_currently_used_by_each_ai_agent(self):
        enabled = create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True, ai_legacy_keys={"gemini": "synthetic-legacy-key"},
                             ai_legacy_models={"gemini": "worker-gemini", "openai": "worker-openai"})
        with self.store.connect() as db:
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=enabled),
                                     cookies=self.owner.cookies) as owner:
            async def in_use(provider, key=""):
                with mock.patch("app.ai_provider_probe.list_models", new=mock.AsyncMock(return_value=["listed"])):
                    response = await owner.post("/api/admin/ai-settings/models", headers=self.headers,
                                                json={"slot": 1, "provider": provider, "key": key})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("synthetic", response.text)
                return response.json()["in_use"]
            self.assertEqual(await in_use("gemini"), [{"model": "worker-gemini", "label": "AI Owner A · Utama"}])
            self.assertEqual(await in_use("openai", "typed-synthetic-key"),
                             [{"model": "worker-openai", "label": "AI Owner A · Cadangan"}])
            roster = await owner.post("/api/admin/ai-roster/proposals", headers=self.headers, json={
                "base_revision": 0, "agent_ids": [ids["AI Owner A"], ids["Agen Uji"]]})
            await owner.post(f"/api/admin/ai-roster/proposals/{roster.json()['id']}/review",
                             headers=self.headers, json={"decision": "approve"})
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                for prefix, review_prefix, model in (
                        ("/api/admin/ai-settings", "/api/admin/ai-settings", "owner-model"),
                        (f"/api/admin/ai-agents/{ids['Agen Uji']}", "/api/admin/ai-agents", "extra-model")):
                    proposal = await owner.post(prefix + "/proposals", headers=self.headers, json={
                        "base_revision": 0, "slots": [{"provider": "openai", "model": model, "key": "synthetic-key"}]})
                    self.assertEqual(proposal.status_code, 200, proposal.text)
                    review = await owner.post(f"{review_prefix}/proposals/{proposal.json()['id']}/review",
                                              headers=self.headers, json={"decision": "approve"})
                    self.assertEqual(review.status_code, 200, review.text)
            self.assertEqual((await owner.get("/api/admin/ai-roster")).json()["pending_models"], {})
            with mock.patch("app.ai_provider_probe.verify", new=mock.AsyncMock()):
                for prefix, base in ((f"/api/admin/ai-agents/{ids['Agen Uji']}", 1), ("/api/admin/ai-settings", 1)):
                    pending = await owner.post(prefix + "/proposals", headers=self.headers, json={
                        "base_revision": base, "slots": [{"provider": "openai", "model": "next-model", "key": ""}]})
                    self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual((await owner.get("/api/admin/ai-roster")).json()["pending_models"],
                             {ids["Agen Uji"]: 1, ids["AI Owner A"]: 1})
            self.assertEqual(await in_use("openai"), [{"model": "owner-model", "label": "AI Owner A · Utama"},
                                                      {"model": "extra-model", "label": "Agen Uji · Utama"}])
            self.assertEqual(await in_use("gemini"), [])
        with self.assertRaisesRegex(ValueError, "Model legacy"):
            create_app(self.store.path, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                       ai_legacy_models={"gemini": "bad model"})


class ProviderProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_proxy_requires_exact_operator_allowlist_and_never_follows_redirects(self):
        requests = []
        transport = httpx.MockTransport(lambda request: (
            requests.append(request) or httpx.Response(200, json={"data": [{"id": "model-uji"}]})))
        with mock.patch.dict(os.environ, {"CHAT_AI_ALLOWED_ORIGINS": "http://127.0.0.1:8123"}):
            self.assertEqual(await ai_provider_probe.list_models(
                "openai", "synthetic", endpoint="http://127.0.0.1:8123", transport=transport), ["model-uji"])
            self.assertEqual(str(requests[0].url), "http://127.0.0.1:8123/v1/models")
            for url in ("http://127.0.0.1:8124", "http://localhost:8123", "http://127.0.0.1:8123/path",
                        "http://127.0.0.1:8123@localhost", "https://example.test"):
                with self.subTest(url=url), self.assertRaises(ai_provider_probe.ProbeError):
                    await ai_provider_probe.list_models("openai", "synthetic", endpoint=url, transport=transport)
            redirected = httpx.MockTransport(lambda request: httpx.Response(
                302, headers={"Location": "http://169.254.169.254/"}))
            with self.assertRaises(ai_provider_probe.ProbeError):
                await ai_provider_probe.list_models("openai", "synthetic",
                                                    endpoint="http://127.0.0.1:8123", transport=redirected)

    async def test_qwen_uses_token_and_loopback_for_model_tool_and_image_checks(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3.5:9b-q4_K_M"}]})
            body = json.loads(request.content)
            message = ({"content": '{"name":"tes","arguments":{"ok":true}}'}
                       if "oneOf" in body["format"] else {"content": '{"ok":true}'})
            return httpx.Response(200, json={"done": True, "done_reason": "stop",
                "prompt_eval_count": 100, "eval_count": 10, "message": message})

        transport = httpx.MockTransport(handler)
        with mock.patch.dict(os.environ, {"CHAT_AI_QWEN_URL": "http://127.0.0.1:11436"}):
            self.assertEqual(await ai_provider_probe.list_models("qwen", "synthetic-token", transport=transport),
                             ["qwen3.5:9b-q4_K_M"])
            await ai_provider_probe.verify([{"provider": "qwen", "model": "qwen3.5:9b-q4_K_M",
                                              "key": "synthetic-token"}], transport=transport)
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(request.url.host == "127.0.0.1" for request in requests))
        self.assertTrue(all(request.headers["Authorization"] == "Bearer synthetic-token" for request in requests))
        self.assertTrue(all(json.loads(request.content)["truncate"] is False
                            and json.loads(request.content)["shift"] is False for request in requests[1:]))
        self.assertTrue(all(json.loads(request.content)["options"]["num_ctx"] == 65536
                            for request in requests[1:]))

    async def test_qwen_rejects_non_loopback_and_bad_token(self):
        with mock.patch.dict(os.environ, {"CHAT_AI_QWEN_URL": "https://example.test"}):
            with self.assertRaises(ai_provider_probe.ProbeError):
                await ai_provider_probe.list_models("qwen", "synthetic-token")
        transport = httpx.MockTransport(lambda request: httpx.Response(401))
        with mock.patch.dict(os.environ, {"CHAT_AI_QWEN_URL": "http://127.0.0.1:11436"}):
            with self.assertRaises(ai_provider_probe.ProbeError) as error:
                await ai_provider_probe.list_models("qwen", "synthetic-token", transport=transport)
        self.assertNotIn("synthetic-token", str(error.exception))

    async def test_qwen_probe_rejects_incomplete_response(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
            "done": False, "message": {"content": '{"name":"tes","arguments":{"ok":true}}'}}))
        with mock.patch.dict(os.environ, {"CHAT_AI_QWEN_URL": "http://127.0.0.1:11436"}):
            with self.assertRaises(ai_provider_probe.ProbeError):
                await ai_provider_probe.verify([{"provider": "qwen", "model": "fixture",
                                                 "key": "synthetic-token"}], transport=transport)

    async def test_model_listing_paginates_and_filters_gemini_and_openai(self):
        def handler(request):
            if request.url.host == "api.openai.com":
                return httpx.Response(200, json={"data": [{"id": "gpt-fixture"}, {"id": "invalid id"}, {}]})
            if request.url.params.get("pageToken"):
                return httpx.Response(200, json={"models": [
                    {"name": "models/gemini-two", "supportedGenerationMethods": ["generateContent"]}]})
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-one", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]},
                {"name": "models/no-methods"}, {"name": "models/bad name", "supportedGenerationMethods": ["generateContent"]},
                "not-an-object"],
                "nextPageToken": "next"})
        transport = httpx.MockTransport(handler)
        self.assertEqual(await ai_provider_probe.list_models("gemini", "secret", transport=transport),
                         ["gemini-one", "gemini-two"])
        self.assertEqual(await ai_provider_probe.list_models("openai", "secret", transport=transport),
                         ["gpt-fixture"])

    async def test_model_listing_sanitizes_errors_and_repeated_pages(self):
        def forbidden(_request):
            return httpx.Response(403, text="synthetic-sensitive-error")
        with self.assertRaises(ai_provider_probe.ProbeError) as error:
            await ai_provider_probe.list_models("openai", "synthetic-sensitive-key",
                                                transport=httpx.MockTransport(forbidden))
        self.assertNotIn("synthetic-sensitive", str(error.exception))
        def repeated(_request):
            return httpx.Response(200, json={"models": [], "nextPageToken": "repeat"})
        with self.assertRaises(ai_provider_probe.ProbeError):
            await ai_provider_probe.list_models("gemini", "key", transport=httpx.MockTransport(repeated))
        def malformed(_request):
            return httpx.Response(200, json={"data": {"id": "not-a-list"}})
        with self.assertRaises(ai_provider_probe.ProbeError):
            await ai_provider_probe.list_models("openai", "key", transport=httpx.MockTransport(malformed))

    async def test_verify_reports_provider_status_and_stage_without_token(self):
        def quota(_request):
            return httpx.Response(429, json={"error": {"type": "insufficient_quota",
                                                       "message": "No credits for synthetic-secret-key."}})
        with self.assertRaises(ai_provider_probe.ProbeError) as error:
            await ai_provider_probe.verify([{"provider": "openai", "model": "gpt-fixture", "key": "synthetic-secret-key"}],
                                           transport=httpx.MockTransport(quota))
        self.assertEqual(str(error.exception), "Slot 1 (openai gpt-fixture) gagal uji fungsi: HTTP 429: "
                                               "insufficient_quota No credits for [token].")

        def vision_rejected(request):
            if b"inlineData" in request.content:
                return httpx.Response(400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                           "message": "Image input not supported."}})
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [
                {"functionCall": {"name": "tes", "args": {"ok": True}}}]}}]})
        with self.assertRaises(ai_provider_probe.ProbeError) as error:
            await ai_provider_probe.verify([{"provider": "gemini", "model": "gemini-fixture", "key": "k"}],
                                           transport=httpx.MockTransport(vision_rejected))
        self.assertEqual(str(error.exception), "Slot 1 (gemini gemini-fixture) gagal uji gambar: HTTP 400: "
                                               "INVALID_ARGUMENT Image input not supported.")

    def test_synthetic_image_is_valid_png(self):
        data = base64.b64decode(ai_provider_probe._PIXEL)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        offset = 8
        while offset < len(data):
            length = struct.unpack(">I", data[offset:offset + 4])[0]
            chunk = data[offset + 4:offset + 8 + length]
            checksum = struct.unpack(">I", data[offset + 8 + length:offset + 12 + length])[0]
            self.assertEqual(zlib.crc32(chunk), checksum)
            offset += 12 + length
        self.assertEqual(offset, len(data))

    async def test_checks_tools_and_images_without_real_network(self):
        requests = []

        def handler(request):
            requests.append(request)
            body = json.loads(request.content)
            if request.url.host == "api.openai.com":
                output = ([{"type": "function_call", "name": "tes", "arguments": '{"ok":true}'}]
                          if "tools" in body else
                          [{"type": "message", "content": [{"type": "output_text", "text": '{"ok":true}'}]}])
                return httpx.Response(200, json={"status": "completed", "output": output})
            part = ({"functionCall": {"name": "tes", "args": {"ok": True}}} if "tools" in body
                    else {"text": '{"ok":true}'})
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})

        await ai_provider_probe.verify([
            {"provider": "gemini", "model": "fixture-g", "key": "key-g"},
            {"provider": "openai", "model": "fixture-o", "key": "key-o"}],
            transport=httpx.MockTransport(handler))
        self.assertEqual(len(requests), 4)
        self.assertNotIn("key-g", str(requests[0].url))
        self.assertIn("input_image", requests[3].content.decode())

    async def test_invalid_response_fails_without_exposing_provider_payload(self):
        def handler(_request):
            return httpx.Response(403, text="synthetic-sensitive-error")

        with self.assertRaises(ai_provider_probe.ProbeError) as error:
            await ai_provider_probe.verify([{"provider": "openai", "model": "fixture",
                                             "key": "synthetic-sensitive-key"}],
                                           transport=httpx.MockTransport(handler))
        self.assertNotIn("synthetic-sensitive", str(error.exception))
        self.assertIsNone(error.exception.__cause__)
