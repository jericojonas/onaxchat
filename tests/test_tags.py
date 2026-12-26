from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from app import create_app
from tags import catalog, prepare_schema
from storage import Store


class TagCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = create_app(Path(directory.name) / "chat.sqlite3")
        self.store = self.app.state.store
        self.headers = {"X-Requested-With": "chat-platform"}
        self.clients = []
        for attribute, role in (("admin", "admin"), ("agent", "agent")):
            self.store.create_agent("Synthetic " + role, "synthetic-password", role=role, groups=["group-a"])
            client = self.client()
            result = await client.post("/api/agent/login", headers=self.headers,
                json={"name": "Synthetic " + role, "password": "synthetic-password"})
            self.assertEqual(result.status_code, 200, result.text)
            setattr(self, attribute, client)
        self.customer = self.client()
        result = await self.customer.post("/api/customer/chats", headers=self.headers,
            json={"brand": "group-a", "name": "Synthetic", "login_id": "test1", "category": "Pertanyaan umum"})
        self.assertEqual(result.status_code, 200, result.text)
        self.chat = result.json()
        self.customer.headers["Authorization"] = "Bearer " + self.chat["token"]
        self.path = "/api/admin/tags/group-a"

    def client(self):
        client = httpx.AsyncClient(base_url="http://127.0.0.1:8890",
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1)))
        self.addAsyncCleanup(client.aclose)
        return client

    async def test_admin_only_group_scoped_names_and_real_metadata(self):
        for method, suffix, body in (("GET", "", None), ("POST", "", {"name": "Support"}),
                                    ("PUT", "/policy", {"remind": True}), ("DELETE", "/support", None)):
            response = await self.agent.request(method, self.path + suffix, headers=self.headers, json=body)
            self.assertEqual(response.status_code, 403, response.text)
        with patch("app.now", return_value="2026-11-24T13:00:00+00:00"):
            result = await self.admin.post(self.path, headers=self.headers, json={"name": "  Support   Issue "})
        self.assertEqual(result.status_code, 200, result.text)
        item = (await self.admin.get(self.path)).json()["items"][0]
        self.assertEqual((item["tag"], item["name"], item["author"], item["created_at"]),
            ("support issue", "Support Issue", "Synthetic admin", "2026-11-24T13:00:00+00:00"))
        duplicate = await self.admin.post(self.path, headers=self.headers, json={"name": "SUPPORT issue"})
        self.assertEqual(duplicate.status_code, 409)
        other = await self.admin.post("/api/admin/tags/group-b", headers=self.headers,
                                     json={"name": "Support Issue"})
        self.assertEqual(other.status_code, 200, other.text)
        for name in ("<script>", "x" * 71, "\u00df" * 40, "   "):
            invalid = await self.admin.post(self.path, headers=self.headers, json={"name": name})
            self.assertEqual(invalid.status_code, 422, invalid.text)
        longest = await self.admin.post(self.path, headers=self.headers, json={"name": "x" * 70})
        self.assertEqual(longest.status_code, 200, longest.text)
        missing = await self.admin.get("/api/admin/tags/missing")
        self.assertEqual(missing.status_code, 404)

    async def test_agent_reads_general_and_own_group_catalog_without_admin_or_write_access(self):
        for group, name in (("__general__", "Shared"), ("group-a", "Support"),
                            ("group-b", "Private other group")):
            response = await self.admin.post("/api/admin/tags/" + group,
                                            headers=self.headers, json={"name": name})
            self.assertEqual(response.status_code, 200, response.text)
        for group, name in (("__general__", "Shared"), ("group-a", "Support")):
            path = "/api/agent/tags/" + group
            response = await self.agent.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([item["name"] for item in response.json()["items"]], [name])
            self.assertEqual((await self.customer.get(path)).status_code, 401)
            for method, suffix, body in (("POST", "", {"name": "Forbidden"}),
                                        ("PUT", "/policy", {"remind": True}),
                                        ("DELETE", "/" + name.lower(), None)):
                self.assertEqual((await self.agent.request(method, path + suffix,
                    headers=self.headers, json=body)).status_code, 405 if not suffix else 404)
                self.assertEqual((await self.agent.request(method,
                    path.replace("/agent/", "/admin/") + suffix,
                    headers=self.headers, json=body)).status_code, 403)
        for group in ("group-b", "missing"):
            self.assertEqual((await self.agent.get("/api/agent/tags/" + group)).status_code, 404)
        with self.store.connect() as db:
            db.execute("DELETE FROM agent_groups WHERE agent_id=(SELECT id FROM agents WHERE name=?)",
                       ("Synthetic agent",))
        self.assertEqual((await self.agent.get("/api/agent/tags/group-a")).status_code, 404)
        self.assertEqual((await self.agent.get("/api/agent/tags/__general__")).status_code, 200)

    async def test_deleted_catalog_choice_keeps_history_and_does_not_reappear_on_reopen(self):
        response = await self.admin.put(f"/api/agent/chats/{self.chat['chat_id']}/tags",
                                       headers=self.headers, json={"tag": "Support", "active": True})
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.admin.delete(self.path + "/support", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.connect() as db:
            prepare_schema(db)
            self.assertEqual(db.execute("SELECT tag FROM thread_tags").fetchone()[0], "support")
            self.assertEqual(db.execute("SELECT deleted FROM tag_catalog WHERE tag='support'").fetchone()[0], 1)
        self.assertEqual((await self.admin.get(self.path)).json()["items"], [])
        private = (await self.admin.get(f"/api/agent/chats/{self.chat['chat_id']}")).json()
        self.assertEqual(private["tags"], ["support"])
        self.assertEqual(private["available_tags"], [])
        recreated = await self.admin.post(self.path, headers=self.headers, json={"name": "Support"})
        self.assertEqual(recreated.status_code, 200, recreated.text)
        self.assertEqual(len((await self.admin.get(self.path)).json()["items"]), 1)

    async def test_reminder_and_choices_are_scoped_and_never_exposed_to_customers(self):
        self.assertFalse((await self.admin.get(self.path)).json()["remind"])
        response = await self.admin.put(self.path + "/policy", headers=self.headers, json={"remind": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((await self.admin.get("/api/admin/tags/group-b")).json()["remind"])
        await self.admin.post(self.path, headers=self.headers, json={"name": "Support"})
        private = (await self.admin.get(f"/api/agent/chats/{self.chat['chat_id']}")).json()
        self.assertTrue(private["tag_reminder"])
        self.assertEqual(private["available_tags"][0]["name"], "Support")
        public = (await self.customer.get(f"/api/customer/chats/{self.chat['chat_id']}")).json()
        self.assertEqual(public["available_tags"], [])
        self.assertFalse(public["tag_reminder"])

    async def test_agent_can_apply_only_active_catalog_choices_from_the_chat_group(self):
        path = f"/api/agent/chats/{self.chat['chat_id']}"
        headers = {**self.headers, "X-Chat-Thread": self.chat["thread_id"]}
        claimed = await self.agent.post(path + "/claim", headers=headers)
        self.assertEqual(claimed.status_code, 200, claimed.text)
        unknown = await self.agent.put(path + "/tags", headers=headers,
                                       json={"tag": "New agent tag", "active": True})
        self.assertEqual(unknown.status_code, 403, unknown.text)
        self.assertEqual((await self.admin.get(self.path)).json()["items"], [])
        await self.admin.post("/api/admin/tags/group-b", headers=self.headers,
                              json={"name": "Other group"})
        other = await self.agent.put(path + "/tags", headers=headers,
                                    json={"tag": "Other group", "active": True})
        self.assertEqual(other.status_code, 403, other.text)
        await self.admin.post(self.path, headers=self.headers, json={"name": "Support"})
        applied = await self.agent.put(path + "/tags", headers=headers,
                                      json={"tag": "SUPPORT", "active": True})
        self.assertEqual(applied.status_code, 200, applied.text)
        await self.admin.delete(self.path + "/support", headers=self.headers)
        deleted = await self.agent.put(path + "/tags", headers=headers,
                                      json={"tag": "support", "active": True})
        self.assertEqual(deleted.status_code, 403, deleted.text)
        removed = await self.agent.put(path + "/tags", headers=headers,
                                      json={"tag": "support", "active": False})
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual((await self.admin.get(self.path)).json()["items"], [])

    async def test_legacy_backfill_does_not_invent_author_or_creation_timestamp(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO thread_tags VALUES (?,?,?)",
                       (self.chat["thread_id"], self.chat["chat_id"], "legacy"))
            prepare_schema(db)
        item = (await self.admin.get(self.path)).json()["items"][0]
        self.assertEqual(item["name"], "legacy")
        self.assertIsNone(item["author"])
        self.assertIsNone(item["created_at"])

    async def test_general_tags_work_in_existing_and_future_groups_without_routing_membership(self):
        general = "/api/admin/tags/__general__"
        result = await self.admin.post(general, headers=self.headers, json={"name": "Support"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.admin.post(general, headers=self.headers,
            json={"name": "SUPPORT"})).status_code, 409)
        self.assertEqual((await self.agent.post(general, headers=self.headers,
            json={"name": "Unauthorized"})).status_code, 403)
        path = f"/api/agent/chats/{self.chat['chat_id']}"
        self.assertEqual((await self.agent.post(path + "/claim", headers=self.headers)).status_code, 200)
        applied = await self.agent.put(path + "/tags", headers=self.headers,
                                      json={"tag": "Support", "active": True})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual((await self.admin.get(self.path)).json()["items"], [])
        self.assertEqual((await self.admin.post(self.path, headers=self.headers,
            json={"name": "SUPPORT"})).status_code, 200)
        snapshot = (await self.agent.get(path)).json()
        self.assertEqual([item["tag"] for item in snapshot["available_tags"]], ["support"])
        self.store.save_group("future", "Future")
        with self.store.connect() as db:
            for group in ("group-b", "future"):
                self.assertEqual([item["tag"] for item in catalog(db, group, include_general=True)["items"]], ["support"])
            self.assertFalse(db.execute("SELECT 1 FROM chat_groups WHERE id='__general__'").fetchone())
        isolated = Store(self.store.path.parent / "other-family.sqlite3")
        with isolated.connect() as db:
            self.assertEqual(catalog(db, "group-a", include_general=True)["items"], [])

    async def test_general_deletion_preserves_history_without_backfilling_group_copies(self):
        general = "/api/admin/tags/__general__"
        await self.admin.post(general, headers=self.headers, json={"name": "Shared"})
        path = f"/api/agent/chats/{self.chat['chat_id']}"
        await self.agent.post(path + "/claim", headers=self.headers)
        self.assertEqual((await self.admin.put(path + "/tags", headers=self.headers,
            json={"tag": "Shared", "active": True})).status_code, 200)
        self.assertEqual((await self.admin.delete(general + "/shared", headers=self.headers)).status_code, 200)
        reopened = Store(self.store.path)
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tag_catalog WHERE tag='shared'").fetchone()[0], 0)
        snapshot = (await self.agent.get(path)).json()
        self.assertEqual(snapshot["tags"], ["shared"])
        self.assertEqual(snapshot["available_tags"], [])
        self.assertEqual((await self.agent.put(path + "/tags", headers=self.headers,
            json={"tag": "Shared", "active": True})).status_code, 403)
        self.assertEqual((await self.agent.put(path + "/tags", headers=self.headers,
            json={"tag": "Shared", "active": False})).status_code, 200)

    async def test_general_reminder_is_default_but_keeps_explicit_group_override(self):
        result = await self.admin.put("/api/admin/tags/__general__/policy",
                                      headers=self.headers, json={"remind": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue((await self.admin.get(self.path)).json()["remind"])
        await self.admin.put(self.path + "/policy", headers=self.headers, json={"remind": False})
        self.assertFalse((await self.admin.get(self.path)).json()["remind"])
        self.assertTrue((await self.admin.get("/api/admin/tags/group-b")).json()["remind"])
