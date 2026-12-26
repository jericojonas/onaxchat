import asyncio
from datetime import datetime, timezone
import base64
from contextlib import closing
import json
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

import ai_agent_settings
import ai_settings
from app import assign, available_agent, create_app, event, online
from backfill_ai_tags import backfill_batch
from storage import digest
from control_storage import (
    bootstrap_status, finish_bootstrap, initialize_new_worker, persist_credential, prepare_new_identity, set_enabled,
)
from worker_state import WORKER_STATE_NAMES


class MachineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "chat.sqlite3"
        self.app = create_app(self.database)
        self.store = self.app.state.store
        self.store.create_agent("Bot Uji", "password-mesin-ujian", role="bot",
                                groups=["group-a", "group-b"])
        self.store.create_agent("CS Uji", "password-manusia-ujian", groups=["group-a"])
        self.customer = self.client()
        self.human = self.client()
        self.headers = {"X-Requested-With": "chat-platform"}
        response = await self.human.post("/api/agent/login", headers=self.headers,
            json={"name": "CS Uji", "password": "password-manusia-ujian"})
        self.assertEqual(response.status_code, 200)
        self.chat = await self.new_chat()

    def client(self, token=None, app=None):
        client = httpx.AsyncClient(
            base_url="http://127.0.0.1:8890",
            transport=httpx.ASGITransport(app=app or self.app, client=("127.0.0.1", 1234)),
            headers={"Authorization": "Bearer " + token} if token else {},
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def new_chat(self, brand="group-a"):
        response = await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "brand": brand, "name": "Pelanggan Sintetis", "login_id": "demo-machine", "category": "Pertanyaan umum"})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def issue(self, **options):
        return self.store.issue_machine_token(
            "Bot Uji", groups=options.pop("groups", ["group-a"]), label="Observasi uji", **options)

    def state(self):
        with self.store.connect() as db:
            return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("agents", "sessions", "login_attempts", "chats", "threads", "events", "files",
                                  "requests", "handoff_waits")}

    async def test_three_machine_agents_balance_active_chats_and_skip_expired_lease(self):
        scopes = ["chats:read", "presence:write", "employee:run"]
        grants = [self.issue(scopes=scopes)]
        for name in ("AI Uji 2", "AI Uji 3"):
            self.store.create_agent(name, "password-mesin-ujian", role="bot", groups=["group-a"])
            grants.append(self.store.issue_machine_token(
                name, groups=["group-a"], label="Uji", scopes=scopes))
        workers = []
        for grant in grants:
            worker_id = str(uuid4())
            client = self.client(grant["token"])
            client.headers["X-Worker-ID"] = worker_id
            workers.append(client)
            response = await client.post(
                "/api/machine/presence", headers=self.headers,
                json={"worker_id": worker_id, "accepting": True})
            self.assertEqual(response.status_code, 200, response.text)
        chats = [self.chat] + [await self.new_chat() for _ in range(5)]
        assigned = [(await self.human.get("/api/agent/chats/" + chat["chat_id"])).json()["agent_id"]
                    for chat in chats]
        self.assertEqual({grant["agent_id"]: assigned.count(grant["agent_id"]) for grant in grants},
                         {grant["agent_id"]: 2 for grant in grants})
        for chat in chats:
            response = await self.customer.post(
                "/api/customer/chats/" + chat["chat_id"] + "/messages",
                headers={**self.headers, "Idempotency-Key": str(uuid4()),
                         "Authorization": "Bearer " + chat["token"]},
                json={"text": "Pesan sintetis untuk worker."})
            self.assertEqual(response.status_code, 200, response.text)
        pages = await asyncio.gather(*(client.get("/api/machine/chats") for client in workers))
        for grant, page in zip(grants, pages):
            self.assertEqual(page.status_code, 200, page.text)
            expected = {chat["chat_id"] for chat, agent_id in zip(chats, assigned)
                        if agent_id == grant["agent_id"]}
            self.assertEqual({item["id"] for item in page.json()["items"]}, expected)
        with self.store.connect() as db:
            db.execute("UPDATE machine_presence SET last_seen=0 WHERE agent_id=?", (grants[0]["agent_id"],))
        following = await self.new_chat()
        owner = (await self.human.get("/api/agent/chats/" + following["chat_id"])).json()["agent_id"]
        self.assertIn(owner, {grants[1]["agent_id"], grants[2]["agent_id"]})

    async def test_two_workers_recover_independently_after_lease_takeover(self):
        scopes = ["chats:read", "presence:write", "messages:send", "chats:handoff", "employee:run"]
        self.store.create_agent("AI Uji 2", "password-mesin-ujian", role="bot", groups=["group-a"])
        grants = [self.issue(scopes=scopes), self.store.issue_machine_token(
            "AI Uji 2", groups=["group-a"], label="Uji", scopes=scopes)]
        names = ["Bot Uji", "AI Uji 2"]
        with self.store.connect() as db:
            db.begin_write()
            for name, grant in zip(names, grants):
                persist_credential(db, name, grant, enabled=True)
            db.execute("UPDATE machine_control_policy SET enabled=1")
            db.execute("UPDATE machine_lease_policy SET seconds=30")
        old_clients, successors, new_ids = [], [], []
        for grant in grants:
            old, new = self.client(grant["token"]), self.client(grant["token"])
            old_id, new_id = uuid4(), uuid4()
            old.headers["X-Worker-ID"] = str(old_id)
            new.headers["X-Worker-ID"] = str(new_id)
            old_clients.append(old)
            successors.append(new)
            new_ids.append(new_id)
            self.assertEqual((await self.presence(old, old_id, accepting=True)).status_code, 200)
            conflict = await self.presence(new, new_id, accepting=True)
            self.assertEqual((conflict.status_code, conflict.headers.get("X-Machine-Conflict")),
                             (409, "worker_lease"))

        chats = [self.chat, await self.new_chat()]
        owned = {}
        for chat in chats:
            response = await self.customer.post(
                "/api/customer/chats/" + chat["chat_id"] + "/messages",
                headers={**self.headers, "Idempotency-Key": str(uuid4()),
                         "Authorization": "Bearer " + chat["token"]},
                json={"text": "Pesan takeover sintetis"})
            self.assertEqual(response.status_code, 200, response.text)
            agent = (await self.human.get("/api/agent/chats/" + chat["chat_id"])).json()["agent_id"]
            owned[agent] = chat
        self.assertEqual(set(owned), {grant["agent_id"] for grant in grants})

        pending = []
        for index, (grant, client) in enumerate(zip(grants, old_clients)):
            chat = owned[grant["agent_id"]]
            snapshot = (await client.get("/api/machine/chats/" + chat["chat_id"])).json()
            state_path = "/api/machine/worker-state/daily_budget.json"
            payload = json.dumps({"2026-01-01": index + 1})
            saved = await client.post(state_path, headers=self.headers, json={"revision": 0, "payload": payload})
            self.assertEqual(saved.status_code, 200, saved.text)
            body = {"origin": str(client.base_url), "actor_id": grant["agent_id"], "group_id": "group-a",
                    "chat_id": chat["chat_id"], "thread_id": snapshot["current_thread_id"],
                    "request_id": str(uuid4()), "action": "reply", "revision": snapshot["revision"],
                    "text": f"Jawaban takeover {index}", "note": "", "service_state": None}
            entry = {"kind": "primary", "action": body}
            saved = await client.post("/api/machine/worker-journal", headers=self.headers, json=entry)
            self.assertEqual(saved.status_code, 200, saved.text)
            pending.append((entry, saved.json()["key"], payload))

        async def send(client, entry):
            body = entry["action"]
            return await client.post("/api/machine/chats/" + body["chat_id"] + "/actions",
                headers={**self.headers, "Idempotency-Key": body["request_id"],
                         "X-Chat-Thread": body["thread_id"]},
                json={"action": "reply", "revision": body["revision"], "text": body["text"]})

        self.assertEqual((await send(old_clients[0], pending[0][0])).status_code, 200)
        for index, (grant, old, new) in enumerate(zip(grants, old_clients, successors)):
            with self.store.connect() as db:
                db.execute("UPDATE machine_presence SET last_seen=? WHERE agent_id=?",
                           (time.time() - 31, grant["agent_id"]))
            self.assertEqual((await self.presence(new, new_ids[index], accepting=True)).status_code, 200)
            stale = await old.get("/api/machine/worker-state/daily_budget.json")
            self.assertEqual((stale.status_code, stale.headers.get("X-Machine-Conflict")),
                             (409, "worker_lease"))
            stale_action = await send(old, pending[index][0])
            self.assertEqual((stale_action.status_code, stale_action.headers.get("X-Machine-Conflict")),
                             (409, "worker_lease"))
            stale_finish = await old.post("/api/machine/worker-journal/" + pending[index][1] + "/finish",
                                          headers=self.headers, json={"status": "done"})
            self.assertEqual((stale_finish.status_code, stale_finish.headers.get("X-Machine-Conflict")),
                             (409, "worker_lease"))
            state = await new.get("/api/machine/worker-state/daily_budget.json")
            self.assertEqual(state.json(), {"revision": 1, "payload": pending[index][2]})
            journal = await new.get("/api/machine/worker-journal/pending")
            self.assertEqual(journal.json(), {"entries": [pending[index][0]]})
            delivered = await send(new, pending[index][0])
            self.assertEqual(delivered.status_code, 200, delivered.text)
            finished = await new.post("/api/machine/worker-journal/" + pending[index][1] + "/finish",
                                      headers=self.headers, json={"status": "done"})
            self.assertEqual(finished.status_code, 200, finished.text)
            self.assertEqual((await new.get("/api/machine/worker-journal/pending")).json(), {"entries": []})
            if index == 0:
                self.assertEqual((await old_clients[1].get("/api/machine/worker-state/daily_budget.json")).json(),
                                 {"revision": 1, "payload": pending[1][2]})
        with self.store.connect() as db:
            for entry, _, _ in pending:
                body = entry["action"]
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE chat_id=? AND content=?",
                                            (body["chat_id"], body["text"])).fetchone()[0], 1)
            self.assertEqual([db.execute("SELECT desired_enabled FROM machine_runtime_control WHERE agent_id=?",
                                         (grant["agent_id"],)).fetchone()[0] for grant in grants], [1, 1])
            db.execute("UPDATE chats SET status='closed' WHERE agent_id=?", (grants[0]["agent_id"],))
            set_enabled(db, names[0], False)
        stopped = await self.presence(successors[0], new_ids[0], accepting=True)
        self.assertEqual((stopped.status_code, stopped.headers.get("X-Machine-Conflict")), (409, "worker_off"))
        self.assertEqual((await self.presence(successors[1], new_ids[1], accepting=True)).status_code, 200)

    async def test_machine_reads_only_granted_group_without_private_data_or_presence(self):
        path = "/api/agent/chats/" + self.chat["chat_id"]
        self.assertEqual((await self.human.post(path + "/claim", headers=self.headers)).status_code, 200)
        response = await self.human.post(path + "/messages?private=true",
            headers={**self.headers, "Idempotency-Key": str(uuid4())},
            json={"text": "Catatan internal yang tidak boleh dibaca token."})
        self.assertEqual(response.status_code, 200, response.text)
        image = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/files",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]}, content=image)
        self.assertEqual(response.status_code, 200, response.text)
        other = await self.new_chat("group-b")
        grant = self.issue()
        client = self.client(grant["token"])
        before = self.state()
        identity = (await client.get("/api/machine/me")).json()
        self.assertEqual(identity["groups"], ["group-a"])
        self.assertEqual(identity["scopes"], ["chats:read"])
        self.assertEqual(identity["auth_type"], "machine")
        response = await client.get("/api/machine/chats/" + self.chat["chat_id"])
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("Catatan internal", response.text)
        for field in ("visitor", "conversations", "continuation", "owner_online"):
            self.assertNotIn(field, payload)
        self.assertTrue(all(event["visibility"] == "all" for event in payload["thread"]["events"]))
        files = [event for event in payload["thread"]["events"] if event["type"] == "file"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["content_type"], "image/png")
        self.assertNotIn("download_path", files[0])
        self.assertTrue(all("last_visit" not in user for user in payload["users"]))
        self.assertEqual((await client.get("/api/machine/chats/" + other["chat_id"])).status_code, 404)
        self.assertEqual(self.state(), before)
        statuses = (await self.human.get("/api/agent/agents")).json()
        self.assertFalse(next(agent["online"] for agent in statuses if agent["id"] == grant["agent_id"]))

    async def test_invalid_expired_and_revoked_token_never_falls_back_to_cookie(self):
        grant = self.issue()
        client = self.client(grant["token"])
        with patch("storage.time.time", return_value=grant["expires_at"] - 0.001):
            self.assertEqual((await client.get("/api/machine/me")).status_code, 200)
        with patch("storage.time.time", return_value=grant["expires_at"]):
            self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        invalid = self.client("bcm_invalid")
        invalid.cookies.update(self.human.cookies)
        self.assertEqual((await invalid.get("/api/machine/me")).status_code, 401)
        self.assertEqual((await self.human.get("/api/machine/me")).status_code, 401)
        self.store.revoke_machine_token(grant["id"])
        self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        self.assertEqual((await self.human.get("/api/agent/me")).status_code, 200)
        with self.assertRaises(ValueError):
            self.store.revoke_machine_token(grant["id"])

    async def test_machine_cannot_write_or_borrow_a_dashboard_session(self):
        grant = self.issue()
        client = self.client(grant["token"])
        client.cookies.update(self.human.cookies)
        before = self.state()
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            response = await client.request(method, "/api/machine/me", headers=self.headers, json={})
            self.assertEqual(response.status_code, 403)
        for path in ("/api/agent/routing", "/api/agent/chats/" + self.chat["chat_id"] + "/claim",
                     "/api/customer/chats", "/api/agent/logout"):
            self.assertEqual((await client.post(path, headers=self.headers, json={})).status_code, 403)
        self.assertEqual((await client.get("/api/agent/me")).status_code, 403)
        self.assertEqual(self.state(), before)
        forged_cookie = self.client()
        forged_cookie.cookies.set("agent_session", grant["token"])
        self.assertEqual((await forged_cookie.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await self.human.get("/api/agent/me")).status_code, 200)

    async def test_policy_change_revokes_grants_and_cannot_reactivate_old_token(self):
        grant = self.issue()
        client = self.client(grant["token"])
        with self.store.connect() as db:
            db.execute("DELETE FROM agent_groups WHERE agent_id=? AND brand='group-a'", (grant["agent_id"],))
        self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        self.store.configure_agent("Bot Uji", role="bot", groups=["group-a"], chat_limit=2)
        self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        replacement = self.issue()
        replacement_client = self.client(replacement["token"])
        self.assertEqual((await replacement_client.get("/api/machine/me")).status_code, 200)
        self.store.configure_agent("Bot Uji", role="agent", groups=["group-a"], chat_limit=2)
        self.assertEqual((await replacement_client.get("/api/machine/me")).status_code, 401)

    async def test_removing_unused_group_from_ai_keeps_worker_grant_and_acc(self):
        grant = self.issue()
        client = self.client(grant["token"])
        with self.store.connect() as db:
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (grant["agent_id"],))
        self.store.configure_agent("Bot Uji", role=None, groups=["group-a"], chat_limit=3)
        self.assertEqual((await client.get("/api/machine/me")).status_code, 200)
        with self.store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT accepting,chat_limit FROM agents WHERE id=?",
                                              (grant["agent_id"],)).fetchone()), (1, 3))
        self.store.configure_agent("Bot Uji", role=None, groups=["group-a", "group-b"], chat_limit=3)
        self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        replacement = self.issue()
        with self.store.connect() as db:
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (grant["agent_id"],))
        self.store.configure_agent("Bot Uji", role=None, groups=["group-b"], chat_limit=3)
        with self.store.connect() as db:
            revoked, accepting = db.execute(
                "SELECT t.revoked_at,a.accepting FROM machine_tokens t JOIN agents a ON a.id=t.agent_id "
                "WHERE t.id=?", (replacement["id"],)).fetchone()
        self.assertIsNotNone(revoked)
        self.assertEqual(accepting, 0)

    async def test_token_hash_persists_on_restart_but_credentials_are_excluded_from_backup(self):
        grant = self.issue()
        with self.store.connect() as db:
            db.execute("DROP TABLE machine_token_scopes")
        self.store = create_app(self.database).state.store
        self.assertEqual(self.store.machine(grant["token"])["scopes"], ["chats:read"])
        self.issue(scopes=["chats:read", "messages:send"])
        with self.store.connect() as db:
            row = db.execute("SELECT token_hash FROM machine_tokens WHERE id=?", (grant["id"],)).fetchone()
            self.assertEqual(row["token_hash"], digest(grant["token"]))
        self.assertNotIn(grant["token"].encode(), self.database.read_bytes())
        restarted = self.client(grant["token"], create_app(self.database))
        self.assertEqual((await restarted.get("/api/machine/me")).status_code, 200)
        backup = Path(self.directory.name) / "backup.sqlite3"
        self.store.backup(backup)
        restored_app = create_app(backup)
        restored = self.client(grant["token"], restored_app)
        self.assertEqual((await restored.get("/api/machine/me")).status_code, 401)
        with restored_app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_tokens").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_token_groups").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_token_scopes").fetchone()[0], 0)
        self.assertEqual((await restarted.get("/api/machine/me")).status_code, 200)

    async def test_ai_identity_lets_a_non_bot_account_issue_tokens_and_appear_online(self):
        self.store.create_agent("Admin Uji AI", "password-admin-ujian", role="admin", groups=["group-a"])
        with self.assertRaises(ValueError):
            self.store.issue_machine_token("Admin Uji AI", groups=["group-a"], label="Belum diizinkan")
        self.store.set_ai_identity("Admin Uji AI", True)
        grant = self.store.issue_machine_token("Admin Uji AI", groups=["group-a"], label="AI admin uji",
                                               scopes=["chats:read", "presence:write"])
        client = self.client(grant["token"])
        self.assertEqual((await client.get("/api/machine/me")).status_code, 200)
        worker = uuid4()
        self.assertEqual((await client.post("/api/machine/presence", headers=self.headers,
            json={"worker_id": str(worker), "accepting": True})).status_code, 200)
        with self.store.connect() as db:
            self.assertTrue(online(db, grant["agent_id"], "group-a"))
        statuses = (await self.human.get("/api/agent/agents")).json()
        self.assertTrue(next(agent["online"] for agent in statuses if agent["id"] == grant["agent_id"]))
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            self.assertEqual((await client.request(method, "/api/agent/me", headers=self.headers)).status_code, 403)

    async def test_disabling_ai_identity_revokes_token_and_presence_without_touching_role(self):
        self.store.create_agent("Admin Uji AI 2", "password-admin-ujian", role="admin", groups=["group-a"])
        self.store.set_ai_identity("Admin Uji AI 2", True)
        grant = self.store.issue_machine_token("Admin Uji AI 2", groups=["group-a"], label="AI admin uji",
                                               scopes=["chats:read", "presence:write"])
        client = self.client(grant["token"])
        worker = uuid4()
        self.assertEqual((await client.post("/api/machine/presence", headers=self.headers,
            json={"worker_id": str(worker), "accepting": True})).status_code, 200)
        self.store.set_ai_identity("Admin Uji AI 2", False)
        self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT role FROM agents WHERE name=?",
                                        ("Admin Uji AI 2",)).fetchone()["role"], "admin")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_presence").fetchone()[0], 0)
        with self.assertRaises(LookupError):
            self.store.set_ai_identity("Akun Tidak Ada", True)

    async def test_ai_admin_has_priority_over_available_humans_across_workspace_a_groups(self):
        groups = ["group-a", "group-b", "group-c"]
        self.store.create_agent("Admin AI Routing", "password-admin-ujian", role="admin", groups=groups)
        self.store.set_ai_identity("Admin AI Routing", True)
        grant = self.store.issue_machine_token(
            "Admin AI Routing", groups=groups, label="Routing seluruh grup",
            scopes=["chats:read", "presence:write"])
        client = self.client(grant["token"])
        self.assertEqual((await self.presence(client, uuid4(), accepting=True)).status_code, 200)
        self.assertEqual((await self.human.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        for group in groups:
            with self.subTest(group=group):
                chat = await self.new_chat(group)
                with self.store.connect() as db:
                    self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?",
                        (chat["chat_id"],)).fetchone()[0], grant["agent_id"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT role FROM agents WHERE id=?",
                                        (grant["agent_id"],)).fetchone()[0], "admin")

    async def test_ai_admin_handoff_waits_for_a_human_instead_of_selecting_itself(self):
        self.store.create_agent("Admin AI Handoff", "password-admin-ujian", role="admin", groups=["group-a"])
        self.store.set_ai_identity("Admin AI Handoff", True)
        grant = self.store.issue_machine_token(
            "Admin AI Handoff", groups=["group-a"], label="Handoff admin AI",
            scopes=["chats:read", "presence:write", "messages:send", "chats:handoff"])
        client, worker = self.client(grant["token"]), uuid4()
        client.headers["X-Worker-ID"] = str(worker)
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]},
            json={"text": "Saya perlu dibantu CS manusia."})
        self.assertEqual(response.status_code, 200, response.text)
        snapshot = (await client.get("/api/machine/chats/" + self.chat["chat_id"])).json()
        response = await self.action(client, snapshot, action="handoff", text="")
        self.assertEqual(response.status_code, 200, response.text)
        pending = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()
        self.assertTrue(pending["handoff_pending"])
        self.assertEqual(pending["agent_id"], grant["agent_id"])
        self.assertEqual((await self.human.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        human_id = (await self.human.get("/api/agent/me")).json()["id"]
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?",
                                        (self.chat["chat_id"],)).fetchone()[0], human_id)

    async def test_restart_upgrades_a_stale_grants_view_definition_from_before_ai_identity(self):
        self.store.create_agent("Admin Uji AI 3", "password-admin-ujian", role="admin", groups=["group-a"])
        self.store.set_ai_identity("Admin Uji AI 3", True)
        grant = self.store.issue_machine_token("Admin Uji AI 3", groups=["group-a"], label="AI admin uji",
                                               scopes=["chats:read", "presence:write"])
        with self.store.connect() as db:
            db.execute("DROP VIEW machine_presence_grants")
            db.execute(
                "CREATE VIEW machine_presence_grants AS "
                "SELECT p.*,t.expires_at,g.group_id FROM machine_presence p "
                "JOIN machine_tokens t ON t.id=p.token_id AND t.agent_id=p.agent_id "
                "JOIN agents a ON a.id=p.agent_id JOIN machine_token_groups g ON g.token_id=t.id "
                "WHERE t.revoked_at IS NULL AND a.role='bot' "
                "AND EXISTS (SELECT 1 FROM machine_token_scopes s WHERE s.token_id=t.id AND s.scope='presence:write') "
                "AND NOT EXISTS (SELECT 1 FROM machine_token_groups x WHERE x.token_id=t.id "
                "AND NOT EXISTS (SELECT 1 FROM agent_groups ag WHERE ag.agent_id=a.id AND ag.brand=x.group_id))")
        restarted = create_app(self.database)
        client = self.client(grant["token"], restarted)
        worker = uuid4()
        self.assertEqual((await client.post("/api/machine/presence", headers=self.headers,
            json={"worker_id": str(worker), "accepting": True})).status_code, 200)
        with restarted.state.store.connect() as db:
            self.assertTrue(online(db, grant["agent_id"], "group-a"))

    async def test_grants_require_bot_explicit_subset_and_bounded_expiry(self):
        for options in ({"groups": []}, {"groups": ["group-c"]}, {"ttl_hours": 0}, {"ttl_hours": 25},
                        {"scopes": []}, {"scopes": ["messages:send"]}, {"scopes": ["chats:read", "chats:close"]}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.issue(**options)
        with self.assertRaises(ValueError):
            self.store.issue_machine_token("CS Uji", groups=["group-a"], label="Tidak boleh")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_tokens").fetchone()[0], 0)

    async def test_cli_writes_private_secret_without_printing_and_revokes_without_touching_sessions(self):
        output = Path(self.directory.name) / "machine.json"
        command = [sys.executable, str(Path(__file__).parents[1] / "manage.py"),
                   "issue-machine-token", "--database", str(self.database), "--name", "Bot Uji",
                   "--group", "group-a", "--label", "Uji CLI", "--output", str(output)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        grant = json.loads(output.read_text())
        self.assertNotIn(grant["token"], result.stdout + result.stderr)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        duplicate = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual(json.loads(output.read_text()), grant)
        client = self.client(grant["token"])
        self.assertEqual((await client.get("/api/machine/me")).status_code, 200)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_tokens WHERE revoked_at IS NULL").fetchone()[0], 1)
        elevated_path = Path(self.directory.name) / "write-token.json"
        result = subprocess.run(
            [*command[:-1], str(elevated_path), "--scope", "messages:send", "--scope", "chats:handoff"],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        elevated = json.loads(elevated_path.read_text())
        self.assertEqual(set(elevated["scopes"]), {"chats:read", "messages:send", "chats:handoff"})
        self.assertNotIn(elevated["token"], result.stdout + result.stderr)
        self.assertEqual(self.store.machine(grant["token"])["scopes"], ["chats:read"])
        result = subprocess.run(
            [sys.executable, str(Path(__file__).parents[1] / "manage.py"), "revoke-machine-token",
             "--database", str(self.database), "--token-id", grant["id"]],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
        self.assertEqual((await self.human.get("/api/agent/me")).status_code, 200)

    async def owned_machine_chat(self, scopes=None):
        grant = self.issue(scopes=scopes or ["chats:read", "messages:send", "chats:handoff"])
        with self.store.connect() as db:
            db.execute("UPDATE chats SET last_message_at=? WHERE id=?", (time.time(), self.chat["chat_id"]))
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
            assign(db, chat, {"id": grant["agent_id"], "name": "Bot Uji"}, time.time(), "Penugasan sintetis.")
        response = await self.customer.post(
            "/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]},
            json={"text": "Apa informasi umum layanan ini?"})
        self.assertEqual(response.status_code, 200, response.text)
        client = self.client(grant["token"])
        snapshot = (await client.get("/api/machine/chats/" + self.chat["chat_id"])).json()
        return grant, client, snapshot

    async def action(self, client, snapshot, *, action="reply", text="Jawaban sintetis.",
                     key=None, thread=None):
        return await client.post("/api/machine/chats/" + self.chat["chat_id"] + "/actions",
            headers={**self.headers, "Idempotency-Key": key or str(uuid4()),
                     "X-Chat-Thread": thread or snapshot["current_thread_id"]},
            json={"action": action, "revision": snapshot["revision"], "text": text})

    async def presence(self, client, worker_id, **values):
        return await client.post("/api/machine/presence", headers=self.headers,
                                 json={"worker_id": str(worker_id), **values})

    async def test_shared_off_survives_app_restart_and_cannot_be_overridden_by_worker(self):
        grant = self.issue(scopes=["chats:read", "presence:write", "employee:run"])
        with self.store.connect() as db:
            persist_credential(db, "Bot Uji", grant, enabled=False)
            db.execute("INSERT INTO machine_worker_state VALUES (?,?,?,?,?)",
                       (grant["agent_id"], "daily_budget.json", json.dumps(grant["groups"]), "{}", 1))
            db.execute("UPDATE machine_control_policy SET enabled=1")
        client = self.client(grant["token"], app=create_app(self.database))
        worker = uuid4()
        client.headers["X-Worker-ID"] = str(worker)
        response = await self.presence(client, worker, accepting=True)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.headers["X-Machine-Conflict"], "worker_off")
        response = await client.get("/api/machine/worker-state/daily_budget.json")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.headers["X-Machine-Conflict"], "worker_off")
        with self.store.connect() as db:
            set_enabled(db, "Bot Uji", True)
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET status='closed'")
            db.execute("UPDATE machine_worker_state SET payload='invalid JSON'")
            set_enabled(db, "Bot Uji", False)
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 409)
        self.assertEqual((await self.presence(client, worker, release=True)).status_code, 200)
        backup = Path(self.directory.name) / "backup.sqlite3"
        self.store.backup(backup)
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_runtime_control").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT enabled FROM machine_control_policy").fetchone()[0], 0)

    async def test_new_worker_control_requires_approval_and_never_resets_existing_state(self):
        app = create_app(self.database, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                         multi_ai_enabled=True)
        store = app.state.store
        store.create_agent("AI Owner A", "password-ujian-aman", role="admin", groups=["group-a"])
        store.configure_knowledge_owner("workspace_a")
        grant = self.issue(scopes=[
            "chats:read", "presence:write", "messages:send", "chats:handoff", "employee:run"])
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE machine_control_policy SET enabled=1")
            owner_id = db.execute("SELECT id FROM agents WHERE name='AI Owner A'").fetchone()[0]

        def initialize(credential=grant):
            with store.connect() as db:
                db.begin_write()
                initialize_new_worker(db, "Bot Uji", credential)

        with self.assertRaisesRegex(RuntimeError, "daftar agen"):
            initialize()
        with store.connect() as db:
            db.begin_write()
            db.execute("INSERT INTO employee_ai_roster VALUES (1,1,?)",
                       (json.dumps([owner_id, grant["agent_id"]]),))
        with self.assertRaisesRegex(RuntimeError, "Konfigurasi AI"):
            initialize()
        cipher = ai_settings.AISettings(b"k" * 32)
        encrypted = cipher._seal("workspace_a", ai_agent_settings._active_identity(grant["agent_id"], 1),
                                 [{"provider": "openai", "model": "fixture", "key": "synthetic"}])
        with store.connect() as db:
            db.begin_write()
            db.execute("INSERT INTO employee_ai_agent_settings VALUES (?,1,?)", (grant["agent_id"], encrypted))
            db.execute("UPDATE chats SET agent_id=?,status='inactive' WHERE id=?",
                       (grant["agent_id"], self.chat["chat_id"]))
        with self.assertRaisesRegex(RuntimeError, "chat"):
            initialize()
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE chats SET status='closed' WHERE id=?", (self.chat["chat_id"],))
            db.execute("INSERT INTO machine_worker_journal VALUES (?,?,?,?,'pending')",
                       (grant["agent_id"], "a" * 64, '["group-a"]', "{}"))
        with self.assertRaisesRegex(RuntimeError, "jurnal"):
            initialize()
        with store.connect() as db:
            db.begin_write()
            db.execute("DELETE FROM machine_worker_journal WHERE agent_id=?", (grant["agent_id"],))
            db.execute("INSERT INTO sessions(token_hash,agent_id,expires,last_seen) VALUES (?,?,?,?)",
                       ("synthetic-session", grant["agent_id"], time.time() + 60, time.time()))
        with self.assertRaisesRegex(RuntimeError, "sesi dashboard"):
            initialize()
        with store.connect() as db:
            db.begin_write()
            db.execute("DELETE FROM sessions WHERE token_hash='synthetic-session'")
        incomplete = self.issue(scopes=["chats:read"])
        with self.assertRaisesRegex(ValueError, "Scope"):
            initialize(incomplete)
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE machine_tokens SET revoked_at=? WHERE id=?", (time.time(), incomplete["id"]))
        other = self.issue(scopes=[
            "chats:read", "presence:write", "messages:send", "chats:handoff", "employee:run"])
        with self.assertRaisesRegex(RuntimeError, "token mesin aktif lain"):
            initialize()
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE machine_tokens SET revoked_at=? WHERE id=?", (time.time(), other["id"]))
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE machine_tokens SET expires_at=? WHERE id=?", (time.time() - 1, grant["id"]))
        with self.assertRaisesRegex(ValueError, "tidak aktif"):
            initialize()
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE machine_tokens SET expires_at=? WHERE id=?", (time.time() + 60, grant["id"]))
        initialize()
        client = self.client(grant["token"], app=app)
        worker_id = uuid4()
        client.headers["X-Worker-ID"] = str(worker_id)
        self.assertEqual((await self.presence(client, worker_id, accepting=False)).status_code, 409)
        with store.connect() as db:
            db.begin_write()
            set_enabled(db, "Bot Uji", True)
        self.assertEqual((await self.presence(client, worker_id, accepting=False)).status_code, 200)
        self.assertEqual((await client.get("/api/machine/worker-state/daily_budget.json")).status_code, 404)
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?",
                                        (grant["agent_id"],)).fetchone()[0], 0)
        with self.assertRaisesRegex(RuntimeError, "Lease bootstrap"):
            with store.connect() as db:
                db.begin_write()
                finish_bootstrap(db, "Bot Uji", knowledge_document=True)
        self.assertEqual((await self.presence(client, worker_id, release=True)).status_code, 200)
        with self.assertRaisesRegex(RuntimeError, "State bootstrap"):
            with store.connect() as db:
                db.begin_write()
                finish_bootstrap(db, "Bot Uji", knowledge_document=True)
        with store.connect() as db:
            db.begin_write()
            for name in WORKER_STATE_NAMES:
                db.execute("INSERT INTO machine_worker_state VALUES (?,?,?,?,1)",
                           (grant["agent_id"], name, '["group-a"]', "{}"))
            finish_bootstrap(db, "Bot Uji", knowledge_document=True)
            self.assertEqual(bootstrap_status(db, "Bot Uji"), {"enabled": True, "complete": True})
            finish_bootstrap(db, "Bot Uji", knowledge_document=True)
        with store.connect() as db:
            before = tuple(db.execute("SELECT desired_enabled,credential_json FROM machine_runtime_control "
                                      "WHERE agent_id=?", (grant["agent_id"],)).fetchone())
        with self.assertRaisesRegex(RuntimeError, "sudah ada"):
            initialize()
        with store.connect() as db:
            row = db.execute("SELECT desired_enabled,credential_json FROM machine_runtime_control "
                             "WHERE agent_id=?", (grant["agent_id"],)).fetchone()
            self.assertEqual(tuple(row), before)
            self.assertEqual(row["desired_enabled"], 1)

    async def test_prepare_identity_requires_approval_and_idle_account(self):
        app = create_app(self.database, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                         multi_ai_enabled=True)
        store = app.state.store
        store.create_agent("AI Owner A", "password-ujian-aman", role="admin", groups=["group-a"])
        store.create_agent("Agen Baru", "password-ujian-aman", role="agent", groups=["group-a"])
        store.configure_knowledge_owner("workspace_a")
        with store.connect() as db:
            db.begin_write()
            db.execute("UPDATE machine_control_policy SET enabled=1")
            owner = db.execute("SELECT id FROM agents WHERE name='AI Owner A'").fetchone()[0]
            agent = db.execute("SELECT id FROM agents WHERE name='Agen Baru'").fetchone()[0]

        def prepare():
            with store.connect() as db:
                db.begin_write()
                prepare_new_identity(db, "Agen Baru")

        with self.assertRaisesRegex(RuntimeError, "daftar agen"):
            prepare()
        with store.connect() as db:
            db.begin_write()
            db.execute("INSERT INTO employee_ai_roster VALUES (1,1,?)", (json.dumps([owner, agent]),))
            db.execute("INSERT INTO employee_ai_agent_settings VALUES (?,1,?)", (agent, "synthetic"))
            db.execute("INSERT INTO sessions(token_hash,agent_id,expires,last_seen) VALUES (?,?,?,?)",
                       ("synthetic-session", agent, time.time() + 60, time.time()))
        with self.assertRaisesRegex(RuntimeError, "sesi dashboard"):
            prepare()
        with store.connect() as db:
            db.begin_write()
            self.assertEqual(db.execute("SELECT ai_identity FROM agents WHERE id=?", (agent,)).fetchone()[0], 0)
            db.execute("DELETE FROM sessions WHERE token_hash='synthetic-session'")
        prepare()
        grant = store.issue_machine_token("Agen Baru", groups=["group-a"], label="synthetic")
        with self.assertRaisesRegex(RuntimeError, "token mesin aktif"):
            prepare()
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT ai_identity FROM agents WHERE id=?", (agent,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT revoked_at FROM machine_tokens WHERE id=?",
                                        (grant["id"],)).fetchone()[0], None)

    async def test_shared_off_refuses_active_chat_without_changing_desired_state_or_presence(self):
        grant = self.issue(scopes=["chats:read", "presence:write", "employee:run"])
        with self.store.connect() as db:
            persist_credential(db, "Bot Uji", grant, enabled=True)
            db.execute("INSERT INTO machine_worker_state VALUES (?,?,?,?,?)",
                       (grant["agent_id"], "daily_budget.json", json.dumps(grant["groups"]), "{}", 1))
            db.execute("UPDATE machine_control_policy SET enabled=1")
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (grant["agent_id"],))
            db.execute("UPDATE chats SET agent_id=?,status='active'", (grant["agent_id"],))
        with self.assertRaisesRegex(RuntimeError, "chat aktif"):
            with self.store.connect() as db:
                set_enabled(db, "Bot Uji", False)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT desired_enabled FROM machine_runtime_control").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?",
                                        (grant["agent_id"],)).fetchone()[0], 1)

    async def employee_chat(self):
        grant = self.issue(scopes=[
            "chats:read", "presence:write", "messages:send", "chats:handoff", "employee:run"])
        client, worker = self.client(grant["token"]), uuid4()
        client.headers["X-Worker-ID"] = str(worker)
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        path = "/api/machine/chats/" + self.chat["chat_id"]
        response = await client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return client, worker, path, response.json()

    async def test_worker_state_survives_takeover_but_rejects_stale_lease_and_group_changes(self):
        client, worker, _, _ = await self.employee_chat()
        path = "/api/machine/worker-state/employee_task_state.json"
        self.assertEqual((await client.get(path)).status_code, 404)
        body = {"revision": 0, "payload": '{"employee_requests":{"thread":{"request_id":"test-id","result":null}}}'}
        response = await client.post(path, headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"revision": 1})
        stale = await client.post(path, headers=self.headers, json=body)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers["X-Machine-Conflict"], "state_revision")
        for payload in ("[]", "not-json"):
            self.assertEqual((await client.post(
                path, headers=self.headers, json={"revision": 1, "payload": payload})).status_code, 422)
        self.assertEqual((await client.get("/api/machine/worker-state/not-allowed.json")).status_code, 404)

        with self.store.connect() as db:
            db.execute("UPDATE machine_presence SET last_seen=0")
        new_worker = uuid4()
        client.headers["X-Worker-ID"] = str(new_worker)
        self.assertEqual((await self.presence(client, new_worker)).status_code, 200)
        recovered = await client.get(path)
        self.assertEqual(recovered.json(), {"revision": 1, "payload": body["payload"]})
        client.headers["X-Worker-ID"] = str(worker)
        response = await client.post(path, headers=self.headers, json={"revision": 1, "payload": "{}"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.headers["X-Machine-Conflict"], "worker_lease")
        client.headers["X-Worker-ID"] = str(new_worker)
        with self.store.connect() as db:
            token = db.execute("SELECT id FROM machine_tokens WHERE agent_id="
                               "(SELECT id FROM agents WHERE name='Bot Uji')").fetchone()[0]
            db.execute("INSERT INTO machine_token_groups VALUES (?,?)", (token, "group-b"))
        response = await client.get(path)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.headers["X-Machine-Conflict"], "state_groups")

    async def test_worker_state_concurrent_creates_have_one_winner_and_require_employee_scope(self):
        client, _, _, _ = await self.employee_chat()
        path = "/api/machine/worker-state/unlock_state.json"
        results = await asyncio.gather(*(
            client.post(path, headers=self.headers, json={"revision": 0, "payload": payload})
            for payload in ('{"value":1}', '{"value":2}')))
        self.assertEqual(sorted(result.status_code for result in results), [200, 409])
        winner = (await client.get(path)).json()
        self.assertEqual(winner["revision"], 1)
        self.assertIn(winner["payload"], ('{"value":1}', '{"value":2}'))
        read_only = self.client(self.issue()["token"])
        self.assertEqual((await read_only.get(path)).status_code, 403)
        self.assertEqual((await read_only.post(path, headers=self.headers,
                                               json={"revision": 0, "payload": "{}"})).status_code, 403)

    async def test_worker_journal_preserves_intent_and_fences_old_worker_after_takeover(self):
        client, worker, _, snapshot = await self.employee_chat()
        identity = (await client.get("/api/machine/me")).json()
        body = {"origin": str(client.base_url), "actor_id": identity["id"], "group_id": "group-a",
                "chat_id": self.chat["chat_id"], "thread_id": snapshot["current_thread_id"],
                "request_id": str(uuid4()), "action": "reply", "revision": snapshot["revision"],
                "text": "Jawaban sintetis.", "note": "", "service_state": None}
        path = "/api/machine/worker-journal"
        entry = {"kind": "primary", "action": body}
        first = await client.post(path, headers=self.headers, json=entry)
        self.assertEqual(first.status_code, 200, first.text)
        key = first.json()["key"]
        self.assertEqual((await client.post(path, headers=self.headers, json=entry)).json(), first.json())
        changed = await client.post(path, headers=self.headers,
                                    json={"kind": "primary", "action": {**body, "request_id": str(uuid4())}})
        self.assertEqual((changed.status_code, changed.headers.get("X-Machine-Conflict")),
                         (409, "journal_changed"))
        for invalid in ({"actor_id": "other"}, {"group_id": "group-b"}, {"origin": "http://example.com/"}):
            self.assertIn((await client.post(path, headers=self.headers,
                          json={"kind": "primary", "action": {**body, **invalid}})).status_code,
                          (403, 422))
        readonly = self.client(self.issue()["token"])
        self.assertEqual((await readonly.get(path + "/pending")).status_code, 403)
        with self.store.connect() as db:
            db.execute("UPDATE machine_presence SET last_seen=0")
        successor = uuid4()
        client.headers["X-Worker-ID"] = str(successor)
        self.assertEqual((await self.presence(client, successor)).status_code, 200)
        self.assertEqual((await client.get(path + "/pending")).json(), {"entries": [entry]})
        client.headers["X-Worker-ID"] = str(worker)
        stale = await client.post(path + f"/{key}/finish", headers=self.headers, json={"status": "done"})
        self.assertEqual((stale.status_code, stale.headers.get("X-Machine-Conflict")), (409, "worker_lease"))
        client.headers["X-Worker-ID"] = str(successor)
        finish = path + f"/{key}/finish"
        self.assertEqual((await client.post(finish, headers=self.headers, json={"status": "done"})).status_code, 200)
        self.assertEqual((await client.post(finish, headers=self.headers, json={"status": "done"})).status_code, 200)
        self.assertEqual((await client.post(finish, headers=self.headers, json={"status": "rejected"})).status_code, 409)
        self.assertEqual((await client.get(path + "/pending")).json(), {"entries": []})
        self.assertEqual((await client.get(path + f"/{key}")).json(), {"status": "done", "entry": entry})

        auxiliary = {"kind": "auxiliary", "action": {**body, "action": "hold", "text": "Mohon tunggu."}}
        created = await client.post(path, headers=self.headers, json=auxiliary)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertNotEqual(created.json()["key"], key)
        self.assertEqual((await client.get(path + "/pending")).json(), {"entries": [auxiliary]})
        forbidden = {"kind": "auxiliary", "action": {**body, "action": "close"}}
        self.assertEqual((await client.post(path, headers=self.headers, json=forbidden)).status_code, 422)

    async def test_employee_context_and_image_access_are_explicit_owned_and_public_ip_only(self):
        client, worker, path, snapshot = await self.employee_chat()
        self.assertIsNone(snapshot["employee_context"]["customer_ip"])
        image = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        uploaded = await self.customer.post(
            "/api/customer/chats/" + self.chat["chat_id"] + "/files",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]}, content=image)
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        with self.store.connect() as db:
            db.execute("UPDATE chat_visits SET ip='8.8.8.8',ip_scope='public' WHERE thread_id=?",
                       (snapshot["current_thread_id"],))
        snapshot = (await client.get(path)).json()
        self.assertEqual(snapshot["employee_context"]["customer_ip"], "8.8.8.8")
        self.assertNotIn("visitor", snapshot)
        attachment = next(row for row in snapshot["thread"]["events"] if row["type"] == "file")
        self.assertEqual((await client.get(attachment["download_path"])).content, image)
        readonly = self.client(self.issue()["token"])
        ordinary = (await readonly.get(path)).json()
        self.assertNotIn("employee_context", ordinary)
        self.assertNotIn("download_path", next(row for row in ordinary["thread"]["events"] if row["type"] == "file"))
        self.assertEqual((await readonly.get(attachment["download_path"])).status_code, 403)
        human = (await self.human.get("/api/agent/me")).json()
        with self.store.connect() as db:
            current = db.execute("SELECT * FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
            assign(db, current, human, time.time(), "Transfer manusia setelah unduhan.")
        self.assertEqual((await client.get(attachment["download_path"])).status_code, 404)

    async def test_ai_tag_is_persisted_only_with_public_machine_response(self):
        grant, client, snapshot = await self.owned_machine_chat()
        path = "/api/agent/chats/" + self.chat["chat_id"]
        self.assertEqual((await self.human.get(path)).json()["tags"], [])
        key = str(uuid4())
        response = await self.action(client, snapshot, key=key)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.action(client, snapshot, key=key)).status_code, 200)
        self.assertEqual((await self.human.get(path)).json()["tags"], ["ai"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM thread_tags WHERE tag='ai'").fetchone()[0], 1)

    async def test_supervisor_takeover_fences_machine_actions_with_old_snapshot(self):
        client, _, path, snapshot = await self.employee_chat()
        takeover = await self.human.post("/api/agent/chats/" + self.chat["chat_id"] + "/supervise-takeover",
            headers={**self.headers, "X-Chat-Thread": snapshot["current_thread_id"]},
            json={"owner_id": snapshot["agent_id"]})
        self.assertEqual(takeover.status_code, 200, takeover.text)
        rejected = await self.action(client, snapshot)
        self.assertEqual(rejected.headers.get("X-Machine-Conflict"), "owner_changed")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM thread_tags").fetchone()[0], 0)

    async def test_human_takes_over_offline_machine_chat_without_old_worker_reply(self):
        client, _, _, snapshot = await self.employee_chat()
        endpoint = "/api/agent/chats/" + self.chat["chat_id"] + "/takeover"
        headers = {**self.headers, "X-Chat-Thread": snapshot["current_thread_id"]}
        self.assertEqual((await self.human.post(endpoint, headers=headers)).status_code, 409)
        with self.store.connect() as db:
            db.execute("UPDATE machine_presence SET last_seen=0 WHERE agent_id=?", (snapshot["agent_id"],))
        response = await self.human.post(endpoint, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        human = (await self.human.get("/api/agent/me")).json()
        chat = (await self.human.get("/api/agent/chats/" + self.chat["chat_id"])).json()
        self.assertEqual(chat["agent_id"], human["id"])
        self.assertNotEqual((await self.action(client, snapshot)).status_code, 200)

    async def test_compatible_recovery_keeps_roster_chat_state_and_pending_journal(self):
        self.store.create_agent("AI Owner A", "password-ujian-aman", role="admin", groups=["group-a"])
        self.store.set_ai_identity("AI Owner A", True)
        enabled = create_app(self.database, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                             multi_ai_enabled=True)
        enabled.state.store.configure_knowledge_owner("workspace_a")
        grant = self.issue(scopes=["chats:read", "presence:write", "messages:send", "employee:run"])
        with self.store.connect() as db:
            db.begin_write()
            owner_id = db.execute("SELECT id FROM agents WHERE name='AI Owner A'").fetchone()[0]
            roster = [owner_id, grant["agent_id"]]
            db.execute("INSERT INTO employee_ai_roster VALUES (1,1,?)", (json.dumps(roster),))
            ciphertext = ai_settings.AISettings(b"k" * 32)._seal(
                "workspace_a", ai_agent_settings._active_identity(grant["agent_id"], 1),
                [{"provider": "openai", "model": "synthetic-model", "key": "synthetic-key"}])
            db.execute("INSERT INTO employee_ai_agent_settings VALUES (?,1,?)", (grant["agent_id"], ciphertext))
            persist_credential(db, "Bot Uji", grant, enabled=True)
            db.execute("UPDATE machine_control_policy SET enabled=1")
        worker = self.client(grant["token"], app=enabled)
        worker_id = str(uuid4())
        worker.headers["X-Worker-ID"] = worker_id
        self.assertEqual((await self.presence(worker, worker_id, accepting=True)).status_code, 200)
        chat_path = "/api/machine/chats/" + self.chat["chat_id"]
        snapshot = (await worker.get(chat_path)).json()
        state = await worker.post("/api/machine/worker-state/daily_budget.json", headers=self.headers,
                                  json={"revision": 0, "payload": '{"2026-01-01":2}'})
        self.assertEqual(state.status_code, 200, state.text)
        entry = {"kind": "primary", "action": {
            "origin": str(worker.base_url), "actor_id": grant["agent_id"], "group_id": "group-a",
            "chat_id": self.chat["chat_id"], "thread_id": snapshot["current_thread_id"],
            "request_id": str(uuid4()), "action": "reply", "revision": snapshot["revision"],
            "text": "Jawaban sintetis belum terkirim", "note": "", "service_state": None}}
        saved = await worker.post("/api/machine/worker-journal", headers=self.headers, json=entry)
        self.assertEqual(saved.status_code, 200, saved.text)
        recovered = create_app(self.database, knowledge_enabled=True, ai_settings_key=b"k" * 32,
                               multi_ai_enabled=True)
        with recovered.state.store.connect() as db:
            self.assertEqual(json.loads(db.execute("SELECT agents_json FROM employee_ai_roster").fetchone()[0]), roster)
            self.assertEqual(db.execute("SELECT ciphertext FROM employee_ai_agent_settings").fetchone()[0], ciphertext)
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()[0],
                             grant["agent_id"])
            self.assertEqual(db.execute("SELECT payload FROM machine_worker_state WHERE agent_id=? AND name=?",
                                        (grant["agent_id"], "daily_budget.json")).fetchone()[0], '{"2026-01-01":2}')
            self.assertEqual(db.execute("SELECT status FROM machine_worker_journal WHERE agent_id=?",
                                        (grant["agent_id"],)).fetchone()[0], "pending")
            db.execute("UPDATE machine_presence SET last_seen=0 WHERE agent_id=?", (grant["agent_id"],))
        human = self.client(app=recovered)
        human.cookies.update(self.human.cookies)
        response = await human.post("/api/agent/chats/" + self.chat["chat_id"] + "/takeover",
                                    headers={**self.headers, "X-Chat-Thread": snapshot["current_thread_id"]})
        self.assertEqual(response.status_code, 200, response.text)
        with recovered.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM machine_worker_journal WHERE agent_id=?",
                                        (grant["agent_id"],)).fetchone()[0], "pending")

    async def test_ai_tag_backfill_is_batched_idempotent_and_requires_public_machine_evidence(self):
        grant, client, snapshot = await self.owned_machine_chat()
        self.assertEqual((await self.action(client, snapshot)).status_code, 200)
        other = await self.new_chat()
        with self.store.connect() as db:
            db.execute("DELETE FROM thread_tags")
            chat = db.execute("SELECT * FROM chats WHERE id=?", (other["chat_id"],)).fetchone()
            assign(db, chat, {"id": grant["agent_id"], "name": "Bot Uji"}, time.time(), "Fixture")
            private_id = event(db, other["chat_id"], "Bot Uji", "message", "Catatan", private=True)
            manual_id = event(db, other["chat_id"], "Bot Uji", "message", "Balasan manual", agent_response=True)
            for identity, principal in ((private_id, "machine:" + grant["agent_id"]),
                                        (manual_id, grant["agent_id"])):
                db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?)",
                           (other["chat_id"], other["thread_id"], principal, str(uuid4()), "fixture", identity))
        for expected in (1, 0):
            cursor, total = ("", "", "", ""), 0
            while True:
                with self.store.connect() as db:
                    cursor, count, added = backfill_batch(db, cursor, 1)
                total += added
                if not count:
                    break
            self.assertEqual(total, expected)
        with self.store.connect() as db:
            tags = db.execute("SELECT thread_id,tag FROM thread_tags").fetchall()
            self.assertEqual([tuple(row) for row in tags], [(snapshot["current_thread_id"], "ai")])

    async def test_employee_silent_ack_is_private_idempotent_and_rechecked_not_replayed(self):
        client, worker, path, snapshot = await self.employee_chat()
        self.assertEqual(len((await client.get("/api/machine/chats")).json()["items"]), 1)
        public_before = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()["thread"]["events"]
        key = str(uuid4())
        response = await self.action(client, snapshot, action="silent", text="", key=key)
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM thread_tags").fetchone()[0], 0)
        self.assertEqual((await self.action(client, snapshot, action="silent", text="", key=key)).json(),
                         response.json())
        self.assertEqual((await client.get("/api/machine/chats")).json()["items"], [])
        public_after = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()["thread"]["events"]
        self.assertEqual(public_after, public_before)
        with self.store.connect() as db:
            due = db.execute("SELECT next_review_at FROM machine_turns").fetchone()[0]
        for at, count in ((due - 0.001, 0), (due, 1)):
            with patch("app.time.time", return_value=at):
                await self.presence(client, worker)
                self.assertEqual(len((await client.get("/api/machine/chats")).json()["items"]), count)
        with patch("app.time.time", return_value=due):
            await self.presence(client, worker)
            snapshot = (await client.get(path)).json()
            rejected = await client.post(path + "/actions",
                headers={**self.headers, "Idempotency-Key": str(uuid4()),
                         "X-Chat-Thread": snapshot["current_thread_id"]},
                json={"action": "close", "revision": snapshot["revision"], "service_state": "waiting_system"})
            self.assertEqual(rejected.headers.get("X-Machine-Conflict"), "close_not_due")

    async def test_employee_closing_prompt_requires_idle_and_three_minute_grace(self):
        client, worker, path, snapshot = await self.employee_chat()
        self.assertEqual((await self.action(client, snapshot)).status_code, 200)
        snapshot = (await client.get(path)).json()
        async def submit(action, snapshot, **values):
            return await client.post(path + "/actions",
                headers={**self.headers, "Idempotency-Key": str(uuid4()),
                         "X-Chat-Thread": snapshot["current_thread_id"]},
                json={"action": action, "revision": snapshot["revision"], **values})

        payload = {"text": "Masih ada yang bisa dibantu?", "note": "native-closing-v1",
                   "service_state": "resolved"}
        self.assertEqual((await submit("reply", snapshot, **payload)).status_code, 409)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET last_message_at=? WHERE id=?", (time.time() - 121, self.chat["chat_id"]))
            db.execute("UPDATE machine_turns SET next_review_at=?", (time.time() - 1,))
        snapshot = (await client.get(path)).json()
        asked = await submit("reply", snapshot, **payload)
        self.assertEqual(asked.status_code, 200, asked.text)
        snapshot = (await client.get(path)).json()
        self.assertNotIn("closing_protocol", snapshot["employee_context"])
        negotiated = (await client.get(path, headers={"X-Closing-Protocol": "v1"})).json()
        self.assertEqual(negotiated["employee_context"]["closing_protocol"], "v1")
        self.assertTrue(negotiated["employee_context"]["closing_prompt_pending"])
        self.assertFalse(snapshot["employee_context"]["close_allowed"])
        early = await submit("close", snapshot, service_state="resolved")
        self.assertEqual(early.headers.get("X-Machine-Conflict"), "close_not_due")
        with self.store.connect() as db:
            due = db.execute("SELECT next_review_at FROM machine_turns").fetchone()[0]
        with patch("app.time.time", return_value=due):
            await self.presence(client, worker)
            snapshot = (await client.get(path)).json()
            self.assertTrue(snapshot["employee_context"]["close_allowed"])
            closed = await submit("close", snapshot, service_state="resolved")
            self.assertEqual(closed.status_code, 200, closed.text)

    async def test_new_customer_message_invalidates_closing_prompt(self):
        client, worker, path, snapshot = await self.employee_chat()
        self.assertEqual((await self.action(client, snapshot)).status_code, 200)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET last_message_at=? WHERE id=?", (time.time() - 121, self.chat["chat_id"]))
            db.execute("UPDATE machine_turns SET next_review_at=?", (time.time() - 1,))
        snapshot = (await client.get(path)).json()
        headers = {**self.headers, "Idempotency-Key": str(uuid4()), "X-Chat-Thread": snapshot["current_thread_id"]}
        asked = await client.post(path + "/actions", headers=headers, json={
            "action": "reply", "revision": snapshot["revision"], "text": "Masih ada yang bisa dibantu?",
            "note": "native-closing-v1", "service_state": "resolved"})
        self.assertEqual(asked.status_code, 200, asked.text)
        stale = (await client.get(path)).json()
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]}, json={"text": "Ada kebutuhan baru"})
        self.assertEqual(response.status_code, 200)
        await self.presence(client, worker)
        rejected = await client.post(path + "/actions",
            headers={**self.headers, "Idempotency-Key": str(uuid4()), "X-Chat-Thread": stale["current_thread_id"]},
            json={"action": "close", "revision": stale["revision"], "service_state": "resolved"})
        self.assertEqual(rejected.headers.get("X-Machine-Conflict"), "snapshot_changed")
        current = (await client.get(path)).json()
        self.assertFalse(current["employee_context"]["close_allowed"])

    async def test_closing_prompt_after_silent_customer_review_requires_current_message(self):
        client, worker, path, snapshot = await self.employee_chat()
        self.assertEqual((await self.action(client, snapshot)).status_code, 200)
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]},
            json={"text": "Terima kasih"})
        self.assertEqual(response.status_code, 200)
        headers = {"X-Closing-Protocol": "v1"}
        fresh = (await client.get(path, headers=headers)).json()
        self.assertFalse(fresh["employee_context"]["closing_customer_reviewed"])
        self.assertEqual((await self.action(client, fresh, action="silent", text="")).status_code, 200)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET last_message_at=? WHERE id=?", (time.time() - 121, self.chat["chat_id"]))
            db.execute("UPDATE machine_turns SET next_review_at=?", (time.time() - 1,))
        reviewed = (await client.get(path, headers=headers)).json()
        self.assertTrue(reviewed["employee_context"]["closing_customer_reviewed"])
        action_headers = {**self.headers, "Idempotency-Key": str(uuid4()),
                          "X-Chat-Thread": reviewed["current_thread_id"]}
        body = {"action": "reply", "revision": reviewed["revision"], "text": "Ada lagi yang bisa dibantu?",
                "note": "native-closing-v1", "service_state": "resolved"}
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]},
            json={"text": "Ada pertanyaan baru"})
        self.assertEqual(response.status_code, 200)
        rejected = await client.post(path + "/actions", headers=action_headers, json=body)
        self.assertEqual(rejected.headers.get("X-Machine-Conflict"), "snapshot_changed")
        fresh = (await client.get(path, headers=headers)).json()
        self.assertFalse(fresh["employee_context"]["closing_customer_reviewed"])
        self.assertEqual((await self.action(client, fresh, action="silent", text="")).status_code, 200)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET last_message_at=? WHERE id=?", (time.time() - 121, self.chat["chat_id"]))
            db.execute("UPDATE machine_turns SET next_review_at=?", (time.time() - 1,))
        reviewed = (await client.get(path, headers=headers)).json()
        body["revision"] = reviewed["revision"]
        response = await client.post(path + "/actions", headers=action_headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        pending = (await client.get(path, headers=headers)).json()["employee_context"]
        self.assertTrue(pending["closing_prompt_pending"])
        self.assertFalse(pending["close_allowed"])

    async def test_employee_handoff_delivers_its_message_and_private_note_exactly_once(self):
        client, worker, path, snapshot = await self.employee_chat()
        key = str(uuid4())
        headers = {**self.headers, "Idempotency-Key": key, "X-Chat-Thread": snapshot["current_thread_id"]}
        body = {"action": "handoff", "revision": snapshot["revision"],
                "text": "Hasil pemeriksaan memerlukan bantuan rekan.", "note": "- Lanjut: periksa hasil panel."}
        first = await client.post(path + "/actions", headers=headers, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((await client.post(path + "/actions", headers=headers, json=body)).json(), first.json())
        public = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()
        self.assertEqual(sum(event.get("text") == body["text"] for event in public["thread"]["events"]), 1)
        self.assertNotIn(body["note"], json.dumps(public))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE content=? AND private=1",
                                        (body["note"],)).fetchone()[0], 1)

    async def test_handoff_template_uses_selected_human_and_replays_once(self):
        client, _, path, snapshot = await self.employee_chat()
        self.assertEqual((await self.human.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        key = str(uuid4())
        headers = {**self.headers, "Idempotency-Key": key, "X-Chat-Thread": snapshot["current_thread_id"]}
        body = {"action": "handoff", "revision": snapshot["revision"], "text": "",
                "handoff_template": "Baik, dibantu {nama} ya.", "note": "Tinjau pemeriksaan."}
        identity = (await client.get("/api/machine/me")).json()
        entry = {"kind": "primary", "action": {
            "origin": str(client.base_url), "actor_id": identity["id"], "group_id": "group-a",
            "chat_id": self.chat["chat_id"], "thread_id": snapshot["current_thread_id"], "request_id": key,
            **body, "service_state": None}}
        saved = await client.post("/api/machine/worker-journal", headers=self.headers, json=entry)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual((await client.get("/api/machine/worker-journal/pending")).json()["entries"], [entry])
        first = await client.post(path + "/actions", headers=headers, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["delivered_text"], "Baik, dibantu CS Uji ya.")
        self.assertEqual((await client.post(path + "/actions", headers=headers, json=body)).json(), first.json())
        with self.store.connect() as db:
            events = db.execute("SELECT content,private FROM events WHERE chat_id=? ORDER BY rowid",
                                (self.chat["chat_id"],)).fetchall()
            chat = db.execute("SELECT agent_id FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
            human = db.execute("SELECT id FROM agents WHERE name='CS Uji'").fetchone()
        self.assertEqual(chat["agent_id"], human["id"])
        self.assertEqual(sum(row["content"] == "Baik, dibantu CS Uji ya." and not row["private"]
                             for row in events), 1)
        self.assertEqual(sum(row["content"] == body["note"] and row["private"] for row in events), 1)
        self.assertFalse(any("{nama}" in row["content"] for row in events))

    async def test_handoff_template_waits_without_claiming_agent_when_none_available(self):
        client, _, path, snapshot = await self.employee_chat()
        headers = {**self.headers, "Idempotency-Key": str(uuid4()), "X-Chat-Thread": snapshot["current_thread_id"]}
        body = {"action": "handoff", "revision": snapshot["revision"], "text": "",
                "handoff_template": "Baik, dibantu {nama} ya.", "note": "Tinjau pemeriksaan."}
        response = await client.post(path + "/actions", headers=headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("sedang menunggu bantuan manusia", response.json()["delivered_text"])
        self.assertEqual((await client.post(path + "/actions", headers=headers, json=body)).json(), response.json())
        public = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()
        self.assertTrue(public["handoff_pending"])
        self.assertTrue(any("sedang menunggu bantuan manusia" in event["content"] for event in public["events"]))
        self.assertFalse(any("dibantu" in event["content"] or "{nama}" in event["content"]
                             for event in public["events"]))
        self.assertEqual((await self.human.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        public = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()
        self.assertFalse(public["handoff_pending"])
        with self.store.connect() as db:
            chat = db.execute("SELECT agent_id FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
            human = db.execute("SELECT id FROM agents WHERE name='CS Uji'").fetchone()
        self.assertEqual(chat["agent_id"], human["id"])

    async def test_handoff_template_rejects_wrong_action_missing_slot_and_extra_text(self):
        client, _, path, snapshot = await self.employee_chat()
        headers = {**self.headers, "Idempotency-Key": str(uuid4()), "X-Chat-Thread": snapshot["current_thread_id"]}
        for values in ({"action": "reply", "text": "", "handoff_template": "Bantu {nama}"},
                       {"action": "handoff", "text": "", "handoff_template": "Bantu rekan"},
                       {"action": "handoff", "text": "Pesan lain", "handoff_template": "Bantu {nama}"}):
            with self.subTest(values=values):
                response = await client.post(path + "/actions", headers=headers,
                                             json={"revision": snapshot["revision"], **values})
                self.assertEqual(response.status_code, 422, response.text)

    async def test_employee_followup_does_not_override_manual_reply_from_the_same_ai_account(self):
        client, worker, path, snapshot = await self.employee_chat()
        self.assertEqual((await self.action(client, snapshot)).status_code, 200)
        dashboard = self.client()
        self.assertEqual((await dashboard.post("/api/agent/login", headers=self.headers,
            json={"name": "Bot Uji", "password": "password-mesin-ujian"})).status_code, 200)
        response = await dashboard.post("/api/agent/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4())},
            json={"text": "Sekarang ditangani manual."})
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.connect() as db:
            db.execute("UPDATE machine_turns SET next_review_at=?", (time.time() - 1,))
        self.assertEqual((await client.get("/api/machine/chats")).json()["items"], [])
        fresh = (await client.get(path)).json()
        last = next(row for row in reversed(fresh["thread"]["events"]) if row["type"] == "message")
        self.assertFalse(last["machine_authored"])
        rejected = await self.action(client, fresh)
        self.assertEqual(rejected.headers.get("X-Machine-Conflict"), "answered")

    async def test_presence_requires_explicit_scope_and_migrates_old_grants_without_elevation(self):
        grants = [self.issue(), self.issue(scopes=["chats:read", "messages:send", "chats:handoff"])]
        with self.store.connect() as db:
            db.execute("DROP VIEW machine_presence_grants")
            db.execute("ALTER TABLE machine_token_scopes RENAME TO old_scopes")
            db.execute("CREATE TABLE machine_token_scopes (token_id TEXT NOT NULL REFERENCES machine_tokens(id), "
                       "scope TEXT NOT NULL CHECK(scope IN ('messages:send','chats:handoff')), PRIMARY KEY(token_id,scope))")
            db.execute("INSERT INTO machine_token_scopes SELECT * FROM old_scopes")
            db.execute("DROP TABLE old_scopes")
        restarted = create_app(self.database)
        for grant in grants:
            client = self.client(grant["token"], restarted)
            self.assertEqual((await self.presence(client, uuid4(), accepting=True)).status_code, 403)
            self.assertEqual((await client.get("/api/machine/chats")).status_code, 403)
            self.assertNotIn("presence:write", (await client.get("/api/machine/me")).json()["scopes"])
        self.assertEqual(set(restarted.state.store.machine(grants[1]["token"])["scopes"]),
                         {"chats:read", "chats:handoff", "messages:send"})
        self.store = restarted.state.store
        elevated = self.issue(scopes=["chats:read", "presence:write"])
        response = await self.presence(self.client(elevated["token"], restarted), uuid4(), accepting=True)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_presence_routes_without_browser_with_account_capacity_and_grant_subset(self):
        with self.store.connect() as db:
            db.execute("UPDATE agents SET chat_limit=1 WHERE name='Bot Uji'")
        grant = self.issue(scopes=["chats:read", "presence:write"])
        client = self.client(grant["token"])
        worker = uuid4()
        client.headers["X-Worker-ID"] = str(worker)
        response = await self.presence(client, worker, accepting=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["active_chats"], response.json()["chat_limit"]), (1, 1))
        self.assertEqual((await client.get("/api/machine/chats")).json(), {"items": [], "next_cursor": None})
        second = await self.new_chat()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()[0],
                             grant["agent_id"])
            self.assertIsNone(db.execute("SELECT agent_id FROM chats WHERE id=?", (second["chat_id"],)).fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions WHERE agent_id=?", (grant["agent_id"],)).fetchone()[0], 0)
            db.execute("UPDATE agents SET chat_limit=3 WHERE id=?", (grant["agent_id"],))
        outside = await self.new_chat("group-b")
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT agent_id FROM chats WHERE id=?", (outside["chat_id"],)).fetchone()[0])
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?", (second["chat_id"],)).fetchone()[0],
                             grant["agent_id"])
        response = await client.post("/api/machine/presence", headers=self.headers,
            json={"worker_id": str(worker), "chat_limit": 100})
        self.assertEqual(response.status_code, 422)
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()), "Authorization": "Bearer " + self.chat["token"]},
            json={"text": "Pesan untuk worker tanpa browser."})
        self.assertEqual(response.status_code, 200, response.text)
        page = (await client.get("/api/machine/chats")).json()
        self.assertEqual([item["id"] for item in page["items"]], [self.chat["chat_id"]])
        self.assertEqual((await client.get("/api/machine/chats", params={"after": self.chat["chat_id"]})).json()["items"], [])
        self.assertEqual((await client.get("/api/machine/chats", params={"after": "invalid"})).status_code, 422)

    async def test_presence_pause_and_expiry_do_not_fall_back_to_browser_and_backup_is_clean(self):
        grant = self.issue(scopes=["chats:read", "presence:write"])
        client, worker = self.client(grant["token"]), uuid4()
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        browser = self.client()
        self.assertEqual((await browser.post("/api/agent/login", headers=self.headers,
            json={"name": "Bot Uji", "password": "password-mesin-ujian"})).status_code, 200)
        self.assertEqual((await browser.post("/api/agent/routing", headers=self.headers,
            json={"accepting": False})).status_code, 200)
        heartbeat = await self.presence(client, worker)
        self.assertFalse(heartbeat.json()["accepting"])
        with self.store.connect() as db:
            seen = db.execute("SELECT last_seen FROM machine_presence WHERE agent_id=?", (grant["agent_id"],)).fetchone()[0]
            db.execute("UPDATE sessions SET last_seen=? WHERE agent_id=?", (seen + 50, grant["agent_id"]))
            with patch("app.time.time", return_value=seen + 59.999):
                self.assertTrue(online(db, grant["agent_id"]))
            with patch("app.time.time", return_value=seen + 60):
                self.assertFalse(online(db, grant["agent_id"]))
            db.execute("UPDATE machine_presence SET last_seen=?", (grant["expires_at"],))
            with patch("app.time.time", return_value=grant["expires_at"]):
                self.assertFalse(online(db, grant["agent_id"]))
            db.execute("UPDATE machine_presence SET last_seen=?", (time.time() - 60,))
        self.assertTrue((await self.presence(client, worker)).json()["online"])
        backup = Path(self.directory.name) / "presence-backup.sqlite3"
        self.store.backup(backup)
        with create_app(backup).state.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_presence").fetchone()[0], 0)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_presence").fetchone()[0], 1)
        self.store.revoke_machine_token(grant["id"])
        with self.store.connect() as db:
            self.assertFalse(online(db, grant["agent_id"]))
        self.assertEqual((await self.presence(client, worker)).status_code, 401)
        self.store.configure_agent("Bot Uji", role="bot", groups=["group-a"], chat_limit=2)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_presence").fetchone()[0], 0)

    async def test_shared_short_lease_expires_and_fences_old_worker_at_thirty_seconds(self):
        grant = self.issue(scopes=["chats:read", "presence:write"])
        first, second = self.client(grant["token"]), self.client(grant["token"])
        old, new = uuid4(), uuid4()
        first.headers["X-Worker-ID"] = str(old)
        second.headers["X-Worker-ID"] = str(new)
        with self.store.connect() as db:
            db.execute("UPDATE machine_lease_policy SET seconds=30 WHERE id=1")
        self.assertEqual((await self.presence(first, old, accepting=True)).status_code, 200)
        with self.store.connect() as db:
            seen = db.execute("SELECT last_seen FROM machine_presence WHERE agent_id=?",
                              (grant["agent_id"],)).fetchone()[0]
            with patch("app.time.time", return_value=seen + 29.999):
                self.assertTrue(online(db, grant["agent_id"]))
            with patch("app.time.time", return_value=seen + 30):
                self.assertFalse(online(db, grant["agent_id"]))
            db.execute("UPDATE machine_presence SET last_seen=? WHERE agent_id=?",
                       (time.time() - 31, grant["agent_id"]))
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
            candidate = available_agent(db, chat, time.time())
            self.assertTrue(candidate is None or candidate["id"] != grant["agent_id"])
        self.assertEqual((await first.get("/api/machine/chats")).status_code, 409)
        self.assertEqual((await self.presence(second, new, accepting=True)).status_code, 200)
        self.assertEqual((await first.get("/api/machine/chats")).status_code, 409)
        self.assertEqual((await second.get("/api/machine/chats")).status_code, 200)

    async def test_manual_transfer_cannot_assign_machine_bot_outside_worker_grant(self):
        grant = self.issue(scopes=["chats:read", "presence:write"])
        client, worker = self.client(grant["token"]), uuid4()
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        human_id = (await self.human.get("/api/agent/me")).json()["id"]
        with self.store.connect() as db:
            db.execute("INSERT INTO agent_groups VALUES (?, 'group-b')", (human_id,))
        outside = await self.new_chat("group-b")
        path = "/api/agent/chats/" + outside["chat_id"]
        self.assertEqual((await self.human.post(path + "/claim", headers=self.headers)).status_code, 200)
        denied = await self.human.post(path + "/transfer", headers=self.headers, json={"agent_id": grant["agent_id"]})
        self.assertEqual(denied.status_code, 409, denied.text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?", (outside["chat_id"],)).fetchone()[0], human_id)
        self.assertEqual((await self.presence(client, worker, accepting=False)).status_code, 200)
        inside = await self.new_chat()
        path = "/api/agent/chats/" + inside["chat_id"]
        self.assertEqual((await self.human.post(path + "/claim", headers=self.headers)).status_code, 200)
        allowed = await self.human.post(path + "/transfer", headers=self.headers, json={"agent_id": grant["agent_id"]})
        self.assertEqual(allowed.status_code, 200, allowed.text)

    async def test_discovery_pages_all_owned_pending_chats_across_active_and_inactive_capacity(self):
        chats = [self.chat]
        for _ in range(100):
            chats.append(await self.new_chat())
        for chat in chats:
            response = await self.customer.post("/api/customer/chats/" + chat["chat_id"] + "/messages",
                headers={**self.headers, "Idempotency-Key": str(uuid4()), "Authorization": "Bearer " + chat["token"]},
                json={"text": "Pesan sintetis untuk pagination worker."})
            self.assertEqual(response.status_code, 200, response.text)
        with self.store.connect() as db:
            db.execute("UPDATE agents SET chat_limit=100 WHERE name='Bot Uji'")
        grant = self.issue(scopes=["chats:read", "presence:write"])
        client, worker = self.client(grant["token"]), uuid4()
        client.headers["X-Worker-ID"] = str(worker)
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chats WHERE agent_id=?", (grant["agent_id"],)).fetchone()[0], 100)
            db.execute("UPDATE chats SET status='inactive',last_message_at=? WHERE agent_id=?",
                       (time.time() - 601, grant["agent_id"]))
        self.assertEqual((await self.presence(client, worker)).status_code, 200)
        before = self.state()
        first = (await client.get("/api/machine/chats")).json()
        second = (await client.get("/api/machine/chats", params={"after": first["next_cursor"]})).json()
        self.assertEqual((len(first["items"]), len(second["items"])), (100, 1))
        self.assertEqual(first["next_cursor"], first["items"][-1]["id"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual({item["id"] for item in first["items"] + second["items"]},
                         {chat["chat_id"] for chat in chats})
        self.assertTrue(all(set(item) == {"id", "current_thread_id", "group_id"}
                            for item in first["items"] + second["items"]))
        self.assertEqual(self.state(), before)

    async def test_presence_renewal_skips_global_lock_only_while_lease_is_fresh(self):
        if self.store.postgres_config is None:
            self.skipTest("Lock tulis global hanya ada pada PostgreSQL HA")
        client = self.client(self.issue(scopes=["chats:read", "presence:write"])["token"])
        worker = uuid4()
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        holder = self.store.connect()
        db = holder.__enter__()
        try:
            db.begin_write()
            started = time.monotonic()
            renewed = await self.presence(client, worker)
            elapsed = time.monotonic() - started
            with self.store.connect() as other:
                lease = other.execute("SELECT seconds FROM machine_lease_policy WHERE id=1").fetchone()[0]
                other.execute("UPDATE machine_presence SET last_seen=?", (time.time() - lease * 0.6,))
            stale = await self.presence(client, worker)
            takeover = await self.presence(client, uuid4())
            toggled = await self.presence(client, worker, accepting=False)
        finally:
            holder.__exit__(None, None, None)
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertLess(elapsed, 0.9)
        for response in (stale, takeover, toggled):
            self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual((await self.presence(client, worker)).status_code, 200)
        conflict = await self.presence(client, uuid4())
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.headers["X-Machine-Conflict"], "worker_lease")

    async def test_presence_fences_other_workers_tokens_and_old_actions_after_takeover(self):
        scopes = ["chats:read", "messages:send", "chats:handoff", "presence:write"]
        grant, first, snapshot = await self.owned_machine_chat(scopes=scopes)
        second = self.client(self.issue(scopes=scopes)["token"])
        old, new = uuid4(), uuid4()
        self.assertEqual((await self.presence(first, old, accepting=True)).status_code, 200)
        self.assertEqual((await self.action(first, snapshot)).status_code, 409)
        for worker in (old, new):
            conflict = await self.presence(second, worker, accepting=True)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.headers["X-Machine-Conflict"], "worker_lease")
        with self.store.connect() as db:
            db.execute("UPDATE machine_presence SET last_seen=?", (time.time() - 60,))
        self.assertEqual((await self.presence(second, new, accepting=True)).status_code, 200)
        first.headers["X-Worker-ID"] = str(old)
        second.headers["X-Worker-ID"] = str(new)
        for response in (await self.presence(first, old), await self.presence(first, old, release=True),
                         await self.action(first, snapshot), await first.get("/api/machine/chats")):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.headers["X-Machine-Conflict"], "worker_lease")
        accepted = await self.action(second, snapshot)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual((await second.get("/api/machine/chats")).json()["items"], [])
        released = await self.presence(second, new, release=True)
        self.assertEqual(released.status_code, 200, released.text)
        self.assertFalse(released.json()["online"])
        self.assertFalse(released.json()["accepting"])

    async def test_actions_require_separate_opt_in_scopes_even_with_valid_dashboard_cookie(self):
        _, _, snapshot = await self.owned_machine_chat()
        for scopes, action, text in (
            (["chats:read"], "reply", "Tidak boleh terkirim."),
            (["chats:read", "chats:handoff"], "reply", "Tidak boleh terkirim."),
            (["chats:read", "messages:send"], "handoff", ""),
        ):
            grant = self.issue(scopes=scopes)
            client = self.client(grant["token"])
            client.cookies.update(self.human.cookies)
            before = self.state()
            response = await self.action(client, snapshot, action=action, text=text)
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(self.state(), before)

    async def test_reply_is_atomic_idempotent_after_restart_and_rejects_reused_or_stale_intent(self):
        grant, client, snapshot = await self.owned_machine_chat()
        keys = [str(uuid4()), str(uuid4())]
        responses = await asyncio.gather(*(self.action(client, snapshot, key=key) for key in keys))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        winner = next(index for index, response in enumerate(responses) if response.status_code == 200)
        key, response = keys[winner], responses[winner]
        legacy_payload = {"action": "reply", "revision": snapshot["revision"], "text": "Jawaban sintetis."}
        with self.store.connect() as db:
            db.execute("UPDATE requests SET fingerprint=? WHERE request_id=? AND principal=?",
                       (digest(json.dumps(legacy_payload, sort_keys=True, separators=(",", ":"))),
                        key, "machine:" + grant["agent_id"]))
        receipt, after = response.json(), self.state()
        restarted = self.client(grant["token"], create_app(self.database))
        retry = await self.action(restarted, snapshot, key=key)
        self.assertEqual(retry.json(), receipt)
        for options in ({}, {"key": key, "text": "Isi diganti."}):
            stale = await self.action(client, snapshot, **options)
            self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(self.state(), after)
        with self.store.connect() as db:
            delivered = db.execute("SELECT * FROM events WHERE id=?", (receipt["event_id"],)).fetchone()
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
        self.assertEqual((delivered["sender_role"], delivered["author_id"], delivered["private"]),
                         ("bot", grant["agent_id"], 0))
        self.assertIsNotNone(chat["first_response_at"])
        fresh = (await client.get("/api/machine/chats/" + self.chat["chat_id"])).json()
        self.assertEqual((await self.action(client, fresh)).status_code, 409)

    async def test_live_ai_first_response_clock_starts_at_customer_message_not_assignment(self):
        for case in ("recent_message", "old_message", "no_presence"):
            with self.subTest(case=case):
                self.chat = await self.new_chat()
                grant, client, snapshot = await self.owned_machine_chat(
                    scopes=["chats:read", "presence:write", "messages:send", "chats:handoff"])
                worker = uuid4()
                client.headers["X-Worker-ID"] = str(worker)
                if case != "no_presence":
                    self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
                with self.store.connect() as db:
                    db.execute("UPDATE chats SET assigned_at=? WHERE id=?", (time.time() - 120, self.chat["chat_id"]))
                    if case == "old_message":
                        db.execute("UPDATE events SET created_at=? WHERE chat_id=? AND sender_role='customer'",
                                   (datetime.fromtimestamp(time.time() - 61, timezone.utc).isoformat(),
                                    self.chat["chat_id"]))
                if case == "no_presence":
                    listed = []
                else:
                    listed = [item["id"] for item in (await client.get("/api/machine/chats")).json()["items"]]
                await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
                    headers={"Authorization": "Bearer " + self.chat["token"]})
                with self.store.connect() as db:
                    owner = db.execute("SELECT agent_id FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()[0]
                    reassigned = db.execute(
                        "SELECT COUNT(*) FROM events WHERE chat_id=? AND content LIKE 'Belum ada respons pertama%'",
                        (self.chat["chat_id"],)).fetchone()[0]
                if case == "recent_message":
                    self.assertIn(self.chat["chat_id"], listed)
                    self.assertEqual((owner, reassigned), (grant["agent_id"], 0))
                    fresh = (await client.get("/api/machine/chats/" + self.chat["chat_id"])).json()
                    response = await self.action(client, fresh)
                    self.assertEqual(response.status_code, 200, response.text)
                else:
                    self.assertNotIn(self.chat["chat_id"], listed)
                    self.assertEqual((owner, reassigned), (None, 1))
                self.store.revoke_machine_token(grant["id"])

    async def test_action_rechecks_notes_owner_thread_close_deadlines_and_revocation_without_writes(self):
        for change in ("note", "owner", "closed", "thread", "response_deadline", "close_deadline", "revoked"):
            with self.subTest(change=change):
                grant, client, snapshot = await self.owned_machine_chat()
                thread = None
                with self.store.connect() as db:
                    if change == "note":
                        event(db, self.chat["chat_id"], "Bot Uji", "message", "Catatan internal.", private=True)
                    elif change == "owner":
                        human = db.execute("SELECT id FROM agents WHERE name='CS Uji'").fetchone()["id"]
                        db.execute("UPDATE chats SET agent_id=? WHERE id=?", (human, self.chat["chat_id"]))
                    elif change == "closed":
                        db.execute("UPDATE chats SET status='closed' WHERE id=?", (self.chat["chat_id"],))
                    elif change == "thread":
                        thread = str(uuid4())
                    elif change == "response_deadline":
                        db.execute("UPDATE chats SET assigned_at=? WHERE id=?",
                                   (time.time() - 60, self.chat["chat_id"]))
                    elif change == "close_deadline":
                        db.execute("UPDATE chats SET last_message_at=? WHERE id=?",
                                   (time.time() - 3600, self.chat["chat_id"]))
                if change in {"response_deadline", "close_deadline"}:
                    snapshot = (await client.get("/api/machine/chats/" + self.chat["chat_id"])).json()
                if change == "revoked":
                    self.store.revoke_machine_token(grant["id"])
                before = self.state()
                response = await self.action(client, snapshot, thread=thread)
                self.assertEqual(response.status_code, 401 if change == "revoked" else 409, response.text)
                self.assertEqual(self.state(), before)

    async def test_handoff_wait_is_visible_idempotent_persisted_and_resolves_without_another_model(self):
        grant, client, snapshot = await self.owned_machine_chat(
            scopes=["chats:read", "presence:write", "messages:send", "chats:handoff"])
        worker = uuid4()
        client.headers["X-Worker-ID"] = str(worker)
        self.assertEqual((await self.presence(client, worker, accepting=True)).status_code, 200)
        key = str(uuid4())
        with self.store.connect() as db:
            human = db.execute("SELECT * FROM agents WHERE name='CS Uji'").fetchone()
        busy = await self.new_chat()
        for condition in ("paused", "offline", "full"):
            with self.subTest(condition=condition):
                with self.store.connect() as db:
                    db.execute("UPDATE agents SET accepting=?,chat_limit=1 WHERE id=?",
                               (condition != "paused", human["id"]))
                    db.execute("UPDATE sessions SET last_seen=? WHERE agent_id=?",
                               (time.time() - 61 if condition == "offline" else time.time(), human["id"]))
                if condition == "full":
                    with self.store.connect() as db:
                        db.execute("UPDATE chats SET status='active',agent_id=?,assigned_at=? WHERE id=?",
                                   (human["id"], time.time(), busy["chat_id"]))
                response = await self.action(client, snapshot, action="handoff", text="", key=key)
                self.assertEqual(response.status_code, 200, response.text)
                public = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
                    headers={"Authorization": "Bearer " + self.chat["token"]})).json()
                self.assertTrue(public["handoff_pending"])
                self.assertEqual(public["agent_id"], grant["agent_id"])
                notices = [item for item in public["events"] if "sedang menunggu bantuan manusia" in item["content"]]
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0]["id"], response.json()["event_id"])
                self.assertEqual(notices[0]["sender_role"], "system")
        receipt = response.json()
        restarted_app = create_app(self.database)
        restarted = self.client(grant["token"], restarted_app)
        restarted.headers["X-Worker-ID"] = str(worker)
        with self.store.connect() as db:
            db.execute("UPDATE chats SET assigned_at=? WHERE id=?",
                       (time.time() - 61, self.chat["chat_id"]))
        await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?",
                                        (self.chat["chat_id"],)).fetchone()[0], grant["agent_id"])
            self.assertIsNone(db.execute("SELECT first_response_at FROM chats WHERE id=?",
                                        (self.chat["chat_id"],)).fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoff_waits").fetchone()[0], 1)
        fresh = (await restarted.get("/api/machine/chats/" + self.chat["chat_id"])).json()
        blocked = await self.action(restarted, fresh)
        self.assertEqual(blocked.headers["X-Machine-Conflict"], "handoff_pending")
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "Authorization": "Bearer " + self.chat["token"]}, json={"text": "Saya masih menunggu."})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await restarted.get("/api/machine/chats")).json()["items"], [])
        with self.store.connect() as db:
            db.execute("UPDATE chats SET status='closed' WHERE id=?", (busy["chat_id"],))
            db.execute("UPDATE sessions SET last_seen=? WHERE agent_id=?", (time.time(), human["id"]))
        self.assertEqual((await self.human.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        after = self.state()
        retry = await self.action(restarted, snapshot, action="handoff", text="", key=key)
        self.assertEqual(retry.json(), receipt)
        self.assertEqual(self.state(), after)
        with self.store.connect() as db:
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
        self.assertEqual((chat["status"], chat["agent_id"]), ("active", human["id"]))
        self.assertNotEqual(chat["agent_id"], grant["agent_id"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoff_waits").fetchone()[0], 0)
        answer = "Saya agen manusia, saya lanjutkan pemeriksaannya."
        response = await self.human.post("/api/agent/chats/" + self.chat["chat_id"] + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid4()),
                     "X-Chat-Thread": self.chat["thread_id"]}, json={"text": answer})
        self.assertEqual(response.status_code, 200, response.text)
        public = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
            headers={"Authorization": "Bearer " + self.chat["token"]})).json()
        replies = [event for event in public["events"] if event.get("content") == answer]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["sender_role"], "agent")
        self.assertFalse(public["handoff_pending"])
        self.assertEqual((await restarted.get("/api/machine/chats")).json()["items"], [])

    async def test_ai_browser_session_without_ready_worker_cannot_receive_automatic_chats(self):
        self.store.create_agent("Admin AI Offline", "password-admin-ujian", role="admin", groups=["group-a"])
        self.store.set_ai_identity("Admin AI Offline", True)
        browser = self.client()
        self.assertEqual((await browser.post("/api/agent/login", headers=self.headers,
            json={"name": "Admin AI Offline", "password": "password-admin-ujian"})).status_code, 200)
        self.assertEqual((await browser.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        chat = await self.new_chat()
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT agent_id FROM chats WHERE id=?",
                                        (chat["chat_id"],)).fetchone()[0])

    async def test_handoff_wait_survives_private_note_but_clears_on_manual_reply_or_close(self):
        browser = self.client()
        self.assertEqual((await browser.post("/api/agent/login", headers=self.headers,
            json={"name": "Bot Uji", "password": "password-mesin-ujian"})).status_code, 200)
        for ending in ("reply", "close"):
            with self.subTest(ending=ending):
                if ending == "close":
                    self.chat = await self.new_chat()
                _, machine, snapshot = await self.owned_machine_chat()
                self.assertEqual((await self.action(machine, snapshot, action="handoff", text="")).status_code, 200)
                path = "/api/agent/chats/" + self.chat["chat_id"] + "/messages"
                headers = {**self.headers, "Idempotency-Key": str(uuid4()),
                           "X-Chat-Thread": self.chat["thread_id"]}
                self.assertEqual((await browser.post(path + "?private=true", headers=headers,
                    json={"text": "Catatan internal sintetis."})).status_code, 200)
                with self.store.connect() as db:
                    self.assertIsNotNone(db.execute("SELECT 1 FROM handoff_waits WHERE thread_id=?",
                                                   (self.chat["thread_id"],)).fetchone())
                if ending == "reply":
                    response = await browser.post(path, headers={**headers, "Idempotency-Key": str(uuid4())},
                        json={"text": "Saya tangani langsung."})
                else:
                    response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/close",
                        headers={**headers, "Authorization": "Bearer " + self.chat["token"]})
                self.assertEqual(response.status_code, 200, response.text)
                public = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"],
                    headers={"Authorization": "Bearer " + self.chat["token"]})).json()
                self.assertFalse(public["handoff_pending"])
                with self.store.connect() as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM handoff_waits WHERE thread_id=?",
                                                (self.chat["thread_id"],)).fetchone())

    async def test_return_visit_prioritizes_ready_ai_not_previous_human_or_old_cooldown(self):
        groups = ["group-a"]
        self.store.create_agent("Admin AI Return", "password-admin-ujian", role="admin", groups=groups)
        self.store.set_ai_identity("Admin AI Return", True)
        grant = self.store.issue_machine_token(
            "Admin AI Return", groups=groups, label="Kunjungan baru",
            scopes=["chats:read", "presence:write"])
        path = "/api/agent/chats/" + self.chat["chat_id"]
        self.assertEqual((await self.human.post(path + "/claim", headers=self.headers)).status_code, 200)
        human_id = (await self.human.get("/api/agent/me")).json()["id"]
        headers = {**self.headers, "Authorization": "Bearer " + self.chat["token"],
                   "X-Chat-Thread": self.chat["thread_id"]}
        self.assertEqual((await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/close",
            headers=headers)).status_code, 200)
        with self.store.connect() as db:
            db.execute("INSERT INTO response_timeouts VALUES (?,?,?)",
                       (self.chat["chat_id"], grant["agent_id"], time.time() + 120))
        machine = self.client(grant["token"])
        self.assertEqual((await self.presence(machine, uuid4(), accepting=True)).status_code, 200)
        self.assertEqual((await self.human.post("/api/agent/routing", headers=self.headers,
            json={"accepting": True})).status_code, 200)
        response = await self.customer.post("/api/customer/chats/" + self.chat["chat_id"] + "/threads",
            headers={**headers, "Idempotency-Key": str(uuid4())}, json={
                "brand": "group-a", "name": "Pelanggan Sintetis", "login_id": "demo-return",
                "category": "Pertanyaan umum", "previous_thread_id": self.chat["thread_id"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotEqual(response.json()["thread_id"], self.chat["thread_id"])
        current = (await self.customer.get("/api/customer/chats/" + self.chat["chat_id"], headers=headers)).json()
        self.assertEqual(current["agent_id"], grant["agent_id"])
        self.assertFalse(current["handoff_pending"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT agent_id FROM threads WHERE id=?",
                                        (self.chat["thread_id"],)).fetchone()[0], human_id)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM response_timeouts WHERE chat_id=?",
                                        (self.chat["chat_id"],)).fetchone()[0], 0)

    async def test_legacy_timeout_migration_expires_permanent_exclusions(self):
        human_id = (await self.human.get("/api/agent/me")).json()["id"]
        with self.store.connect() as db:
            db.execute("DROP TABLE response_timeouts")
            db.execute("CREATE TABLE response_timeouts (chat_id TEXT NOT NULL REFERENCES chats(id), "
                       "agent_id TEXT NOT NULL REFERENCES agents(id), PRIMARY KEY(chat_id,agent_id))")
            db.execute("INSERT INTO response_timeouts VALUES (?,?)", (self.chat["chat_id"], human_id))
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (human_id,))
        restarted = create_app(self.database)
        with restarted.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT retry_at FROM response_timeouts").fetchone()[0], 0)
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.chat["chat_id"],)).fetchone()
            self.assertEqual(available_agent(db, chat, time.time())["id"], human_id)
