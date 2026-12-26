import tempfile
import unittest
import json
from pathlib import Path

import httpx

import knowledge_base
from app import create_app


class KnowledgeBaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.source = Path(self.directory.name) / "workspace_a" / "knowledge.md"
        self.source.parent.mkdir()
        self.source.write_text("# Pertama\nPengetahuan sintetis\n# Kedua\nTeks lain\n", encoding="utf-8")
        self.app = create_app(Path(self.directory.name) / "chat.sqlite3", knowledge_enabled=True,
                              knowledge_source=self.source, knowledge_source_family="workspace_a",
                              knowledge_document_enabled=True)
        self.store = self.app.state.store
        self.headers = {"X-Requested-With": "chat-platform"}
        for name, role in (("AI Owner A", "admin"), ("Admin Lain", "admin"), ("Agen Uji", "agent")):
            self.store.create_agent(name, "password-ujian-aman", role=role, groups=["group-a"])
        self.store.set_ai_identity("AI Owner A", True)
        self.store.configure_knowledge_owner("workspace_a")
        self.owner = await self.login("AI Owner A")
        self.admin = await self.login("Admin Lain")
        self.agent = await self.login("Agen Uji")
        grant = self.store.issue_machine_token(
            "AI Owner A", groups=["group-a"], label="Uji", scopes=["chats:read", "employee:run"])
        self.machine = self.client(grant["token"])
        self.owner_id = (await self.owner.get("/api/agent/me")).json()["id"]

    def client(self, token=None):
        client = httpx.AsyncClient(
            base_url="http://127.0.0.1:8890", transport=httpx.ASGITransport(app=self.app),
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def login(self, name):
        client = self.client()
        response = await client.post("/api/agent/login", headers=self.headers,
                                     json={"name": name, "password": "password-ujian-aman"})
        self.assertEqual(response.status_code, 200, response.text)
        return client

    async def propose(self, client, content, base):
        return await client.post("/api/admin/knowledge/proposals", headers=self.headers,
                                 json={"content": content, "base_revision": base})

    async def review(self, client, proposal, decision):
        return await client.post(f"/api/admin/knowledge/proposals/{proposal}/review",
                                 headers=self.headers, json={"decision": decision})

    async def test_agent_list_marks_owner_and_ai_independently(self):
        self.store.set_ai_identity("Agen Uji", True)
        response = await self.admin.get("/api/agent/agents")
        self.assertEqual(response.status_code, 200)
        agents = {item["login_name"]: item for item in response.json()}
        self.assertTrue(agents["AI Owner A"]["is_owner"])
        self.assertTrue(agents["AI Owner A"]["is_ai"])
        self.assertFalse(agents["Agen Uji"]["is_owner"])
        self.assertTrue(agents["Agen Uji"]["is_ai"])
        self.assertFalse(agents["Admin Lain"]["is_owner"])
        self.assertFalse(agents["Admin Lain"]["is_ai"])

    async def test_only_owner_can_publish_with_stale_protection_and_history(self):
        self.assertEqual((await self.agent.get("/api/admin/knowledge")).status_code, 403)
        self.assertEqual((await self.machine.get("/api/admin/knowledge")).status_code, 403)
        self.assertEqual((await self.machine.get("/api/machine/knowledge")).json(),
                         {"family": "workspace_a", "revision": 0, "content": ""})
        first = await self.propose(self.admin, "Panduan sintetis pertama", 0)
        self.assertEqual(first.status_code, 200, first.text)
        first_id = first.json()["id"]
        second = await self.propose(self.admin, "Panduan sintetis kedua", 0)
        self.assertEqual(second.status_code, 200)
        self.assertEqual((await self.machine.get("/api/machine/knowledge")).json()["content"], "")
        self.assertEqual((await self.review(self.admin, first_id, "approve")).status_code, 403)
        self.assertEqual((await self.review(self.owner, first_id, "approve")).status_code, 200)
        active = (await self.machine.get("/api/machine/knowledge")).json()
        self.assertEqual((active["revision"], active["content"]), (1, "Panduan sintetis pertama"))
        self.assertEqual((await self.review(self.owner, second.json()["id"], "approve")).status_code, 409)
        self.assertEqual((await self.propose(self.admin, "Perubahan lama", 0)).status_code, 409)
        self.assertEqual((await self.review(self.owner, first_id, "approve")).status_code, 409)
        self.assertEqual((await self.review(self.owner, second.json()["id"], "reject")).status_code, 200)
        revert = await self.propose(self.owner, "", 1)
        self.assertEqual(revert.status_code, 200)
        self.assertEqual((await self.review(self.owner, revert.json()["id"], "approve")).status_code, 200)
        info = (await self.owner.get("/api/admin/knowledge")).json()
        self.assertEqual((info["revision"], info["content"]), (2, ""))
        self.assertEqual({row["status"] for row in info["proposals"]}, {"approved", "rejected"})

    async def test_owner_password_and_role_are_protected_but_operator_can_recover(self):
        response = await self.admin.put(f"/api/admin/agents/{self.owner_id}/password",
                                        headers=self.headers, json={"password": "password-pengganti-aman"})
        self.assertEqual(response.status_code, 403)
        self.store.knowledge_enabled = False
        response = await self.admin.put(f"/api/admin/agents/{self.owner_id}/password",
                                        headers=self.headers, json={"password": "password-pengganti-aman"})
        self.assertEqual(response.status_code, 403)
        response = await self.admin.put(f"/api/admin/agents/{self.owner_id}/role",
                                        headers=self.headers, json={"role": "agent"})
        self.assertEqual(response.status_code, 403)
        self.store.knowledge_enabled = True
        response = await self.admin.put(f"/api/admin/agents/{self.owner_id}/role",
                                        headers=self.headers, json={"role": "agent"})
        self.assertEqual(response.status_code, 403)
        self.store.recover_knowledge_owner_password("password-pemulihan-aman")
        self.assertEqual((await self.owner.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await self.machine.get("/api/machine/knowledge")).status_code, 200)
        response = await self.owner.post("/api/agent/login", headers=self.headers,
                                         json={"name": "AI Owner A", "password": "password-pemulihan-aman"})
        self.assertEqual(response.status_code, 200)

    async def test_owner_remains_authorized_when_ai_identity_is_removed(self):
        self.store.set_ai_identity("AI Owner A", False)
        self.assertEqual((await self.admin.get("/api/admin/knowledge")).status_code, 200)
        self.assertNotEqual((await self.machine.get("/api/machine/knowledge")).status_code, 200)
        proposal = await self.propose(self.admin, "Panduan baru", 0)
        self.assertEqual(proposal.status_code, 200, proposal.text)
        self.assertEqual((await self.review(self.owner, proposal.json()["id"], "approve")).status_code, 200)
        self.store.recover_knowledge_owner_password("password-pemulihan-aman")
        with self.store.connect() as db:
            db.execute("UPDATE agents SET suspended=1 WHERE id=?", (self.owner_id,))
        self.assertEqual((await self.admin.get("/api/admin/knowledge")).status_code, 503)
        with self.assertRaises(ValueError):
            self.store.configure_knowledge_owner("workspace_b")

    async def test_source_is_read_only_admin_scoped_and_preserves_full_content(self):
        body = ("Awal sintetis\n# Pertama\n" + "x" * 200001 +
                "\n```\n```bukan penutup\n# Bukan kategori\n```\n# Kedua\nTeks lain\n")
        self.source.write_text(body, encoding="utf-8")
        self.assertEqual((await self.agent.get("/api/admin/knowledge/source")).status_code, 403)
        self.assertEqual((await self.machine.get("/api/admin/knowledge/source")).status_code, 403)
        response = await self.admin.get("/api/admin/knowledge/source")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["family"], "workspace_a")
        self.assertEqual(payload["content"], body)
        self.assertEqual(len(payload["sha256"]), 64)
        self.source.unlink()
        self.assertEqual((await self.admin.get("/api/admin/knowledge/source")).status_code, 503)

    async def test_source_family_mismatch_cannot_expose_another_family(self):
        other_source = Path(self.directory.name) / "workspace_b" / "knowledge.md"
        other_source.parent.mkdir()
        other_source.write_text("Pengetahuan sintetis keluarga lain", encoding="utf-8")
        other = create_app(Path(self.directory.name) / "chat.sqlite3", knowledge_enabled=True,
                           knowledge_source=other_source, knowledge_source_family="workspace_b")
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8890",
                                     transport=httpx.ASGITransport(app=other),
                                     cookies=self.admin.cookies) as client:
            response = await client.get("/api/admin/knowledge/source")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("Pengetahuan sintetis", response.text)

    async def test_source_rejects_oversized_and_invalid_content(self):
        self.source.write_bytes(b"x" * (1024 * 1024 + 1))
        self.assertEqual((await self.admin.get("/api/admin/knowledge/source")).status_code, 503)
        self.source.write_bytes(b"\xff")
        self.assertEqual((await self.admin.get("/api/admin/knowledge/source")).status_code, 503)

    async def test_source_cannot_follow_symlink_to_other_family(self):
        other = Path(self.directory.name) / "workspace_b" / "knowledge.md"
        other.parent.mkdir()
        other.write_text("Pengetahuan keluarga lain", encoding="utf-8")
        self.source.unlink()
        self.source.symlink_to(other)
        response = await self.admin.get("/api/admin/knowledge/source")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Pengetahuan keluarga lain", response.text)

    async def test_full_document_approval_is_isolated_from_supplement(self):
        original = "KB sintetis\n" + "x" * 200001
        knowledge_base.seed_document(self.store, "workspace_a", original)
        with self.assertRaises(knowledge_base.KnowledgeConflict):
            knowledge_base.seed_document(self.store, "workspace_a", "tidak menimpa")
        route = "/api/admin/knowledge/document"
        self.assertEqual((await self.agent.get(route)).status_code, 403)
        proposal = await self.admin.post(route + "/proposals", headers=self.headers,
                                         json={"content": original + "\nperubahan", "base_revision": 0})
        stale = await self.admin.post(route + "/proposals", headers=self.headers,
                                      json={"content": original + "\nlain", "base_revision": 0})
        self.assertEqual(proposal.status_code, 200)
        self.assertEqual(stale.status_code, 200)
        self.assertEqual((await self.machine.get("/api/machine/knowledge/document")).json()["content"], original)
        review = route + "/proposals/" + proposal.json()["id"] + "/review"
        stale_review = route + "/proposals/" + stale.json()["id"] + "/review"
        self.assertEqual((await self.admin.post(review, headers=self.headers,
                                                json={"decision": "approve"})).status_code, 403)
        self.assertEqual((await self.owner.post(review, headers=self.headers,
                                                json={"decision": "approve"})).json()["revision"], 1)
        self.assertEqual((await self.owner.post(stale_review, headers=self.headers,
                                                json={"decision": "approve"})).status_code, 409)
        self.assertEqual((await self.owner.post(stale_review, headers=self.headers,
                                                json={"decision": "reject"})).status_code, 200)
        history = (await self.admin.get(route)).json()
        self.assertEqual(history["content"], original + "\nperubahan")
        for item in history["proposals"]:
            self.assertEqual(item["base_content"], original)
        next_proposal = await self.admin.post(route + "/proposals", headers=self.headers,
                                              json={"content": original + "\nbaru", "base_revision": 1})
        self.assertEqual(next_proposal.status_code, 200)
        history = (await self.admin.get(route)).json()
        self.assertEqual(next(p for p in history["proposals"] if p["id"] == next_proposal.json()["id"])
                         ["base_content"], original + "\nperubahan")
        self.assertEqual((await self.machine.get("/api/machine/knowledge/document")).json()["content"],
                         original + "\nperubahan")
        self.assertEqual((await self.machine.get("/api/machine/knowledge")).json()["content"], "")
        self.assertIsNone((await self.admin.get(route)).json()["worker_revision"])
        with self.store.connect() as db:
            db.begin_write()
            db.execute("INSERT INTO machine_worker_state(agent_id,name,groups_json,payload,revision) "
                       "VALUES (?,?,?,?,?)",
                       (self.owner_id, "knowledge_document.json", '["group-a"]',
                        json.dumps({"family": "workspace_a", "revision": 1, "content": original + "\nperubahan"}), 1))
        self.assertEqual((await self.admin.get(route)).json()["worker_revision"], 1)

    async def test_document_seed_rejects_wrong_family_and_invalid_content(self):
        for family, content in (("workspace_b", "lain"), ("workspace_a", ""), ("workspace_a", "é" * 600000)):
            with self.subTest(family=family, size=len(content)):
                with self.assertRaises(ValueError):
                    knowledge_base.seed_document(self.store, family, content)

    async def test_review_captures_missing_legacy_pending_baseline(self):
        knowledge_base.seed_document(self.store, "workspace_a", "Versi awal")
        route = "/api/admin/knowledge/document"
        response = await self.admin.post(route + "/proposals", headers=self.headers,
                                         json={"content": "Versi baru", "base_revision": 0})
        proposal_id = response.json()["id"]
        with self.store.connect() as db:
            db.begin_write()
            db.execute("DELETE FROM employee_knowledge_document_bases WHERE proposal_id=?", (proposal_id,))
        review = await self.owner.post(route + f"/proposals/{proposal_id}/review",
                                       headers=self.headers, json={"decision": "approve"})
        self.assertEqual(review.status_code, 200)
        history = (await self.admin.get(route)).json()
        self.assertEqual(history["proposals"][0]["base_content"], "Versi awal")

    async def test_review_rejects_mismatched_saved_baseline(self):
        knowledge_base.seed_document(self.store, "workspace_a", "Versi awal")
        route = "/api/admin/knowledge/document"
        response = await self.admin.post(route + "/proposals", headers=self.headers,
                                         json={"content": "Versi baru", "base_revision": 0})
        proposal_id = response.json()["id"]
        with self.store.connect() as db:
            db.begin_write()
            db.execute("UPDATE employee_knowledge_document_bases SET content=? WHERE proposal_id=?",
                       ("Snapshot salah", proposal_id))
        review = await self.owner.post(route + f"/proposals/{proposal_id}/review",
                                       headers=self.headers, json={"decision": "approve"})
        self.assertNotEqual(review.status_code, 200)
        history = (await self.admin.get(route)).json()
        self.assertEqual((history["revision"], history["content"]), (0, "Versi awal"))
        self.assertEqual(history["proposals"][0]["status"], "pending")
