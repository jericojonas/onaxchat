import json
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path

import httpx

import ai_worker
from app import create_app


SECRET = "synthetic-panel-secret-0001"
BASE = "http://127.0.0.1:8890"


class FakeModel:
    """Scripted model: each entry is a list of calls or a callable(prompt) returning one."""

    def __init__(self, script):
        self.script = list(script)
        self.prompts = []

    async def call(self, system, prompt, functions):
        self.prompts.append((system, prompt, [item["name"] for item in functions]))
        step = self.script.pop(0)
        return step(prompt) if callable(step) else step


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.panel_requests = []
        self.panel_reply = {"status": 200, "json": {"terdaftar": True, "saldo": 15000}}

        def panel(request):
            self.panel_requests.append(request)
            return httpx.Response(self.panel_reply["status"], json=self.panel_reply["json"])

        self.app = create_app(Path(self.directory.name) / "chat.sqlite3", knowledge_enabled=True,
                              ai_settings_key=b"k" * 32, harness_enabled=True,
                              harness_transport=httpx.MockTransport(panel))
        self.store = self.app.state.store
        self.headers = {"X-Requested-With": "chat-platform"}
        for name in ("AI Owner A", "Admin Lain"):
            self.store.create_agent(name, "password-ujian-aman", role="admin", groups=["group-a"])
        self.store.set_ai_identity("AI Owner A", True)
        self.store.configure_knowledge_owner("workspace_a")
        self.owner = await self.login("AI Owner A")
        self.admin = await self.login("Admin Lain")

    def client(self, **kwargs):
        client = httpx.AsyncClient(base_url=BASE, transport=httpx.ASGITransport(
            app=self.app, client=("127.0.0.1", 1234)), **kwargs)
        self.addAsyncCleanup(client.aclose)
        return client

    async def login(self, name):
        client = self.client()
        result = await client.post("/api/agent/login", headers=self.headers,
                                   json={"name": name, "password": "password-ujian-aman"})
        self.assertEqual(result.status_code, 200, result.text)
        return client

    async def connection(self, **overrides):
        body = {"name": "Panel uji", "base_url": "https://panel.example.com/api", "auth_type": "bearer",
                "secret": SECRET, **overrides}
        result = await self.admin.post("/api/admin/harness/connections", headers=self.headers, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["id"]

    async def tool(self, connection_id, *, access="read", enable=True, **overrides):
        body = {"name": "cek_akun" if access == "read" else "buka_akun",
                "description": "Baca atau ubah akun pelanggan berdasarkan Login ID.",
                "connection_id": connection_id, "access": access,
                "method": "GET" if access == "read" else "POST",
                "path": "/members/{login_id}" if access == "read" else "/members/{login_id}/unlock",
                "parameters": {"type": "object", "properties": {"login_id": {"type": "string"}},
                               "required": ["login_id"]}, **overrides}
        result = await self.admin.post("/api/admin/harness/tools", headers=self.headers, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        identity = result.json()["id"]
        if enable:
            toggled = await self.owner.post(f"/api/admin/harness/tools/{identity}/enabled", headers=self.headers,
                                            json={"enabled": True, "revision": 1})
            self.assertEqual(toggled.status_code, 200, toggled.text)
        return identity

    async def view(self):
        result = await self.admin.get("/api/admin/harness")
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    # ---------- admin configuration ----------
    async def test_connection_secret_is_encrypted_and_never_returned(self):
        await self.connection()
        response = await self.admin.get("/api/admin/harness")
        self.assertNotIn(SECRET, response.text)
        self.assertEqual(response.json()["connections"][0]["secret_suffix"], "0001")
        with self.store.connect() as db:
            row = db.execute("SELECT ciphertext FROM harness_connections").fetchone()
        self.assertNotIn(SECRET, row["ciphertext"])
        config = await self.admin.get("/api/admin/config")
        self.assertTrue(config.json()["harness_enabled"])

    async def test_private_or_plain_http_targets_require_operator_allowlist(self):
        for url in ("http://panel.example.com", "https://127.0.0.1:9000", "https://localhost", "https://10.0.0.5"):
            with self.subTest(url=url):
                result = await self.admin.post("/api/admin/harness/connections", headers=self.headers, json={
                    "name": "Privat", "base_url": url, "auth_type": "none"})
                self.assertEqual(result.status_code, 422, result.text)
        with unittest.mock.patch.dict("os.environ", {"CHAT_HARNESS_PRIVATE_HOSTS": "127.0.0.1:9000"}):
            result = await self.admin.post("/api/admin/harness/connections", headers=self.headers, json={
                "name": "Lokal", "base_url": "http://127.0.0.1:9000", "auth_type": "none"})
        self.assertEqual(result.status_code, 200, result.text)
        for url in ("https://user:pw@panel.example.com", "https://panel.example.com?x=1"):
            result = await self.admin.post("/api/admin/harness/connections", headers=self.headers, json={
                "name": "Salah", "base_url": url, "auth_type": "none"})
            self.assertEqual(result.status_code, 422)

    async def test_only_owner_enables_and_any_edit_disables_again(self):
        connection = await self.connection()
        tool = await self.tool(connection, enable=False)
        denied = await self.admin.post(f"/api/admin/harness/tools/{tool}/enabled", headers=self.headers,
                                       json={"enabled": True, "revision": 1})
        self.assertEqual(denied.status_code, 403)
        enabled = await self.owner.post(f"/api/admin/harness/tools/{tool}/enabled", headers=self.headers,
                                        json={"enabled": True, "revision": 1})
        self.assertEqual(enabled.status_code, 200)
        self.assertTrue((await self.view())["tools"][0]["enabled"])
        edited = await self.admin.put(f"/api/admin/harness/tools/{tool}", headers=self.headers, json={
            "name": "cek_akun", "description": "Deskripsi baru untuk membaca akun.", "connection_id": connection,
            "access": "read", "method": "GET", "path": "/members/{login_id}", "revision": 1,
            "parameters": {"type": "object", "properties": {"login_id": {"type": "string"}}, "required": ["login_id"]}})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertFalse((await self.view())["tools"][0]["enabled"])
        stale = await self.owner.post(f"/api/admin/harness/tools/{tool}/enabled", headers=self.headers,
                                      json={"enabled": True, "revision": 1})
        self.assertEqual(stale.status_code, 409)

    async def test_changing_connection_target_disables_tools(self):
        connection = await self.connection()
        await self.tool(connection)
        result = await self.admin.put(f"/api/admin/harness/connections/{connection}", headers=self.headers, json={
            "name": "Panel uji", "base_url": "https://other.example.com/api", "auth_type": "bearer", "secret": "",
            "revision": 1})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse((await self.view())["tools"][0]["enabled"])

    async def test_tool_definition_validation(self):
        connection = await self.connection()
        invalid = [
            {"name": "selesai"}, {"name": "Cek Akun"},
            {"access": "read", "method": "POST"},
            {"path": "https://evil.example.com/x"}, {"path": "/x/{tidak_ada}"},
            {"parameters": {"type": "object", "properties": {"a": {"type": "object"}}}},
        ]
        for override in invalid:
            with self.subTest(override=override):
                body = {"name": "cek_akun", "description": "Baca akun pelanggan sintetis.", "connection_id": connection,
                        "access": "read", "method": "GET", "path": "/members/{login_id}",
                        "parameters": {"type": "object", "properties": {"login_id": {"type": "string"}},
                                       "required": ["login_id"]}, **override}
                result = await self.admin.post("/api/admin/harness/tools", headers=self.headers, json=body)
                self.assertEqual(result.status_code, 422, result.text)

    async def test_read_tool_list_requires_owner_and_rejects_stale_or_invalid_batches(self):
        connection = await self.connection()
        endpoint = f"/api/admin/harness/connections/{connection}/read-tools"
        tool = {"name": "cek_akun", "description": "Baca akun pelanggan sintetis.", "method": "GET",
                "path": "/members/{login_id}",
                "parameters": {"type": "object", "properties": {"login_id": {"type": "string"}},
                               "required": ["login_id"]}}
        snapshot = {"connection_revision": 1, "revisions": {}}
        result = await self.admin.post(endpoint, headers=self.headers, json={"tools": [tool], **snapshot})
        self.assertEqual(result.status_code, 200, result.text)
        saved = (await self.view())["tools"][0]
        self.assertFalse(saved["enabled"])
        snapshot = {"connection_revision": 1, "revisions": {"cek_akun": 1}}
        denied = await self.admin.post(endpoint + "/enabled", headers=self.headers,
                                       json={"enabled": True, **snapshot})
        self.assertEqual(denied.status_code, 403)
        approved = await self.owner.post(endpoint + "/enabled", headers=self.headers,
                                         json={"enabled": True, **snapshot})
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertTrue((await self.view())["tools"][0]["enabled"])
        invalid = await self.admin.post(endpoint, headers=self.headers, json={
            "tools": [{**tool, "description": "Deskripsi baru untuk membaca akun."},
                      {**tool, "name": "ubah_akun", "method": "POST"}], **snapshot})
        self.assertEqual(invalid.status_code, 422)
        bad_schema = await self.admin.post(endpoint, headers=self.headers, json={
            "tools": [{**tool, "parameters": {"type": "object", "properties": {}, "required": [[]]}}],
            **snapshot})
        self.assertEqual(bad_schema.status_code, 422)
        current = (await self.view())["tools"][0]
        self.assertEqual((current["revision"], current["enabled"]), (1, True))
        changed = await self.admin.post(endpoint, headers=self.headers, json={
            "tools": [{**tool, "description": "Deskripsi baru untuk membaca akun."}], **snapshot})
        self.assertEqual(changed.status_code, 200, changed.text)
        current = (await self.view())["tools"][0]
        self.assertEqual((current["revision"], current["enabled"]), (2, False))
        stale = await self.owner.post(endpoint + "/enabled", headers=self.headers,
                                      json={"enabled": True, **snapshot})
        self.assertEqual(stale.status_code, 409)
        self.assertFalse((await self.view())["tools"][0]["enabled"])
        stale_connection = await self.admin.post(endpoint, headers=self.headers, json={
            "tools": [tool], "connection_revision": 2, "revisions": {"cek_akun": 2}})
        self.assertEqual(stale_connection.status_code, 409)

    async def test_read_tool_list_preserves_unmentioned_tools_and_uses_worker(self):
        connection = await self.connection()
        existing = await self.tool(connection, enable=True)
        endpoint = f"/api/admin/harness/connections/{connection}/read-tools"
        tool = {"name": "cek_status", "description": "Baca status akun pelanggan.", "method": "GET",
                "path": "/members/{login_id}",
                "parameters": {"type": "object", "properties": {"login_id": {"type": "string"}},
                               "required": ["login_id"]}}
        snapshot = {"connection_revision": 1, "revisions": {"cek_akun": 1}}
        result = await self.admin.post(endpoint, headers=self.headers, json={"tools": [tool], **snapshot})
        self.assertEqual(result.status_code, 200, result.text)
        saved = {item["name"]: item for item in (await self.view())["tools"]}
        self.assertEqual(saved["cek_akun"]["id"], existing)
        self.assertTrue(saved["cek_akun"]["enabled"])
        self.assertFalse(saved["cek_status"]["enabled"])
        await self.tool(connection, access="write", enable=False)
        conflict = await self.admin.post(endpoint, headers=self.headers, json={
            "tools": [{**tool, "name": "buka_akun"}],
            "connection_revision": 1, "revisions": {"cek_akun": 1, "cek_status": 1}})
        self.assertEqual(conflict.status_code, 409)
        snapshot["revisions"]["cek_status"] = 1
        enabled = await self.owner.post(endpoint + "/enabled", headers=self.headers,
                                        json={"enabled": True, **snapshot})
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.model = FakeModel([
            [{"name": "cek_status", "arguments": {"login_id": "abc"}}],
            [{"name": "selesai", "arguments": {"outcome": "reply", "reply": "Akun terdaftar.",
                                                "catatan_agen": "", "service_state": "resolved"}}],
        ])
        worker, customer, chat_id = await self.worker_chat("Cek akun saya abc")
        await worker.poll_once()
        self.assertIn("Akun terdaftar.", await self.public_messages(customer, chat_id))
        self.assertEqual(self.panel_requests[-1].url.path, "/api/members/abc")
        self.assertIn("cek_status", self.model.prompts[0][2])
        disabled = await self.owner.post(endpoint + "/enabled", headers=self.headers,
                                         json={"enabled": False, **snapshot})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertTrue(all(not item["enabled"] for item in (await self.view())["tools"]))

    async def test_admin_test_runs_read_tool_only(self):
        connection = await self.connection()
        read = await self.tool(connection, enable=False)
        result = await self.admin.post(f"/api/admin/harness/tools/{read}/test", headers=self.headers,
                                       json={"arguments": {"login_id": "abc 1"}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["ok"])
        request = self.panel_requests[-1]
        self.assertEqual(str(request.url), "https://panel.example.com/api/members/abc%201")
        self.assertEqual(request.headers["authorization"], "Bearer " + SECRET)
        write = await self.tool(connection, access="write", enable=False)
        denied = await self.admin.post(f"/api/admin/harness/tools/{write}/test", headers=self.headers,
                                       json={"arguments": {"login_id": "abc"}})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(len(self.panel_requests), 1)
        bad = await self.admin.post(f"/api/admin/harness/tools/{read}/test", headers=self.headers,
                                    json={"arguments": {"login_id": 5}})
        self.assertEqual(bad.status_code, 422)
        self.panel_reply = {"status": 200, "json": {"echo": SECRET}}
        leaked = await self.admin.post(f"/api/admin/harness/tools/{read}/test", headers=self.headers,
                                       json={"arguments": {"login_id": "x"}})
        self.assertNotIn(SECRET, leaked.text)

    # ---------- worker round trip ----------
    async def worker_chat(self, text):
        grant = self.store.issue_machine_token(
            "AI Owner A", groups=["group-a"], label="worker", ttl_hours=1,
            scopes=["chats:read", "messages:send", "chats:handoff", "presence:write", "employee:run"])
        machine = ai_worker.MachineClient(self.client(), grant["token"], str(uuid.uuid4()))
        worker = ai_worker.Worker(machine, lambda slots: self.model)
        await worker.heartbeat()
        customer = self.client()
        created = await customer.post("/api/customer/chats", headers=self.headers, json={
            "brand": "group-a", "name": "Pelanggan Sintetis", "login_id": "abc",
            "category": "Pertanyaan umum"})
        self.assertEqual(created.status_code, 200, created.text)
        identity = created.json()
        customer.headers.update({"Authorization": "Bearer " + identity["token"], **self.headers})
        await self.say(customer, identity["chat_id"], text)
        with self.store.connect() as db:
            db.execute("INSERT INTO employee_ai_settings VALUES (1,1,?)", (self.app_config_ciphertext(),))
        return worker, customer, identity["chat_id"]

    def app_config_ciphertext(self):
        import ai_settings
        return ai_settings.AISettings(b"k" * 32)._seal(
            "workspace_a", "active:1", [{"provider": "openai", "model": "fixture", "key": "fixture-key"}])

    async def say(self, customer, chat_id, text):
        result = await customer.post(f"/api/customer/chats/{chat_id}/messages",
                                     headers={"Idempotency-Key": str(uuid.uuid4())}, json={"text": text})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["event_id"]

    async def public_messages(self, customer, chat_id):
        chat = (await customer.get(f"/api/customer/chats/{chat_id}")).json()
        return [item["content"] for item in chat["events"] if item["kind"] == "message"]

    async def test_worker_reads_panel_and_replies_with_result(self):
        connection = await self.connection()
        await self.tool(connection)
        self.model = FakeModel([
            [{"name": "cek_akun", "arguments": {"login_id": "abc"}}],
            lambda prompt: [{"name": "selesai", "arguments": {
                "outcome": "reply", "reply": "Akun abc terdaftar, saldo Rp15.000." if "15000" in prompt else "?",
                "catatan_agen": "", "service_state": "resolved"}}],
        ])
        worker, customer, chat_id = await self.worker_chat("Cek akun saya abc")
        await worker.poll_once()
        self.assertIn("Akun abc terdaftar, saldo Rp15.000.", await self.public_messages(customer, chat_id))
        request = self.panel_requests[-1]
        self.assertEqual(request.headers["x-lcid-chat-id"], chat_id)
        self.assertEqual(request.headers["authorization"], "Bearer " + SECRET)
        self.assertNotIn(SECRET, json.dumps(self.model.prompts))
        self.assertIn("cek_akun", self.model.prompts[0][2])
        runs = (await self.view())["runs"]
        self.assertEqual((runs[0]["tool_name"], runs[0]["status"]), ("cek_akun", "ok"))

    async def test_write_tool_waits_for_customer_consent_then_runs_once(self):
        connection = await self.connection()
        await self.tool(connection, access="write")
        unlock = [{"name": "buka_akun", "arguments": {"login_id": "abc"}}]
        self.model = FakeModel([
            unlock,
            [{"name": "nilai_persetujuan", "arguments": {"authorized": False, "customer_event_id": "",
                                                         "question_event_id": "", "alasan": "belum jelas"}}],
            lambda prompt: [{"name": "selesai", "arguments": {
                "outcome": "reply", "reply": "Mau saya buka akun abc sekarang?" if "perlu_persetujuan" in prompt else "?",
                "catatan_agen": "", "service_state": "waiting_customer"}}],
        ])
        worker, customer, chat_id = await self.worker_chat("Akun saya abc terkunci")
        await worker.poll_once()
        self.assertEqual(self.panel_requests, [])
        self.assertIn("Mau saya buka akun abc sekarang?", await self.public_messages(customer, chat_id))

        yes = await self.say(customer, chat_id, "Ya, tolong buka akun abc")
        snapshot = (await worker.machine.get(f"/api/machine/chats/{chat_id}"))["thread"]["events"]
        question = next(item["id"] for item in snapshot if item.get("machine_authored"))
        self.model.script = [
            unlock,
            [{"name": "nilai_persetujuan", "arguments": {"authorized": True, "customer_event_id": yes,
                                                         "question_event_id": question, "alasan": "setuju"}}],
            [{"name": "selesai", "arguments": {"outcome": "reply", "reply": "Akun abc sudah dibuka.",
                                               "catatan_agen": "", "service_state": "resolved"}}],
        ]
        await worker.poll_once()
        self.assertEqual(len(self.panel_requests), 1)
        self.assertEqual(json.loads(self.panel_requests[0].content), {})
        self.assertEqual(self.panel_requests[0].url.path, "/api/members/abc/unlock")
        self.assertIn("Akun abc sudah dibuka.", await self.public_messages(customer, chat_id))

        # Same consent cannot authorize a second, different write; same request replays without calling the panel.
        chat = await worker.machine.get(f"/api/machine/chats/{chat_id}")
        thread = chat["thread"]["id"]
        consent = {"customer_event_id": yes, "question_event_id": question}
        reused = await worker.machine.post("/api/machine/harness/buka_akun", {
            "chat_id": chat_id, "arguments": {"login_id": "lain"}, "consent": consent}, thread=thread)
        self.assertEqual(reused["http_status"], 403)
        replay_key = str(uuid.uuid5(ai_worker.NAMESPACE, json.dumps(
            [chat_id, thread, "buka_akun", {"login_id": "abc"}, consent], sort_keys=True)))
        replay = await worker.machine.post("/api/machine/harness/buka_akun", {
            "chat_id": chat_id, "arguments": {"login_id": "abc"}, "consent": consent}, key=replay_key, thread=thread)
        self.assertTrue(replay["ok"])
        self.assertEqual(len(self.panel_requests), 1)

    async def test_server_rejects_write_without_valid_customer_consent(self):
        connection = await self.connection()
        await self.tool(connection, access="write")
        self.model = FakeModel([])
        worker, customer, chat_id = await self.worker_chat("Halo")
        await worker.heartbeat()
        chat = await worker.machine.get(f"/api/machine/chats/{chat_id}")
        thread = chat["thread"]["id"]
        form = next(item["id"] for item in chat["thread"]["events"] if item["type"] == "filled_form")
        for consent in (None, {"customer_event_id": "tidak-ada"}, {"customer_event_id": form}):
            with self.subTest(consent=consent):
                result = await worker.machine.post("/api/machine/harness/buka_akun", {
                    "chat_id": chat_id, "arguments": {"login_id": "abc"}, "consent": consent}, thread=thread)
                self.assertEqual(result["http_status"], 403)
        missing = await worker.machine.post("/api/machine/harness/tidak_ada", {
            "chat_id": chat_id, "arguments": {}}, thread=thread)
        self.assertEqual(missing["http_status"], 404)
        self.assertEqual(self.panel_requests, [])

    async def test_disabled_tools_are_hidden_from_worker(self):
        connection = await self.connection()
        await self.tool(connection, enable=False)
        self.model = FakeModel([])
        worker, _, _ = await self.worker_chat("Halo")
        context = await worker.refresh(force=True)
        self.assertEqual(context.tools, [])
        self.assertEqual(context.slots[0]["provider"], "openai")


if __name__ == "__main__":
    unittest.main()
