import asyncio
import base64
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from pg8000.dbapi import InterfaceError
from starlette.requests import Request

from app import MAX_ATTACHMENT, assign, create_app
from database import DatabaseUnavailable
from storage import DEFAULT_CATEGORIES, Store


def configure_test_widgets(store):
    for widget_id in ("general", "group-a", "group-b", "group-c"):
        widget = store.widget(widget_id)
        store.save_widget(
            widget_id, title=widget["title"], greeting=widget["greeting"], group_id=widget["group_id"],
            select_group=widget["select_group"], allowed_groups=widget["allowed_groups"],
            categories=DEFAULT_CATEGORIES, category_required=widget["category_required"])


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_creates_local_agent_with_scoped_groups_and_no_email(self):
        admin = await self.extra_agent("Admin Buat Agen", role="admin")
        route = "/api/admin/agents"
        body = {"name": " Agen Baru ", "password": "synthetic-password", "groups": ["group-a", "group-b"]}
        self.assertEqual((await self.customer.post(route, headers=self.headers, json=body)).status_code, 401)
        self.assertEqual((await self.first.post(route, headers=self.headers, json=body)).status_code, 403)
        self.assertEqual((await admin.post(route, headers={**self.headers, "Origin": "https://other.example"},
                                           json=body)).status_code, 403)
        response = await admin.post(route, headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
                                     base_url="http://127.0.0.1:8890") as new_agent:
            login = await new_agent.post("/api/agent/login", headers=self.headers,
                                         json={"name": "Agen Baru", "password": "synthetic-password"})
            self.assertEqual(login.status_code, 200, login.text)
            account = (await new_agent.get("/api/agent/me")).json()
            self.assertEqual(account["role"], "agent")
            self.assertFalse(account["accepting"])
            self.assertEqual(set(account["groups"]), {"group-a", "group-b"})
            self.assertEqual(account["chat_limit"], 20)
        duplicate = await admin.post(route, headers=self.headers, json={**body, "name": "agen baru"})
        self.assertEqual(duplicate.status_code, 422)

    async def test_new_agent_rejects_invalid_credentials_groups_and_role(self):
        admin = await self.extra_agent("Admin Validasi Agen", role="admin")
        route = "/api/admin/agents"
        body = {"name": "Agen Validasi", "password": "synthetic-password", "groups": ["group-a"]}
        self.app.state.store.save_group("arsip-uji", "Arsip Uji")
        self.app.state.store.archive_group("arsip-uji", (await admin.get("/api/agent/me")).json()["id"])
        for invalid in (
                {**body, "name": "   "}, {**body, "password": "secret12345"},
                {**body, "groups": []}, {**body, "groups": ["tidak-ada"]},
                {**body, "groups": ["arsip-uji"]},
                {**body, "role": "admin"}, {**body, "email": "unused@example.invalid"}):
            with self.subTest(invalid=invalid):
                response = await admin.post(route, headers=self.headers, json=invalid)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(invalid["password"], response.text)
        with self.app.state.store.connect() as db:
            self.assertIsNone(db.execute("SELECT id FROM agents WHERE name=?", (body["name"],)).fetchone())

    async def test_new_agent_rechecks_admin_session_in_write_transaction(self):
        admin = await self.extra_agent("Admin Sesi Dicabut", role="admin")
        store = self.app.state.store
        create = store.create_agent

        def revoke_then_create(*args, **kwargs):
            store.logout(admin.cookies["agent_session"])
            return create(*args, **kwargs)

        with patch.object(store, "create_agent", side_effect=revoke_then_create):
            response = await admin.post("/api/admin/agents", headers=self.headers, json={
                "name": "Agen Tidak Dibuat", "password": "synthetic-password", "groups": ["group-a"]})
        self.assertEqual(response.status_code, 403, response.text)
        with store.connect() as db:
            self.assertIsNone(db.execute("SELECT id FROM agents WHERE name=?", ("Agen Tidak Dibuat",)).fetchone())

    async def test_office_enrollment_requires_same_origin_admin_and_fails_closed(self):
        admin = await self.extra_agent("Admin Pendaftaran", role="admin")
        route = "/api/admin/office-panel/pairing"
        origin = str(admin.base_url).rstrip("/")
        headers = {**self.headers, "Origin": origin}
        config = await admin.get("/api/admin/config")
        self.assertFalse(config.json()["office_enrollment"])
        self.assertEqual((await self.customer.post(route, headers=headers)).status_code, 401)
        self.assertEqual((await self.first.post(route, headers=headers)).status_code, 403)
        self.assertEqual((await admin.post(route, headers={**headers, "Origin": "https://other.example"})).status_code, 403)
        self.assertEqual((await admin.post(route, headers=self.headers)).status_code, 403)
        self.assertEqual((await admin.post(route, headers=headers)).status_code, 503)

        key, code = "i" * 43, "c" * 43
        configured = create_app(self.app.state.store.path, office_issuer_key=key)
        transport = httpx.ASGITransport(app=configured, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url=origin, cookies=admin.cookies) as client:
            config = await client.get("/api/admin/config")
            self.assertTrue(config.json()["office_enrollment"])
            with patch("app.issue_browser_code", return_value=code) as issue:
                response = await client.post(route, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.json(), {"code": code})
                issue.assert_called_once_with(key)
            with patch("app.issue_browser_code", side_effect=TimeoutError("fixture")):
                response = await client.post(route, headers=headers)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("code", response.json())

    async def test_brand_logo_is_public_only_for_a_configured_widget(self):
        config = (await self.customer.get("/api/widgets/group-a")).json()
        self.assertIsNone(config["logo_url"])
        self.assertEqual((await self.customer.get("/api/groups/group-a/logo")).status_code, 404)
        self.assertIsNone((await self.customer.get("/api/widgets/general")).json()["logo_url"])
        for widget_id in ("general", "group-d", "not-a-widget"):
            self.assertEqual((await self.customer.get(f"/api/widgets/{widget_id}/logo")).status_code, 404)

    async def test_admin_can_customize_group_logo_for_workspace_and_widget(self):
        admin = await self.extra_agent("Brand Logo Admin", role="admin")
        endpoint = "/api/admin/groups/group-a/logo"
        photo = b"\x89PNG\r\n\x1a\ncustom-brand-logo"
        body = {"photo": base64.b64encode(photo).decode()}
        self.assertEqual((await self.first.put(endpoint, headers=self.headers, json=body)).status_code, 403)
        self.assertEqual((await self.customer.put(endpoint, headers=self.headers, json=body)).status_code, 401)
        self.assertEqual((await admin.put(endpoint, headers=self.headers, json=body)).status_code, 200)

        config = (await admin.get("/api/admin/config")).json()
        group = next(item for item in config["groups"] if item["id"] == "group-a")
        self.assertTrue(group["has_custom_logo"])
        self.assertEqual(group["logo_version"], 1)
        agent_identity = (await admin.get("/api/agent/me")).json()
        self.assertEqual(next(item for item in agent_identity["group_catalog"]
                              if item["id"] == "group-a")["logo_url"], group["logo_url"])
        self.assertEqual((await admin.get("/api/widgets/group-a")).json()["logo_url"], group["logo_url"])
        response = await self.customer.get(group["logo_url"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.content, photo)
        self.assertFalse(next(item for item in config["groups"] if item["id"] == "group-b")["has_custom_logo"])
        for invalid in ("not-base64", base64.b64encode(b"<svg/>").decode()):
            self.assertEqual((await admin.put(endpoint, headers=self.headers,
                                              json={"photo": invalid})).status_code, 422)

        self.assertEqual((await admin.delete(endpoint, headers=self.headers)).status_code, 200)
        groups = (await admin.get("/api/admin/config")).json()["groups"]
        group = next(item for item in groups if item["id"] == "group-a")
        self.assertFalse(group["has_custom_logo"])
        self.assertEqual(group["logo_version"], 0)
        self.assertIsNone(group["logo_url"])
        self.assertEqual((await self.customer.get("/api/groups/group-a/logo")).status_code, 404)
        self.assertEqual((await self.customer.get("/api/groups/not-a-group/logo")).status_code, 404)

    async def test_favicon_is_a_public_image_without_exposing_other_static_files(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://127.0.0.1:8890") as guest:
            response = await guest.get("/static/favicon.svg")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "image/svg+xml")
            self.assertEqual((await guest.get("/static/not-public.svg")).status_code, 404)

    async def test_existing_custom_widgets_are_not_reseeded_on_reopen(self):
        path = Path(self.directory.name) / "custom.sqlite3"
        store = Store(path)
        with store.connect() as db:
            db.execute("DELETE FROM widget_groups")
            db.execute("DELETE FROM widgets")
            db.execute("DELETE FROM chat_groups")
        store.save_group("group-f", "group-f")
        store.save_widget("group-f", title="group-f", greeting="Selamat datang",
                          group_id="group-f", select_group=False, allowed_groups=[],
                          categories=["Pertanyaan umum"], category_required=False)
        reopened = Store(path)
        self.assertEqual([widget["id"] for widget in reopened.widgets()], ["group-f"])
        self.assertEqual([group["id"] for group in reopened.groups()], ["group-f"])

    async def test_direct_chat_page_validates_group_without_creating_chat_or_changing_embed(self):
        with self.app.state.store.connect() as db:
            before = db.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        direct = await self.customer.get("/chat/group-a")
        self.assertEqual(direct.status_code, 200)
        self.assertIn('data-chat-page="true"', direct.text)
        self.assertNotIn('data-chat-page="true"', (await self.customer.get("/widget/group-a")).text)
        self.assertEqual((await self.customer.get("/chat/not-a-widget")).status_code, 404)
        self.assertEqual((await self.customer.get("/chat/group-a?group=group-b")).status_code, 422)
        admin = await self.extra_agent("Admin Chat Page", role="admin")
        config = (await self.customer.get("/api/widgets/group-a")).json()
        body = {key: config[key] for key in ("title", "greeting", "group_id", "select_group",
                "allowed_groups", "categories", "category_required")}
        body.update(select_group=True, allowed_groups=["group-a", "group-b"])
        self.assertEqual((await admin.put("/api/admin/widgets/group-a", headers=self.headers,
                                         json=body)).status_code, 200)
        direct = await self.customer.get("/chat/group-a?group=group-b")
        self.assertEqual(direct.status_code, 200)
        self.assertIn('data-chat-group="group-b"', direct.text)
        self.assertIn("frame-ancestors 'none'", direct.headers["content-security-policy"])
        self.assertEqual((await self.customer.get("/chat/group-a?group=group-c")).status_code, 422)
        with self.app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chats").fetchone()[0], before)

    async def test_welcome_message_is_configurable_once_per_visit_and_not_an_agent_response(self):
        admin = await self.extra_agent("Admin Welcome", role="admin")
        endpoint = "/api/admin/widgets/group-a"
        widget = (await admin.get("/api/admin/config")).json()["widgets"]
        config = next(item for item in widget if item["id"] == "group-a")
        body = {key: config[key] for key in ("title", "greeting", "group_id", "select_group",
                "allowed_groups", "categories", "category_required")}
        message = "Selamat datang\nSilakan tulis pertanyaan Anda."
        self.assertEqual((await admin.put(endpoint, headers=self.headers,
            json={**body, "welcome_message": message})).status_code, 200)
        self.assertEqual((await admin.put(endpoint, headers=self.headers, json=body)).status_code, 200)
        self.assertEqual((await self.customer.get("/api/widgets/group-a")).json()["welcome_message"], message)
        start = {"widget_id": "group-a", "name": "Welcome QA", "login_id": "welcome-qa", "category": "Pertanyaan umum"}
        identity = (await self.customer.post("/api/customer/chats", headers=self.headers, json=start)).json()
        customer_path = "/api/customer/chats/" + identity["chat_id"]
        headers = {**self.headers, "Authorization": "Bearer " + identity["token"],
                   "X-Chat-Thread": identity["thread_id"]}
        for _ in range(2):
            detail = (await self.customer.get(customer_path, headers=headers)).json()
            welcome = [item for item in detail["events"] if item["kind"] == "welcome"]
            self.assertEqual(len(welcome), 1)
            self.assertEqual(welcome[0]["content"], message)
            self.assertEqual(welcome[0]["sender_role"], "system")
            native = next(item for item in detail["thread"]["events"] if item["id"] == welcome[0]["id"])
            self.assertEqual(native["type"], "system_message")
            self.assertIsNone(native["author_id"])
        with self.app.state.store.connect() as db:
            row = db.execute("SELECT first_response_at,agent_id FROM chats WHERE id=?", (identity["chat_id"],)).fetchone()
            self.assertIsNone(row["first_response_at"])
        self.assertEqual((await self.customer.post(customer_path + "/close", headers=headers)).status_code, 200)
        self.assertEqual((await admin.put(endpoint, headers=self.headers,
            json={**body, "welcome_message": "Welcome kunjungan berikutnya"})).status_code, 200)
        key = str(uuid.uuid4())
        resumed = {**start, "previous_thread_id": identity["thread_id"]}
        for _ in range(2):
            response = await self.customer.post(customer_path + "/threads",
                headers={**headers, "Idempotency-Key": key}, json=resumed)
            self.assertEqual(response.status_code, 200, response.text)
        detail = (await self.customer.get(customer_path, headers=headers)).json()
        self.assertEqual([item["content"] for item in detail["events"] if item["kind"] == "welcome"],
                         ["Welcome kunjungan berikutnya"])
        history = (await self.customer.get(customer_path, headers=headers,
                                          params={"thread_id": identity["thread_id"]})).json()
        self.assertEqual([item["content"] for item in history["events"] if item["kind"] == "welcome"], [message])
        self.assertEqual((await admin.put(endpoint, headers=self.headers,
            json={**body, "welcome_message": ""})).status_code, 200)
        identity = (await self.customer.post("/api/customer/chats", headers=self.headers, json=start)).json()
        detail = (await self.customer.get("/api/customer/chats/" + identity["chat_id"],
            headers={"Authorization": "Bearer " + identity["token"]})).json()
        self.assertFalse(any(item["kind"] == "welcome" for item in detail["events"]))

    async def test_custom_widget_form_snapshot_validation_and_embedding_policy(self):
        admin = await self.extra_agent("Admin Form", role="admin")
        config = (await self.customer.get("/api/widgets/group-a")).json()
        body = {key: config[key] for key in ("title", "greeting", "group_id", "select_group",
                "allowed_groups", "categories", "category_required")}
        body.update(form_fields=[{"id": "email", "label": "Email", "type": "email", "required": True}],
                    embed_origins=["https://EXAMPLE.com:443/"])
        endpoint = "/api/admin/widgets/group-a"
        response = await admin.put(endpoint, headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        page = await self.customer.get("/widget/group-a")
        self.assertIn("frame-ancestors 'self' https://example.com", page.headers["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", (await admin.get("/agent")).headers["content-security-policy"])
        start = {"widget_id": "group-a", "login_id": "form-test", "name": "Form", "category": "Pertanyaan umum"}
        for answers in ({}, {"email": "invalid"}, {"email": "a@b.test", "unknown": "x"}):
            self.assertEqual((await self.customer.post("/api/customer/chats", headers=self.headers,
                json={**start, "answers": answers})).status_code, 422)
        created = await self.customer.post("/api/customer/chats", headers=self.headers,
            json={**start, "answers": {"email": "form@example.test"}})
        self.assertEqual(created.status_code, 200, created.text)
        path = "/api/agent/chats/" + created.json()["chat_id"]
        before = (await self.first.get(path)).json()
        form = next(event for event in before["events"] if event["kind"] == "filled_form")
        self.assertIn({"id": "email", "label": "Email", "answer": "form@example.test"}, form["fields"])
        for origins in (["https://*.example.com"], ["https://example.com; frame-ancestors *"]):
            self.assertEqual((await admin.put(endpoint, headers=self.headers,
                json={**body, "embed_origins": origins})).status_code, 422)
        self.assertEqual((await admin.put(endpoint, headers=self.headers,
            json={**body, "form_fields": []})).status_code, 200)
        self.assertEqual(next(event for event in (await self.first.get(path)).json()["events"]
                              if event["kind"] == "filled_form"), form)

    async def test_tags_are_visit_scoped_searchable_and_not_employee_events(self):
        admin = await self.extra_agent("Tag admin", role="admin")
        await admin.post("/api/admin/tags/group-a", headers=self.headers,
                         json={"name": "Support Pending"})
        headers = await self.interaction_headers()
        await self.first.post(self.agent_path + "/claim", headers=headers)
        before = (await self.first.get(self.agent_path)).json()
        body = {"tag": " Support Pending ", "active": True}
        self.assertEqual((await self.second.put(self.agent_path + "/tags",
            headers=headers, json=body)).status_code, 403)
        for _ in range(2):
            self.assertEqual((await self.first.put(self.agent_path + "/tags",
                headers=headers, json=body)).status_code, 200)
        detail = (await self.first.get(self.agent_path)).json()
        self.assertEqual(detail["tags"], ["support pending"])
        self.assertEqual(detail["thread"]["events"], before["thread"]["events"])
        self.assertEqual(detail["updated_at"], before["updated_at"])
        for params in ({"tag": "support pending"}, {"q": "support pending"}):
            self.assertEqual((await self.first.get("/api/agent/inbox", params=params)).json()["total"], 1)
        await self.customer.post(self.path + "/close", headers=headers)
        await self.resume_chat()
        self.assertEqual((await self.first.get(self.agent_path)).json()["tags"], [])
        archived = (await self.first.get(self.agent_path, params={"thread_id": headers["X-Chat-Thread"]})).json()
        self.assertEqual(archived["tags"], ["support pending"])

    async def test_whispers_are_participant_only_idempotent_and_not_native_turns(self):
        headers = {**await self.interaction_headers(), "Idempotency-Key": str(uuid.uuid4())}
        await self.first.post(self.agent_path + "/claim", headers=headers)
        recipient = (await self.second.get("/api/agent/me")).json()["id"]
        third = await self.extra_agent("Observer", groups=["group-a"])
        cursor = (await self.second.get("/api/agent/whisper-updates")).json()["cursor"]
        before = (await self.first.get(self.agent_path)).json()["thread"]["events"]
        body = {"recipient_id": recipient, "text": "Instruksi privat, bukan instruksi AI."}
        for _ in range(2):
            response = await self.first.post(self.agent_path + "/whispers", headers=headers, json=body)
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.first.post(self.agent_path + "/whispers", headers=headers,
            json={**body, "text": "Berbeda"})).status_code, 409)
        owner = (await self.first.get(self.agent_path)).json()
        self.assertEqual(len(owner["whispers"]), 1)
        self.assertEqual(owner["thread"]["events"], before)
        self.assertEqual(len((await self.second.get(self.agent_path)).json()["whispers"]), 1)
        for client, path in ((third, self.agent_path), (self.customer, self.path)):
            self.assertEqual((await client.get(path)).json()["whispers"], [])
        notifications = (await self.second.get("/api/agent/whisper-updates", params={"after": cursor})).json()
        self.assertEqual(len(notifications["events"]), 1)
        self.assertNotIn("text", notifications["events"][0])
        await self.customer.post(self.path + "/close", headers=headers)
        await self.resume_chat()
        fresh = {**headers, **await self.interaction_headers()}
        self.assertEqual((await self.first.post(self.agent_path + "/whispers", headers=fresh,
            json=body)).status_code, 409)

    async def test_private_canned_import_is_isolated_atomic_and_role_guarded(self):
        endpoint = "/api/agent/canned-import"
        body = {"group_id": "group-a", "scope": "private",
                "items": [{"shortcut": "support", "text": "Halo {{login_id}}."}]}
        self.assertEqual((await self.first.post(endpoint, headers=self.headers, json=body)).status_code, 200)
        listing = "/api/agent/canned-responses?group_id=group-a"
        self.assertEqual((await self.first.get(listing)).json()[0]["scope"], "private")
        self.assertEqual((await self.second.get(listing)).json(), [])
        self.assertEqual((await self.first.post(endpoint, headers=self.headers,
            json={**body, "scope": "shared"})).status_code, 403)
        bad = {**body, "items": [{"shortcut": "new", "text": "Rollback"},
                                {"shortcut": "INVALID", "text": "Invalid"}]}
        self.assertEqual((await self.first.post(endpoint, headers=self.headers, json=bad)).status_code, 422)
        self.assertEqual([item["shortcut"] for item in (await self.first.get(listing)).json()], ["support"])
        self.assertEqual((await self.second.delete("/api/agent/canned-responses/group-a/support",
            headers=self.headers)).status_code, 404)

    async def test_traffic_expiry_handles_legacy_foreign_key_without_cascade(self):
        with self.app.state.store.connect() as db:
            db.execute("DROP TABLE website_pages")
            db.execute("CREATE TABLE website_pages (id INTEGER PRIMARY KEY, "
                       "visitor_id TEXT NOT NULL REFERENCES website_visitors(id), "
                       "url TEXT NOT NULL, visited_at REAL NOT NULL)")
        endpoint = "/api/widgets/group-a/visitors"
        body = {"visit": {"page_url": "https://example.test/traffic"}}
        expired = await self.customer.post(endpoint, headers=self.headers, json=body)
        fresh = await self.customer.post(endpoint, headers=self.headers, json=body)
        self.assertEqual(expired.status_code, 200, expired.text)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE website_visitors SET last_seen=? WHERE id=?",
                       (time.time() - 8 * 86400, expired.json()["id"]))
        response = await self.customer.post(endpoint, headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        with self.app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM website_visitors WHERE id=?",
                (expired.json()["id"],)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM website_pages WHERE visitor_id=?",
                (expired.json()["id"],)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM website_pages WHERE visitor_id=?",
                (fresh.json()["id"],)).fetchone()[0], 1)

    async def test_traffic_tokens_page_redaction_scopes_and_proactive_invites(self):
        response = await self.customer.post("/api/widgets/group-a/visitors", headers=self.headers,
            json={"visit": {"page_url": "https://example.test/support?secret=hidden#private"}})
        self.assertEqual(response.status_code, 200, response.text)
        visitor = response.json()
        path = "/api/visitors/" + visitor["id"] + "/visit"
        traffic = (await self.first.get("/api/agent/traffic")).json()
        self.assertEqual(traffic[0]["pages"][0]["url"], "https://example.test/support")
        foreign = await self.extra_agent("Foreign Traffic", groups=["group-c"])
        invite = "/api/agent/traffic/" + visitor["id"] + "/invite"
        self.assertEqual((await foreign.get("/api/agent/traffic")).json(), [])
        self.assertEqual((await foreign.post(invite, headers=self.headers, json={"text": "Hi"})).status_code, 404)
        self.assertEqual((await self.first.post(invite, headers=self.headers, json={"text": "Bisa dibantu?"})).status_code, 200)
        self.assertEqual((await self.first.post(invite, headers=self.headers, json={"text": "Lagi"})).status_code, 429)
        body = {"token": visitor["token"], "visit": {"page_url": "https://example.test/next"}}
        self.assertEqual((await self.customer.post(path, headers=self.headers,
            json={**body, "token": "invalid" * 5})).status_code, 404)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE website_visitors SET last_seen=last_seen-3")
        self.assertEqual((await self.customer.post(path, headers=self.headers, json=body)).json()["invitation"], "Bisa dibantu?")
        with self.app.state.store.connect() as db:
            db.execute("UPDATE website_visitors SET last_seen=last_seen-3")
        created = (await self.customer.post("/api/customer/chats", headers=self.headers,
            json={"widget_id": "group-a", "login_id": "traffic-test", "name": "Traffic",
                  "category": "Pertanyaan umum"})).json()
        self.customer.headers["Authorization"] = "Bearer " + created["token"]
        linked = await self.customer.post(path, headers=self.headers,
            json={**body, "chat_id": created["chat_id"]})
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertIsNone(linked.json()["invitation"])
        self.assertEqual((await self.first.post(invite, headers=self.headers, json={"text": "Hi"})).status_code, 409)

    async def test_cross_group_transfer_note_is_private_authored_and_atomic(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        before = (await self.first.get(self.agent_path)).json()
        body = {"group_id": "group-c", "note": "Catatan pindah grup."}
        denied = await self.first.post(self.agent_path + "/transfer", headers=self.headers, json=body)
        self.assertEqual(denied.status_code, 422)
        self.assertEqual((await self.first.get(self.agent_path)).json()["events"], before["events"])
        with self.app.state.store.connect() as db:
            db.execute("INSERT INTO agent_groups VALUES (?,?)", (before["agent_id"], "group-c"))
        result = await self.first.post(self.agent_path + "/transfer", headers=self.headers, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        after = (await self.first.get(self.agent_path)).json()
        self.assertEqual(after["brand"], "group-c")
        self.assertEqual(after["status"], "queued")
        note = next(event for event in after["events"] if event["content"] == body["note"])
        self.assertTrue(note["private"])
        self.assertEqual(note["author_id"], before["agent_id"])
        self.assertFalse(any(event["content"] == body["note"] for event in (await self.customer.get(self.path)).json()["events"]))

    async def test_reports_measure_new_queue_tags_and_observed_status_without_fake_history(self):
        admin = await self.extra_agent("Tag admin", role="admin")
        await admin.post("/api/admin/tags/group-a", headers=self.headers, json={"name": "support"})
        headers = await self.interaction_headers()
        await self.first.post(self.agent_path + "/claim", headers=headers)
        await self.first.put(self.agent_path + "/tags", headers=headers,
                             json={"tag": "support", "active": True})
        today = datetime.now().date()
        params = {"date_from": f"{today - timedelta(days=1)}T00:00:00Z", "date_to": f"{today + timedelta(days=1)}T00:00:00Z",
                  "timezone": "UTC", "brand": "group-a"}
        report = await self.first.get("/api/agent/reports", params=params)
        self.assertEqual(report.status_code, 200, report.text)
        data = report.json()
        self.assertEqual(data["tags"], [{"tag": "support", "visits": 1}])
        self.assertEqual(data["queue"]["completed"], 1)
        self.assertGreaterEqual(data["queue"]["wait_seconds"], 0)
        self.assertEqual(data["activity"][0]["assignments"], 1)
        self.assertTrue(data["status_history"])
        empty = (await self.first.get("/api/agent/reports",
            params={**params, "date_from": "2020-01-01T00:00:00Z", "date_to": "2020-01-02T00:00:00Z"})).json()
        self.assertEqual(empty["status_history"], [])
        self.assertIsNone(empty["queue"]["wait_seconds"])

    async def test_customer_typing_preview_is_owner_only_ephemeral_and_not_an_employee_turn(self):
        headers = await self.interaction_headers()
        await self.first.post(self.agent_path + "/claim", headers=headers)
        before = (await self.first.get(self.agent_path)).json()
        for text in ("Draf", "Draf terbaru <script>bukan HTML</script>"):
            response = await self.customer.post(
                self.path + "/typing", headers=headers, json={"active": True, "text": text})
            self.assertEqual(response.status_code, 200)
            detail = (await self.first.get(self.agent_path)).json()
            self.assertEqual(detail["typing"][0]["text"], text)
            self.assertEqual(detail["thread"]["events"], before["thread"]["events"])
            self.assertEqual(detail["updated_at"], before["updated_at"])
        other = (await self.second.get(self.agent_path)).json()
        self.assertTrue(all("text" not in person for person in other["typing"]))
        self.assertEqual((await self.first.post(self.agent_path + "/typing", headers=headers,
            json={"active": True, "text": "Draf agen tidak boleh dibagikan"})).status_code, 422)
        await self.first.post(self.agent_path + "/typing", headers=headers, json={"active": True})
        peer = (await self.customer.get(self.path)).json()["typing"]
        self.assertEqual(len(peer), 1)
        self.assertNotIn("text", peer[0])
        self.assertEqual((await self.customer.post(self.path + "/typing", headers=headers,
            json={"active": True, "text": "x" * 4001})).status_code, 422)
        await self.customer.post(self.path + "/typing", headers=headers, json={"active": False})
        self.assertEqual((await self.first.get(self.agent_path)).json()["typing"], [])

    async def interaction_headers(self):
        thread = (await self.customer.get(self.path)).json()["current_thread_id"]
        return {**self.headers, "X-Chat-Thread": thread}

    async def test_typing_preview_migrates_existing_status_only_table(self):
        from storage import Store
        headers = await self.interaction_headers()
        await self.customer.post(self.path + "/typing", headers=headers, json={"active": True})
        with self.app.state.store.connect() as db:
            row = tuple(db.execute(
                "SELECT thread_id,actor_id,chat_id,role,updated_at FROM chat_typing").fetchone())
            db.execute("DROP TABLE chat_typing")
            db.execute("CREATE TABLE chat_typing (thread_id TEXT,actor_id TEXT,chat_id TEXT,"
                       "role TEXT,updated_at REAL,PRIMARY KEY(thread_id,actor_id))")
            db.execute("INSERT INTO chat_typing VALUES (?,?,?,?,?)", row)
        Store(self.app.state.store.path)
        with self.app.state.store.connect() as db:
            migrated = db.execute("SELECT * FROM chat_typing").fetchone()
            self.assertEqual(migrated["actor_id"], row[1])
            self.assertEqual(migrated["text"], "")
        self.assertEqual((await self.customer.post(self.path + "/typing", headers=headers,
            json={"active": True, "text": "Draf setelah migrasi"})).status_code, 200)

    async def test_typing_is_scoped_expires_and_does_not_change_employee_events(self):
        headers = await self.interaction_headers()
        await self.first.post(self.agent_path + "/claim", headers=headers)
        before = (await self.first.get(self.agent_path)).json()
        self.assertEqual((await self.customer.post(
            self.path + "/typing", headers=headers, json={"active": True})).status_code, 200)
        detail = (await self.first.get(self.agent_path)).json()
        self.assertEqual(detail["typing"], [{"role": "customer", "name": "Pelanggan Uji"}])
        self.assertEqual(detail["thread"]["events"], before["thread"]["events"])
        self.assertEqual(detail["updated_at"], before["updated_at"])
        self.assertEqual((await self.customer.get(self.path)).json()["typing"], [])
        self.assertEqual((await self.second.post(
            self.agent_path + "/typing", headers=headers, json={"active": True})).status_code, 409)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE chat_typing SET updated_at=0")
        self.assertEqual((await self.first.get(self.agent_path)).json()["typing"], [])
        self.assertEqual((await self.customer.post(self.path + "/typing",
            headers={**headers, "X-Chat-Thread": str(uuid.uuid4())}, json={"active": True})).status_code, 409)

    async def test_read_receipts_are_monotonic_persistent_and_public_only(self):
        headers = await self.interaction_headers()
        await self.first.post(self.agent_path + "/claim", headers=headers)
        sent = [(await self.customer.post(self.path + "/messages", headers=headers,
                                         json={"text": text})).json()["event_id"] for text in ("Pertama", "Kedua")]
        self.assertEqual((await self.second.post(self.agent_path + "/read",
            headers=headers, json={"event_id": sent[1]})).status_code, 409)
        for event_id in reversed(sent):
            self.assertEqual((await self.first.post(self.agent_path + "/read",
                headers=headers, json={"event_id": event_id})).status_code, 200)
        detail = (await self.first.get(self.agent_path)).json()
        self.assertEqual(detail["read_state"], {"last_event_id": sent[1], "unread_count": 0})
        customer = (await self.customer.get(self.path)).json()
        self.assertTrue(all(event["read_by_other"] for event in customer["events"] if event["id"] in sent))
        note = (await self.first.post(self.agent_path + "/messages?private=true", headers=headers,
                                     json={"text": "Catatan rahasia sintetis"})).json()["event_id"]
        self.assertEqual((await self.customer.post(self.path + "/read",
            headers=headers, json={"event_id": note})).status_code, 422)
        self.assertEqual((await self.customer.post(self.path + "/read",
            headers=headers, json={"event_id": sent[1]})).status_code, 422)
        reply = (await self.first.post(self.agent_path + "/messages", headers=headers,
                                     json={"text": "Balasan sintetis"})).json()["event_id"]
        await self.customer.post(self.path + "/read", headers=headers, json={"event_id": reply})
        from storage import Store
        Store(self.app.state.store.path)
        restored = (await self.first.get(self.agent_path)).json()
        self.assertTrue(next(event for event in restored["events"] if event["id"] == reply)["read_by_other"])
        inbox = (await self.first.get("/api/agent/inbox")).json()
        self.assertEqual(inbox["items"][0]["unread_count"], 0)

    async def test_reactions_toggle_idempotently_without_leaking_private_notes(self):
        headers = await self.interaction_headers()
        await self.first.post(self.agent_path + "/claim", headers=headers)
        message = (await self.customer.post(self.path + "/messages", headers=headers,
                                           json={"text": "Uji reaksi"})).json()["event_id"]
        body = {"emoji": "👍", "active": True}
        for _ in range(2):
            self.assertEqual((await self.customer.put(self.path + "/reactions/" + message,
                                                      headers=headers, json=body)).status_code, 200)
        await self.first.put(self.agent_path + "/reactions/" + message, headers=headers, json=body)
        detail = (await self.customer.get(self.path)).json()
        self.assertEqual(next(event for event in detail["events"] if event["id"] == message)["reactions"],
                         [{"emoji": "👍", "count": 2, "mine": 1}])
        await self.customer.put(self.path + "/reactions/" + message, headers=headers,
                                json={**body, "active": False})
        detail = (await self.customer.get(self.path)).json()
        self.assertEqual(next(event for event in detail["events"] if event["id"] == message)["reactions"],
                         [{"emoji": "👍", "count": 1, "mine": 0}])
        note = (await self.first.post(self.agent_path + "/messages?private=true", headers=headers,
                                      json={"text": "Catatan privat"})).json()["event_id"]
        self.assertEqual((await self.customer.put(self.path + "/reactions/" + note,
                                                  headers=headers, json=body)).status_code, 404)
        self.assertEqual((await self.second.put(self.agent_path + "/reactions/" + message,
                                                headers=headers, json=body)).status_code, 409)
        self.assertEqual((await self.customer.put(self.path + "/reactions/" + message,
            headers=headers, json={"emoji": "<script>", "active": True})).status_code, 422)

    async def test_pdf_and_exact_ten_megabyte_image_are_safe_authenticated_attachments(self):
        headers = await self.interaction_headers()
        for content, mime in (
            (b"%PDF-1.7\nsynthetic\n%%EOF\n", "application/pdf"),
            (b"\x89PNG\r\n\x1a\n" + b"x" * (MAX_ATTACHMENT - 8), "image/png"),
        ):
            uploaded = await self.customer.post(self.path + "/files", headers=headers, content=content)
            self.assertEqual(uploaded.status_code, 200)
            event_id = uploaded.json()["event_id"]
            downloaded = await self.first.get(self.agent_path + "/files/" + event_id)
            self.assertEqual(downloaded.content, content)
            self.assertEqual(downloaded.headers["content-type"], mime)
            if mime == "application/pdf":
                self.assertEqual(downloaded.headers["content-disposition"], 'attachment; filename="document.pdf"')
                self.assertEqual(downloaded.headers["x-content-type-options"], "nosniff")
            self.assertEqual((await self.customer.get(self.path + "/files/" + event_id,
                headers={"Authorization": "Bearer invalid"})).status_code, 404)
        self.assertEqual((await self.customer.post(self.path + "/files",
            headers=headers, content=b"%PDF-1.7\nincomplete")).status_code, 415)

    async def test_customer_videos_keep_the_ten_megabyte_limit_and_authenticated_download(self):
        page = await self.first.get("/agent")
        self.assertIn("media-src 'self' blob:;", page.headers["content-security-policy"])
        headers = await self.interaction_headers()
        mp4 = b"\x00\x00\x00\x14ftypisom\x00\x00\x00\x00isom"
        mov = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  "
        webm = b"\x1a\x45\xdf\xa3\x87\x42\x82\x84webm"
        for content, mime in (
            (mp4 + b"x" * (MAX_ATTACHMENT - len(mp4)), "video/mp4"),
            (mov, "video/quicktime"),
            (webm, "video/webm"),
        ):
            with self.subTest(mime=mime):
                headers = {**headers, "Idempotency-Key": str(uuid.uuid4())}
                uploaded = await self.customer.post(self.path + "/files", headers=headers, content=content)
                self.assertEqual(uploaded.status_code, 200, uploaded.text)
                event_id = uploaded.json()["event_id"]
                retry = await self.customer.post(self.path + "/files", headers=headers, content=content)
                self.assertEqual(retry.json()["event_id"], event_id)
                downloaded = await self.first.get(self.agent_path + "/files/" + event_id)
                self.assertEqual(downloaded.headers["content-type"], mime)
                self.assertEqual(downloaded.content, content)
                snapshot = (await self.first.get(self.agent_path)).json()
                video = next(item for item in snapshot["events"] if item["id"] == event_id)
                self.assertEqual((video["content"], video["content_type"]), ("Video", mime))
                denied = await self.customer.get(self.path + "/files/" + event_id,
                    headers={"Authorization": "Bearer invalid"})
                self.assertEqual(denied.status_code, 404)
                headers = await self.interaction_headers()
        oversized = mp4 + b"x" * (MAX_ATTACHMENT + 1 - len(mp4))
        self.assertEqual((await self.customer.post(self.path + "/files",
            headers=headers, content=oversized)).status_code, 413)
        for invalid in (b"not a video", b"\x00\x00\xff\xffftypisom", b"\x1a\x45\xdf\xa3matroska"):
            self.assertEqual((await self.customer.post(self.path + "/files",
                headers={**headers, "Content-Type": "video/mp4"}, content=invalid)).status_code, 415)
        self.assertEqual((await self.first.post(self.agent_path + "/files",
            headers=headers, content=mp4)).status_code, 415)

    async def test_video_ranges_and_head_preserve_bytes_and_validate_bounds(self):
        content = b"\x00\x00\x00\x14ftypisom\x00\x00\x00\x00isom" + bytes(range(256)) * 300
        uploaded = await self.customer.post(self.path + "/files",
            headers=await self.interaction_headers(), content=content)
        event_id = uploaded.json()["event_id"]
        for path, client in ((self.agent_path, self.first), (self.path, self.customer)):
            endpoint = path + "/files/" + event_id
            for value, start, end in (("bytes=0-65535", 0, 65535), ("bytes=65536-", 65536, len(content) - 1),
                                      ("bytes=4096-4096", 4096, 4096), ("bytes=-999999", 0, len(content) - 1),
                                      ("bytes=-16", len(content) - 16, len(content) - 1),
                                      ("bytes=3-999999", 3, len(content) - 1)):
                with self.subTest(path=path, range=value):
                    response = await client.get(endpoint, headers={"Range": value})
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.content, content[start:end + 1])
                    self.assertEqual(response.headers["content-range"], f"bytes {start}-{end}/{len(content)}")
                    self.assertEqual(response.headers["content-length"], str(end - start + 1))
                    self.assertEqual(response.headers["accept-ranges"], "bytes")
                    self.assertEqual(response.headers["content-type"], "video/mp4")
                    self.assertEqual(response.headers["cache-control"], "no-store")
            for value in ("bytes=999999-", "bytes=4-2", "bytes=-0", "bytes=-", "bytes=nope",
                          "bytes=0-1,4-5", "bytes=" + "9" * 5000 + "-"):
                with self.subTest(path=path, range=value[:40]):
                    response = await client.get(endpoint, headers={"Range": value})
                    self.assertEqual(response.status_code, 416)
                    self.assertEqual(response.headers["content-range"], f"bytes */{len(content)}")
                    self.assertTrue(response.json()["detail"])
            response = await client.get(endpoint, headers=[("Range", "bytes=0-1"), ("Range", "bytes=4-5")])
            self.assertEqual(response.status_code, 416)
            for headers in ({}, {"Range": "items=0-1"}, {"Range": "bytes=0-1", "If-Range": '"stale"'}):
                response = await client.get(endpoint, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, content)
            response = await client.head(endpoint, headers={"Range": "bytes=0-1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"")
            self.assertEqual(response.headers["content-length"], str(len(content)))
            self.assertEqual(response.headers["accept-ranges"], "bytes")
            self.assertNotIn("content-range", response.headers)

    async def test_video_ranges_require_current_session_and_matching_chat_group_and_event(self):
        content = b"\x00\x00\x00\x14ftypisom\x00\x00\x00\x00isom" + b"synthetic-video"
        uploaded = await self.customer.post(self.path + "/files",
            headers=await self.interaction_headers(), content=content)
        event_id = uploaded.json()["event_id"]
        endpoint = self.agent_path + "/files/" + event_id
        outsider = await self.extra_agent("Video Outside Group", groups=["group-b"])
        for method in ("GET", "HEAD"):
            self.assertEqual((await outsider.request(method, endpoint, headers={"Range": "bytes=0-1"})).status_code, 404)
            self.assertEqual((await self.customer.request(method, self.path + "/files/" + event_id,
                headers={"Range": "bytes=0-1", "Authorization": "Bearer invalid"})).status_code, 404)
        other_path, _ = await self.extra_chat()
        self.assertEqual((await self.first.get(other_path + "/files/" + event_id,
            headers={"Range": "bytes=0-1"})).status_code, 404)
        await self.first.post("/api/agent/logout", headers=self.headers)
        for method in ("GET", "HEAD"):
            self.assertEqual((await self.first.request(method, endpoint, headers={"Range": "bytes=0-1"})).status_code, 401)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE events SET private=1 WHERE id=?", (event_id,))
        self.assertEqual((await self.second.get(endpoint, headers={"Range": "bytes=0-1"})).status_code, 404)

    async def stream_response(self, role="customer"):
        endpoint = next(route.endpoint for route in self.app.routes if route.path ==
                        ("/api/agent/stream" if role == "agent" else "/api/customer/chats/{chat_id}/stream"))
        headers = ([(b"cookie", ("agent_session=" + self.first.cookies["agent_session"]).encode())]
                   if role == "agent" else [(b"authorization", self.customer.headers["Authorization"].encode())])
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        request = Request({"type": "http", "method": "GET", "path": "/stream", "headers": headers,
                           "client": ("127.0.0.1", 1), "query_string": b""}, receive)
        return endpoint(request, None if role == "agent" else self.path.rsplit("/", 1)[-1])

    async def test_realtime_is_scoped_push_and_session_revocation_ends_stream(self):
        response = await self.stream_response()
        iterator = response.body_iterator
        self.assertEqual(await anext(iterator), "event: ready\ndata: {}\n\n")
        waiting = asyncio.create_task(anext(iterator))
        try:
            await self.extra_chat("group-b")
            await asyncio.sleep(.6)
            self.assertFalse(waiting.done(), "Chat grup lain tidak boleh memicu stream pelanggan")
            await self.customer.post(self.path + "/messages", headers=self.headers, json={"text": "Uji push"})
            pushed = await asyncio.wait_for(waiting, 2)
            prefix = "event: changed\ndata: "
            self.assertTrue(pushed.startswith(prefix) and pushed.endswith("\n\n"))
            self.assertNotIn("\n", pushed[len(prefix):-2], "Snapshot SSE harus satu baris data")
            snapshot = json.loads(pushed[len(prefix):])["chat"]
            self.assertEqual(snapshot, (await self.customer.get(self.path, headers=self.headers)).json(),
                             "Snapshot stream harus sama dengan GET sehingga browser tidak perlu mengambil ulang")
            self.assertIn("Uji push", json.dumps(snapshot["events"]))
            with patch("app.STREAM_SNAPSHOT_LIMIT", 10):
                waiting = asyncio.create_task(anext(iterator))
                await self.customer.post(self.path + "/messages", headers=self.headers, json={"text": "Besar"})
                self.assertEqual(await asyncio.wait_for(waiting, 2), "event: changed\ndata: {}\n\n",
                                 "Snapshot melebihi buffer klien harus kembali ke sinyal tanpa isi")
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
            await iterator.aclose()
        response = await self.stream_response("agent")
        iterator = response.body_iterator
        await anext(iterator)
        await self.first.post("/api/agent/logout", headers=self.headers)
        try:
            self.assertIn("event: denied", await asyncio.wait_for(anext(iterator), 2))
        finally:
            await iterator.aclose()

    async def test_realtime_database_polling_does_not_run_on_the_api_event_loop(self):
        response = await self.stream_response()
        iterator = response.body_iterator
        await anext(iterator)
        loop_thread = threading.get_ident()
        def disconnected_account():
            self.assertNotEqual(threading.get_ident(), loop_thread,
                                "Database polling must not block other API requests")
            from fastapi import HTTPException
            raise HTTPException(401, "Sesi uji dicabut")
        try:
            with patch.object(self.app.state.store, "connect", side_effect=disconnected_account):
                self.assertIn("event: denied", await asyncio.wait_for(anext(iterator), 2))
        finally:
            await iterator.aclose()

    async def test_roster_import_preserves_accounts_and_scopes_photos(self):
        store = self.app.state.store
        existing = (await self.first.get("/api/agent/me")).json()["id"]
        photo = b"\x89PNG\r\n\x1a\nsynthetic-photo"
        roster = [
            {"source_id": "a" * 64, "name": "Agen A", "existing_id": existing,
             "groups": ["group-a"], "photo": photo},
            {"source_id": "b" * 64, "name": "Agen Baru", "groups": ["group-b"], "photo": photo},
        ]
        store.import_roster(roster)
        store.import_roster(roster)
        with store.connect() as db:
            agents = db.execute("SELECT id,role,accepting FROM agents WHERE name='Agen Baru'").fetchall()
            self.assertEqual(len(agents), 1)
            new_id = agents[0]["id"]
            self.assertEqual((agents[0]["role"], agents[0]["accepting"]), ("agent", 0))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_roster_sources").fetchone()[0], 2)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 200)
        self.assertTrue((await self.first.get("/api/agent/me")).json()["has_photo"])
        self.assertEqual((await self.first.get(f"/api/agent/agents/{existing}/photo")).content, photo)
        self.assertEqual((await self.first.get(f"/api/agent/agents/{new_id}/photo")).status_code, 404)
        self.assertEqual((await self.customer.get(f"/api/agent/agents/{existing}/photo")).status_code, 401)
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        self.assertTrue((await self.customer.get(self.path)).json()["agent_has_photo"])
        url = f"{self.path}/agent-photo/{existing}"
        self.assertEqual((await self.customer.get(url)).content, photo)
        self.assertEqual((await self.customer.get(url, headers={"Authorization": "Bearer wrong"})).status_code, 404)
        self.assertEqual((await self.customer.get(f"{self.path}/agent-photo/{new_id}")).status_code, 404)

    async def test_invalid_roster_import_is_atomic(self):
        store = self.app.state.store
        roster = [
            {"source_id": "c" * 64, "name": "Agen Valid", "groups": ["group-a"],
             "photo": b"\x89PNG\r\n\x1a\nsynthetic"},
            {"source_id": "d" * 64, "name": "Agen Invalid", "groups": ["missing"],
             "photo": b"\x89PNG\r\n\x1a\nsynthetic"},
        ]
        with self.assertRaises(ValueError):
            store.import_roster(roster)
        with store.connect() as db:
            self.assertIsNone(db.execute("SELECT id FROM agents WHERE name='Agen Valid'").fetchone())
        roster[1]["groups"] = ["group-a"]
        roster[1]["photo"] = b"not an image"
        with self.assertRaises(ValueError):
            store.import_roster(roster)

    async def test_password_reset_revokes_a_concurrent_login_using_the_old_password(self):
        import storage
        store = self.app.state.store
        agent_id = (await self.first.get("/api/agent/me")).json()["id"]
        login_hashing, release_login = threading.Event(), threading.Event()
        original_hash = storage.password_hash

        def delayed_hash(password, salt):
            if password == "password-ujian-a":
                login_hashing.set()
                if not release_login.wait(5):
                    raise TimeoutError("Login test was not released")
            return original_hash(password, salt)

        with patch("storage.password_hash", side_effect=delayed_hash), ThreadPoolExecutor(max_workers=2) as pool:
            login = pool.submit(store.login, "Agen A", "password-ujian-a")
            try:
                self.assertTrue(login_hashing.wait(5))
                reset = pool.submit(store.reset_agent_password, agent_id, "password-baru-untuk-uji")
                reset.result(timeout=5)
            finally:
                release_login.set()
            token = login.result(timeout=5)
        self.assertIsNone(token)
        self.assertIsNotNone(store.login("Agen A", "password-baru-untuk-uji"))

    async def test_operator_password_recovery_clears_sessions_and_login_block(self):
        store = self.app.state.store
        token = store.login("Agen A", "password-ujian-a")
        for _ in range(5):
            store.login("Agen A", "tebakan-yang-salah")
        store.recover_agent_password("agen a", "password-pulih-baru")
        self.assertIsNone(store.agent(token))
        self.assertIsNotNone(store.login("Agen A", "password-pulih-baru"))
        with self.assertRaises(LookupError):
            store.recover_agent_password("tidak-ada", "password-pulih-baru")

    async def test_agent_changes_own_password_and_drops_other_sessions_only(self):
        other = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
                                  base_url="http://127.0.0.1:8890")
        self.addAsyncCleanup(other.aclose)
        credentials = {"name": "Agen A", "password": "password-ujian-a"}
        for client in (self.first, other):
            self.assertEqual((await client.post("/api/agent/login", headers=self.headers,
                                                json=credentials)).status_code, 200)

        async def change(current, new):
            return await self.first.put("/api/agent/password", headers=self.headers,
                                        json={"current_password": current, "password": new})

        self.assertEqual((await change("salah", "password-baru-aman")).status_code, 403)
        self.assertEqual((await change("password-ujian-a", "pendek")).status_code, 422)
        self.assertEqual((await change("password-ujian-a", "password-ujian-a")).status_code, 422)
        self.assertEqual((await other.get("/api/agent/me")).status_code, 200)
        self.assertEqual((await change("password-ujian-a", "password-baru-aman")).status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 200)
        self.assertEqual((await other.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await other.post("/api/agent/login", headers=self.headers,
                                           json=credentials)).status_code, 401)
        self.assertEqual((await other.post("/api/agent/login", headers=self.headers, json={
            **credentials, "password": "password-baru-aman"})).status_code, 200)
        for _ in range(5):
            await change("salah", "password-lain-aman")
        self.assertEqual((await change("password-baru-aman", "password-lain-aman")).status_code, 429)

    async def test_admin_resets_agent_password_but_not_self_or_bot(self):
        admin = await self.extra_agent("Admin Reset", role="admin")
        bot = await self.extra_agent("Bot Reset", role="bot", groups=["group-a"])
        agent_id = (await self.first.get("/api/agent/me")).json()["id"]
        admin_id = (await admin.get("/api/agent/me")).json()["id"]
        bot_id = (await bot.get("/api/agent/me")).json()["id"]
        endpoint = f"/api/admin/agents/{agent_id}/password"
        password = {"password": "password-uji-baru-aman"}
        self.assertEqual((await self.second.put(endpoint, headers=self.headers, json=password)).status_code, 403)
        for target in (admin_id, bot_id):
            self.assertEqual((await admin.put(f"/api/admin/agents/{target}/password",
                                              headers=self.headers, json=password)).status_code, 403)
        self.assertEqual((await admin.put("/api/admin/agents/missing/password",
                                          headers=self.headers, json=password)).status_code, 404)
        self.assertEqual((await admin.put(endpoint, headers=self.headers,
                                          json={"password": "short"})).status_code, 422)
        self.assertEqual((await self.first.post("/api/agent/routing", headers=self.headers,
                                                json={"accepting": True})).status_code, 200)
        self.assertEqual((await admin.put(endpoint, headers=self.headers, json=password)).status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await self.first.post("/api/agent/login", headers=self.headers,
                         json={"name": "Agen A", "password": "password-ujian-a"})).status_code, 401)
        self.assertEqual((await self.first.post("/api/agent/login", headers=self.headers,
                         json={"name": "Agen A", **password})).status_code, 200)
        self.assertFalse((await self.first.get("/api/agent/me")).json()["accepting"])
        self.assertEqual((await admin.get("/api/agent/me")).status_code, 200)

    async def test_admin_resets_another_admin_without_changing_role_or_own_session(self):
        actor = await self.extra_agent("Admin Password Actor", role="admin")
        target = await self.extra_agent("Admin Password Target", role="admin")
        actor_id = (await actor.get("/api/agent/me")).json()["id"]
        target_id = (await target.get("/api/agent/me")).json()["id"]
        agent_id = (await self.first.get("/api/agent/me")).json()["id"]
        endpoint = f"/api/admin/agents/{target_id}/password"
        password = {"password": "password-admin-baru-aman"}
        store = self.app.state.store
        for actor_id_invalid in (None, agent_id, target_id):
            with self.assertRaises(PermissionError):
                store.reset_agent_password(target_id, password["password"], actor_id=actor_id_invalid)
        self.assertEqual((await self.first.put(endpoint, headers=self.headers, json=password)).status_code, 403)
        await target.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        response = await actor.put(endpoint, headers=self.headers, json=password)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await target.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await target.post("/api/agent/login", headers=self.headers,
            json={"name": "Admin Password Target", "password": "password-ujian-extra"})).status_code, 401)
        response = await target.post("/api/agent/login", headers=self.headers,
                                    json={"name": "Admin Password Target", **password})
        self.assertEqual(response.status_code, 200, response.text)
        identity = (await target.get("/api/agent/me")).json()
        self.assertEqual(identity["role"], "admin")
        self.assertFalse(identity["accepting"])
        self.assertEqual((await actor.get("/api/agent/me")).status_code, 200)
        self.assertEqual((await actor.put(f"/api/admin/agents/{actor_id}/password",
                                         headers=self.headers, json=password)).status_code, 403)

    async def test_admin_ai_password_reset_revokes_browser_but_preserves_machine_and_routing(self):
        actor = await self.extra_agent("Admin AI Password Actor", role="admin")
        target = await self.extra_agent("Admin AI Password Target", role="admin", groups=["group-a"])
        target_id = (await target.get("/api/agent/me")).json()["id"]
        store = self.app.state.store
        store.set_ai_identity("Admin AI Password Target", True)
        grant = store.issue_machine_token("Admin AI Password Target", groups=["group-a"],
            label="Account security integration", scopes=["chats:read", "presence:write"])
        machine_headers = {**self.headers, "Authorization": "Bearer " + grant["token"]}
        response = await self.customer.post("/api/machine/presence", headers=machine_headers,
            json={"worker_id": str(uuid.uuid4()), "accepting": True})
        self.assertEqual(response.status_code, 200, response.text)
        endpoint = f"/api/admin/agents/{target_id}/password"
        password = {"password": "password-ai-admin-baru"}
        self.assertEqual((await self.customer.put(endpoint, headers=machine_headers,
                                                  json=password)).status_code, 403)
        response = await actor.put(endpoint, headers=self.headers, json=password)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ai_session_preserved"])
        self.assertEqual((await target.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await self.customer.get("/api/machine/me", headers=machine_headers)).status_code, 200)
        with store.connect() as db:
            account = db.execute("SELECT role,ai_identity,accepting FROM agents WHERE id=?",
                                 (target_id,)).fetchone()
            self.assertEqual(tuple(account), ("admin", 1, 1))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_presence WHERE agent_id=?",
                                       (target_id,)).fetchone()[0], 1)
        detail = (await self.customer.get(self.path)).json()
        self.assertEqual(detail["agent_id"], target_id)
        self.assertEqual((await target.post("/api/agent/login", headers=self.headers,
            json={"name": "Admin AI Password Target", **password})).status_code, 200)

    async def test_ai_browser_logout_preserves_acc_and_manual_off_across_login(self):
        target = await self.extra_agent("Admin AI Logout", role="admin", groups=["group-a"])
        store = self.app.state.store
        store.set_ai_identity("Admin AI Logout", True)
        grant = store.issue_machine_token("Admin AI Logout", groups=["group-a"],
            label="Logout integration", scopes=["chats:read", "presence:write"])
        machine_headers = {**self.headers, "Authorization": "Bearer " + grant["token"]}
        self.assertEqual((await self.customer.post("/api/machine/presence", headers=machine_headers,
            json={"worker_id": str(uuid.uuid4()), "accepting": True})).status_code, 200)
        for accepting in (True, False):
            with self.subTest(accepting=accepting):
                response = await target.post("/api/agent/routing", headers=self.headers,
                                             json={"accepting": accepting})
                self.assertEqual(response.status_code, 200)
                self.assertEqual((await target.post("/api/agent/logout", headers=self.headers)).status_code, 200)
                self.assertEqual((await target.get("/api/agent/me")).status_code, 401)
                self.assertEqual((await self.customer.get("/api/machine/me", headers=machine_headers)).status_code, 200)
                with store.connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM machine_presence WHERE agent_id=?",
                                                (grant["agent_id"],)).fetchone()[0], 1)
                response = await target.post("/api/agent/login", headers=self.headers,
                    json={"name": "Admin AI Logout", "password": "password-ujian-extra"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(bool((await target.get("/api/agent/me")).json()["accepting"]), accepting)

    async def test_admin_changes_human_roles_and_revokes_target_sessions(self):
        admin = await self.extra_agent("Admin Role", role="admin")
        bot = await self.extra_agent("Bot Role", role="bot", groups=["group-a"])
        agent_id = (await self.first.get("/api/agent/me")).json()["id"]
        admin_id = (await admin.get("/api/agent/me")).json()["id"]
        bot_id = (await bot.get("/api/agent/me")).json()["id"]
        endpoint = f"/api/admin/agents/{agent_id}/role"
        self.assertEqual((await self.second.put(endpoint, headers=self.headers, json={"role": "admin"})).status_code, 403)
        self.assertEqual((await admin.put(f"/api/admin/agents/{bot_id}/role",
                                          headers=self.headers, json={"role": "admin"})).status_code, 403)
        self.assertEqual((await admin.put("/api/admin/agents/missing/role",
                                          headers=self.headers, json={"role": "admin"})).status_code, 404)
        self.assertEqual((await admin.put(endpoint, headers=self.headers, json={"role": "bot"})).status_code, 422)
        self.assertEqual((await admin.put(f"/api/admin/agents/{admin_id}/role",
                                          headers=self.headers, json={"role": "agent"})).status_code, 422)
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        self.assertEqual((await admin.put(endpoint, headers=self.headers, json={"role": "admin"})).status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await self.first.post("/api/agent/login", headers=self.headers,
                         json={"name": "Agen A", "password": "password-ujian-a"})).status_code, 200)
        identity = (await self.first.get("/api/agent/me")).json()
        self.assertEqual(identity["role"], "admin")
        self.assertFalse(identity["accepting"])
        self.assertEqual((await self.first.get("/api/admin/config")).status_code, 200)
        self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], agent_id)
        self.assertEqual((await admin.put(endpoint, headers=self.headers, json={"role": "agent"})).status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 401)
        await self.first.post("/api/agent/login", headers=self.headers,
                              json={"name": "Agen A", "password": "password-ujian-a"})
        self.assertEqual((await self.first.get("/api/agent/me")).json()["role"], "agent")
        self.assertEqual((await self.first.get("/api/admin/config")).status_code, 403)

    async def test_role_change_invalidates_inflight_login_and_rechecks_admin_session(self):
        import storage
        admin = await self.extra_agent("Admin Race", role="admin")
        store = self.app.state.store
        agent_id = (await self.first.get("/api/agent/me")).json()["id"]
        login_hashing, release_login = threading.Event(), threading.Event()
        original_hash = storage.password_hash

        def delayed_hash(password, salt):
            if password == "password-ujian-a":
                login_hashing.set()
                if not release_login.wait(5):
                    raise TimeoutError("Login test was not released")
            return original_hash(password, salt)

        with patch("storage.password_hash", side_effect=delayed_hash), ThreadPoolExecutor() as pool:
            login = pool.submit(store.login, "Agen A", "password-ujian-a")
            try:
                self.assertTrue(login_hashing.wait(5))
                store.change_agent_role(admin.cookies["agent_session"], agent_id, "admin")
                store.change_agent_role(admin.cookies["agent_session"], agent_id, "agent")
            finally:
                release_login.set()
            self.assertIsNone(login.result(timeout=5))
        store.change_agent_role(admin.cookies["agent_session"], agent_id, "admin")
        store.configure_agent("Agen A", role=None, groups=["group-a"], chat_limit=5)
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT role FROM agents WHERE id=?", (agent_id,)).fetchone()[0], "admin")
        with self.assertRaises(PermissionError):
            store.change_agent_role(self.second.cookies["agent_session"], agent_id, "agent")

    async def test_role_demotion_requires_group_and_preserves_last_admin(self):
        admin = await self.extra_agent("Admin Role", role="admin")
        admin_id = (await admin.get("/api/agent/me")).json()["id"]
        url = f"/api/admin/agents/{admin_id}/role"
        self.assertEqual((await admin.put(url, headers=self.headers, json={"role": "agent"})).status_code, 422)
        other = await self.extra_agent("Other Admin", role="admin", groups=["group-a"])
        self.assertEqual((await admin.put(url, headers=self.headers, json={"role": "agent"})).status_code, 422)
        other_id = (await other.get("/api/agent/me")).json()["id"]
        self.assertEqual((await admin.put(f"/api/admin/agents/{other_id}/role",
                                          headers=self.headers, json={"role": "agent"})).status_code, 200)
        self.assertEqual((await other.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await admin.put(url, headers=self.headers, json={"role": "agent"})).status_code, 422)

    async def test_admin_profile_changes_display_and_photo_without_changing_login_or_ai(self):
        actor = await self.extra_agent("Profile Admin", role="admin")
        target_id = (await self.first.get("/api/agent/me")).json()["id"]
        store = self.app.state.store
        store.set_ai_identity("Agen A", True)
        grant = store.issue_machine_token("Agen A", groups=["group-a"], label="Profile test")
        endpoint = f"/api/admin/agents/{target_id}/profile"
        photo = base64.b64encode(b"\x89PNG\r\n\x1a\nsynthetic-photo").decode()
        body = {"display_name": "Nama Tampilan", "photo": photo}
        self.assertEqual((await self.second.put(endpoint, headers=self.headers, json=body)).status_code, 403)
        response = await actor.put(endpoint, headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        identity = (await self.first.get("/api/agent/me")).json()
        self.assertEqual(identity["name"], "Nama Tampilan")
        self.assertEqual(identity["login_name"], "Agen A")
        self.assertTrue(identity["has_photo"])
        self.assertEqual(store.machine(grant["token"])["name"], "Agen A")
        self.assertIsNotNone(store.login("Agen A", "password-ujian-a"))
        self.assertIsNone(store.login("Nama Tampilan", "password-ujian-a"))
        for invalid in ({**body, "photo": "not-base64"}, {**body, "photo": base64.b64encode(b"<svg/>").decode()},
                        {**body, "remove_photo": True}, {**body, "name": "Changed Login"}):
            self.assertEqual((await actor.put(endpoint, headers=self.headers, json=invalid)).status_code, 422)
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        self.assertEqual((await self.customer.get(self.path)).json()["agent_name"], "Nama Tampilan")
        response = await actor.put(endpoint, headers=self.headers,
                                   json={"display_name": "Nama Baru", "remove_photo": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((await self.first.get("/api/agent/me")).json()["has_photo"])

    async def test_suspend_transfers_to_least_loaded_eligible_agents_and_revokes_ai(self):
        actor = await self.extra_agent("Suspend Admin", role="admin")
        target = await self.extra_agent("Suspend AI", role="admin", groups=["group-a"])
        store = self.app.state.store
        target_id = (await target.get("/api/agent/me")).json()["id"]
        store.set_ai_identity("Suspend AI", True)
        grant = store.issue_machine_token("Suspend AI", groups=["group-a"], label="Suspend test",
                                          scopes=["chats:read", "presence:write"])
        machine_headers = {**self.headers, "Authorization": "Bearer " + grant["token"]}
        await target.post(self.agent_path + "/claim", headers=self.headers)
        second_path, _ = await self.extra_chat()
        await target.post(second_path + "/claim", headers=self.headers)
        load_path, _ = await self.extra_chat()
        await self.second.post(load_path + "/claim", headers=self.headers)
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        full = await self.extra_agent("Full Receiver", groups=["group-a"], chat_limit=1)
        full_path, _ = await self.extra_chat()
        response = await full.post(full_path + "/claim", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        await full.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        await self.second.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        store.set_ai_identity("Agen B", True)
        receiver_grant = store.issue_machine_token("Agen B", groups=["group-a"], label="Loaded AI",
                                                   scopes=["chats:read", "presence:write"])
        await self.customer.post("/api/machine/presence",
            headers={**self.headers, "Authorization": "Bearer " + receiver_grant["token"]},
            json={"worker_id": str(uuid.uuid4()), "accepting": True})
        wrong = await self.extra_agent("Wrong Group", groups=["group-b"])
        await wrong.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        offline = await self.extra_agent("Offline Receiver", groups=["group-a"])
        offline_id = (await offline.get("/api/agent/me")).json()["id"]
        with store.connect() as db:
            db.execute("UPDATE sessions SET last_seen=0 WHERE agent_id=?", (offline_id,))
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (offline_id,))
        await self.customer.post("/api/machine/presence", headers=machine_headers,
            json={"worker_id": str(uuid.uuid4()), "accepting": True})
        response = await actor.put(f"/api/admin/agents/{target_id}/suspension",
                                   headers=self.headers, json={"suspended": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["transferred"], 2)
        self.assertEqual(response.json()["queued"], 0)
        with store.connect() as db:
            owners = [db.execute("SELECT agent_id FROM chats WHERE id=?", (path.rsplit("/", 1)[-1],)).fetchone()[0]
                      for path in (self.agent_path, second_path)]
            self.assertEqual(owners, [first_id, second_id])
        self.assertEqual((await target.get("/api/agent/me")).status_code, 401)
        self.assertIsNone(store.machine(grant["token"]))
        with self.assertRaises(ValueError):
            store.issue_machine_token("Suspend AI", groups=["group-a"], label="Must stay suspended")
        self.assertEqual((await target.post("/api/agent/login", headers=self.headers,
            json={"name": "Suspend AI", "password": "password-ujian-extra"})).status_code, 401)
        response = await actor.put(f"/api/admin/agents/{target_id}/suspension",
                                   headers=self.headers, json={"suspended": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(store.machine(grant["token"]))
        self.assertEqual((await target.post("/api/agent/login", headers=self.headers,
            json={"name": "Suspend AI", "password": "password-ujian-extra"})).status_code, 200)
        self.assertFalse((await target.get("/api/agent/me")).json()["accepting"])

    async def test_suspend_queues_when_unavailable_and_rejects_self_or_unprivileged_actor(self):
        actor = await self.extra_agent("Suspend Queue Admin", role="admin")
        actor_id = (await actor.get("/api/agent/me")).json()["id"]
        target_id = (await self.first.get("/api/agent/me")).json()["id"]
        endpoint = f"/api/admin/agents/{target_id}/suspension"
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        self.assertEqual((await self.second.put(endpoint, headers=self.headers,
                                               json={"suspended": True})).status_code, 403)
        self.assertEqual((await actor.put(f"/api/admin/agents/{actor_id}/suspension",
                                          headers=self.headers, json={"suspended": True})).status_code, 403)
        response = await actor.put(endpoint, headers=self.headers, json={"suspended": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["queued"], 1)
        detail = (await self.customer.get(self.path)).json()
        self.assertEqual(detail["status"], "queued")
        self.assertIsNone(detail["agent_id"])
        self.assertTrue(any("suspend" in item["content"].lower() for item in detail["events"]))

    async def test_suspended_handoff_stays_in_human_queue_instead_of_returning_to_ai(self):
        actor = await self.extra_agent("Handoff Suspend Admin", role="admin")
        target_id = (await self.first.get("/api/agent/me")).json()["id"]
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        store = self.app.state.store
        with store.connect() as db:
            chat = db.execute("SELECT current_thread_id FROM chats WHERE id=?",
                              (self.agent_path.rsplit("/", 1)[-1],)).fetchone()
            event_id = db.execute("SELECT id FROM events WHERE thread_id=? LIMIT 1", (chat[0],)).fetchone()[0]
            db.execute("INSERT INTO handoff_waits VALUES (?,?,?)", (chat[0], target_id, event_id))
        store.create_agent("AI Queue", "password-ai-queue", role="bot", groups=["group-a"])
        grant = store.issue_machine_token("AI Queue", groups=["group-a"], label="Queue",
                                          scopes=["chats:read", "presence:write"])
        await self.customer.post("/api/machine/presence",
            headers={**self.headers, "Authorization": "Bearer " + grant["token"]},
            json={"worker_id": str(uuid.uuid4()), "accepting": True})
        response = await actor.put(f"/api/admin/agents/{target_id}/suspension",
                                   headers=self.headers, json={"suspended": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["queued"], 1)
        self.assertEqual((await self.customer.get(self.path)).json()["status"], "queued")
        await self.second.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        self.assertEqual((await self.customer.get(self.path)).json()["agent_id"], second_id)

    async def test_suspended_admin_does_not_count_toward_last_active_admin_guard(self):
        actor = await self.extra_agent("Last Active Admin", role="admin")
        other = await self.extra_agent("Suspended Admin", role="admin")
        actor_id = (await actor.get("/api/agent/me")).json()["id"]
        other_id = (await other.get("/api/agent/me")).json()["id"]
        endpoint = f"/api/admin/agents/{other_id}/suspension"
        self.assertEqual((await actor.put(endpoint, headers=self.headers, json={"suspended": True})).status_code, 200)
        self.assertEqual((await actor.put(f"/api/admin/agents/{actor_id}/role",
            headers=self.headers, json={"role": "agent"})).status_code, 422)
        self.assertEqual((await other.get("/api/admin/config")).status_code, 401)
        self.assertEqual((await actor.put(endpoint, headers=self.headers, json={"suspended": True})).status_code, 422)

    async def test_admin_sets_human_chat_status_or_logs_out_without_touching_ai(self):
        actor = await self.extra_agent("Status Admin", role="admin")
        target_id = (await self.first.get("/api/agent/me")).json()["id"]
        endpoint = f"/api/admin/agents/{target_id}/status"
        self.assertEqual((await self.second.put(endpoint, headers=self.headers,
                                               json={"status": "accepting"})).status_code, 403)
        self.assertEqual((await actor.put(endpoint, headers=self.headers, json={"status": "away"})).status_code, 422)
        response = await actor.put(endpoint, headers=self.headers, json={"status": "accepting"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue((await self.first.get("/api/agent/me")).json()["accepting"])
        self.assertEqual((await self.customer.get(self.path)).json()["agent_id"], target_id)
        response = await actor.put(endpoint, headers=self.headers, json={"status": "not_accepting"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((await self.first.get("/api/agent/me")).json()["accepting"])
        response = await actor.put(endpoint, headers=self.headers, json={"status": "logged_out"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 401)
        self.assertEqual((await self.customer.get(self.path)).json()["agent_id"], target_id)
        self.assertEqual((await actor.put(endpoint, headers=self.headers,
                                          json={"status": "accepting"})).status_code, 409)
        self.assertEqual((await actor.get("/api/agent/me")).status_code, 200)
        store = self.app.state.store
        store.set_ai_identity("Agen B", True)
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        self.assertEqual((await actor.put(f"/api/admin/agents/{second_id}/status", headers=self.headers,
                                          json={"status": "logged_out"})).status_code, 403)
        self.assertEqual((await self.second.get("/api/agent/me")).status_code, 200)

    async def extra_agent(self, name, *, groups=(), role="agent", chat_limit=20):
        self.app.state.store.create_agent(name, "password-ujian-extra", groups=groups,
                                         role=role, chat_limit=chat_limit)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890")
        self.addAsyncCleanup(client.aclose)
        response = await client.post("/api/agent/login", headers=self.headers,
                                     json={"name": name, "password": "password-ujian-extra"})
        self.assertEqual(response.status_code, 200)
        return client

    async def extra_chat(self, brand="group-a"):
        response = await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "brand": brand, "name": "Pelanggan Sintetis", "login_id": "test-extra",
            "category": "Pertanyaan umum"})
        self.assertEqual(response.status_code, 200)
        identity = response.json()
        return "/api/agent/chats/" + identity["chat_id"], identity

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = create_app(Path(self.directory.name) / "chat.sqlite3")
        configure_test_widgets(self.app.state.store)
        self.app.state.store.create_agent("Agen A", "password-ujian-a", groups=["group-a"])
        self.app.state.store.create_agent("Agen B", "password-ujian-b", groups=["group-a"])
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234))
        self.customer = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8890")
        self.first = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8890")
        self.second = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8890")
        self.addAsyncCleanup(self.customer.aclose)
        self.addAsyncCleanup(self.first.aclose)
        self.addAsyncCleanup(self.second.aclose)
        self.headers = {"X-Requested-With": "chat-platform"}
        async def key_for_delivery(request):
            if request.method == "POST" and request.url.path.endswith(("/messages", "/files")):
                request.headers.setdefault("Idempotency-Key", str(uuid.uuid4()))
        for client in (self.customer, self.first, self.second):
            client.event_hooks["request"] = [key_for_delivery]
        response = await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "brand": "group-a", "name": "Pelanggan Uji", "login_id": "test1", "category": "Pertanyaan umum"})
        self.assertEqual(response.status_code, 200)
        identity = response.json()
        self.path = "/api/customer/chats/" + identity["chat_id"]
        self.agent_path = "/api/agent/chats/" + identity["chat_id"]
        self.customer.headers["Authorization"] = "Bearer " + identity["token"]
        for client, name, password in ((self.first, "Agen A", "password-ujian-a"),
                                       (self.second, "Agen B", "password-ujian-b")):
            response = await client.post("/api/agent/login", headers=self.headers,
                                         json={"name": name, "password": password})
            self.assertEqual(response.status_code, 200)

    async def resume_chat(self, identity=None, *, body=None, key=None):
        if identity is None:
            identity = {"chat_id": self.path.rsplit("/", 1)[-1],
                        "token": self.customer.headers["Authorization"].removeprefix("Bearer ")}
        detail = (await self.first.get("/api/agent/chats/" + identity["chat_id"])).json()
        return await self.customer.post("/api/customer/chats/" + identity["chat_id"] + "/threads",
            headers={**self.headers, "Authorization": "Bearer " + identity["token"],
                     "Idempotency-Key": key or str(uuid.uuid4())},
            json=body or {"brand": "group-a", "name": "Kunjungan Baru", "login_id": "test2",
                          "category": "Pertanyaan umum", "previous_thread_id": detail["thread"]["id"]})

    async def test_customer_close_authenticates_and_preserves_thread_history(self):
        thread = (await self.customer.get(self.path)).json()["current_thread_id"]
        headers = {**self.headers, "X-Chat-Thread": thread}
        self.assertEqual((await self.customer.post(self.path + "/close", headers={
            **headers, "Authorization": "Bearer invalid"})).status_code, 404)
        self.assertEqual((await self.customer.post(self.path + "/close", headers=self.headers)).status_code, 409)
        self.assertEqual((await self.customer.post(self.path + "/close", headers=headers)).status_code, 200)
        self.assertEqual((await self.customer.post(self.path + "/close", headers=headers)).status_code, 200)
        closed = (await self.customer.get(self.path)).json()
        self.assertEqual(closed["status"], "closed")
        self.assertIsNotNone(closed["thread"]["closed_at"])
        self.assertEqual(sum(event["content"] == "Chat ditutup oleh pelanggan."
                             for event in closed["events"]), 1)
        self.assertEqual((await self.customer.post(self.path + "/messages", headers=headers,
                                                  json={"text": "terlambat"})).status_code, 409)
        resumed = await self.resume_chat()
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual((await self.customer.post(self.path + "/close", headers=headers)).status_code, 409)
        self.assertNotEqual((await self.customer.get(self.path)).json()["status"], "closed")

    async def test_customer_can_close_assigned_chat(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        before = (await self.first.get(self.agent_path)).json()
        headers = {**self.headers, "X-Chat-Thread": before["current_thread_id"]}
        self.assertEqual((await self.customer.post(self.path + "/close", headers=headers)).status_code, 200)
        after = (await self.first.get(self.agent_path)).json()
        self.assertEqual(after["status"], "closed")
        with self.app.state.store.connect() as db:
            owner = db.execute("SELECT agent_id FROM threads WHERE id=?",
                               (before["current_thread_id"],)).fetchone()["agent_id"]
        self.assertEqual(owner, before["agent_id"])
        self.assertEqual((await self.first.post(self.agent_path + "/messages", headers=headers,
                                                json={"text": "terlambat"})).status_code, 409)

    async def wait_for_background_assignment(self, path, agent_id):
        # API polling would itself run maintenance, hiding a broken background worker.
        for _ in range(60):
            with self.app.state.store.connect() as db:
                chat = db.execute("SELECT status, agent_id, assigned_at FROM chats WHERE id=?",
                                  (path.rsplit("/", 1)[-1],)).fetchone()
            self.assertIsNotNone(chat)
            if chat["agent_id"] == agent_id:
                return chat
            await asyncio.sleep(0.05)
        self.fail(f"Background assignment did not reach {agent_id}: {dict(chat)}")

    async def test_customer_cs_journey_reconciles_transfer_archive_reports_and_restart(self):
        admin = await self.extra_agent("Admin Perjalanan", role="admin")
        template = "Halo.\nBukti sudah diterima dan akan diperiksa."
        response = await admin.put("/api/admin/canned-responses/group-a/periksa",
                                   headers=self.headers, json={"text": template})
        self.assertEqual(response.status_code, 200, response.text)
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        initial = (await self.first.get(self.agent_path)).json()
        thread = initial["thread"]["id"]
        headers = {**self.headers, "X-Chat-Thread": thread}
        queued = (await self.first.get("/api/agent/inbox")).json()
        self.assertEqual(queued["counts"], {"open": 1, "closed": 0, "queued": 1, "mine": 0})

        response = await self.first.post("/api/agent/routing", headers=headers, json={"accepting": True})
        self.assertEqual(response.status_code, 200, response.text)
        mine = (await self.first.get("/api/agent/inbox", params={"owner": "mine"})).json()
        self.assertEqual(mine["total"], 1)
        self.assertEqual(mine["items"][0]["agent_id"], first_id)
        question = await self.customer.post(self.path + "/messages", headers=headers,
                                            json={"text": "Mohon periksa lampiran uji."})
        self.assertEqual(question.status_code, 200, question.text)
        image = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        upload_headers = {**headers, "Idempotency-Key": str(uuid.uuid4())}
        uploaded = await self.customer.post(self.path + "/files", headers=upload_headers, content=image)
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        retry = await self.customer.post(self.path + "/files", headers=upload_headers, content=image)
        self.assertEqual(retry.json(), uploaded.json())
        downloaded = await self.first.get(self.agent_path + "/files/" + uploaded.json()["event_id"])
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.headers["content-type"], "image/png")
        self.assertEqual(downloaded.content, image)

        templates = (await self.first.get("/api/agent/canned-responses",
                                         params={"group_id": "group-a"})).json()
        self.assertEqual(templates, [{"group_id": "group-a", "shortcut": "periksa", "text": template}])
        reply_headers = {**headers, "Idempotency-Key": str(uuid.uuid4())}
        reply = await self.first.post(self.agent_path + "/messages", headers=reply_headers,
                                      json={"text": templates[0]["text"]})
        self.assertEqual(reply.status_code, 200, reply.text)
        note = "Catatan internal perjalanan, bukan balasan pelanggan."
        response = await self.first.post(self.agent_path + "/messages?private=true",
                                         headers=headers, json={"text": note})
        self.assertEqual(response.status_code, 200, response.text)
        attachment = await self.first.post(self.agent_path + "/files", headers=headers, content=image)
        self.assertEqual(attachment.status_code, 200, attachment.text)
        downloaded = await self.customer.get(self.path + "/files/" + attachment.json()["event_id"])
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.content, image)

        response = await self.first.post(self.agent_path + "/transfer", headers=headers,
                                         json={"agent_id": second_id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={"owner": "mine"})).json()["total"], 0)
        supervised = (await self.first.get("/api/agent/inbox", params={"scope": "supervise"})).json()
        self.assertEqual([item["id"] for item in supervised["items"]], [initial["id"]])
        self.assertEqual(supervised["items"][0]["agent_id"], second_id)
        self.assertEqual((await self.second.get("/api/agent/inbox",
            params={"owner": "mine"})).json()["total"], 1)
        denied = await self.first.post(self.agent_path + "/messages", headers=headers,
                                       json={"text": "Tidak boleh terkirim setelah transfer."})
        self.assertEqual(denied.status_code, 409)
        self.assertEqual((await self.first.post(self.agent_path + "/close", headers=headers)).status_code, 409)
        retry = await self.first.post(self.agent_path + "/messages", headers=reply_headers,
                                      json={"text": template})
        self.assertEqual(retry.json(), reply.json())
        response = await self.second.post(self.agent_path + "/messages", headers=headers,
                                          json={"text": "Pemeriksaan uji selesai."})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.second.post(self.agent_path + "/close", headers=headers)).status_code, 200)

        public = (await self.customer.get(self.path)).json()
        self.assertEqual(public["status"], "closed")
        self.assertNotIn(note, [item["content"] for item in public["events"]])
        self.assertEqual(sum(item["content"] == template for item in public["events"]), 1)
        self.assertEqual((await self.customer.post(self.path + "/messages", headers=headers,
            json={"text": "Pesan terlambat."})).status_code, 409)
        archived = (await self.second.get("/api/agent/inbox",
            params={"view": "closed", "owner": "mine", "q": "test1"})).json()
        self.assertEqual(archived["total"], 1)
        self.assertEqual(archived["counts"], {"open": 0, "closed": 1, "queued": 0, "mine": 0})
        self.assertEqual(archived["items"][0]["current_thread_id"], thread)

        started = datetime.fromisoformat(initial["thread"]["created_at"])
        period = {"date_from": started.isoformat(), "date_to": (started + timedelta(days=1)).isoformat(),
                  "tz": "Asia/Jakarta", "brand": "group-a"}
        events = {item["id"]: item for item in public["events"]}
        response_seconds = (
            datetime.fromisoformat(events[reply.json()["event_id"]]["created_at"]) -
            datetime.fromisoformat(events[question.json()["event_id"]]["created_at"])
        ).total_seconds()
        duration = (datetime.fromisoformat(public["thread"]["closed_at"]) - started).total_seconds()
        report = (await self.second.get("/api/agent/reports", params=period)).json()
        self.assertEqual(report["summary"], {
            "total_chats": 1, "closed_chats": 1, "assigned_chats": 1, "customers": 1,
            "customer_messages": 2, "agent_messages": 3,
            "first_response_seconds": response_seconds, "response_samples": 1,
            "duration_seconds": duration, "duration_samples": 1,
        })
        self.assertEqual([(row["thread_id"], row["agent_id"]) for row in report["rows"]], [(thread, second_id)])
        self.assertEqual({row["id"]: row["public_replies"] for row in report["agents"]},
                         {first_id: 2, second_id: 1})
        self.assertEqual((await self.first.get("/api/agent/reports",
            params={**period, "owner": "mine"})).json()["summary"]["total_chats"], 0)
        restarted = create_app(self.app.state.store.path)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890", cookies=self.second.cookies,
        ) as client:
            persisted = (await client.get("/api/agent/reports", params=period)).json()
            self.assertEqual(persisted["summary"], report["summary"])
            self.assertEqual(persisted["rows"], report["rows"])
            detail = (await client.get(self.agent_path, params={"thread_id": thread})).json()
            self.assertEqual([item["content"] for item in detail["events"] if item["private"]], [note])
            self.assertEqual((await client.get(
                self.agent_path + "/files/" + uploaded.json()["event_id"])).content, image)

    async def test_customer_return_journey_keeps_timeout_and_archive_per_visit(self):
        initial = (await self.first.get(self.agent_path)).json()
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        old_headers = {**self.headers, "X-Chat-Thread": initial["thread"]["id"]}
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=old_headers)).status_code, 200)
        self.assertEqual((await self.first.post(self.agent_path + "/close", headers=old_headers)).status_code, 200)
        previous = (await self.first.get(self.agent_path)).json()
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            resumed = await self.resume_chat()
            self.assertEqual(resumed.status_code, 200, resumed.text)
            thread = resumed.json()["thread_id"]
            self.assertNotEqual(thread, initial["thread"]["id"])
            headers = {**self.headers, "X-Chat-Thread": thread}
            current = (await self.customer.get(self.path)).json()
            self.assertEqual(current["customer_id"], initial["customer_id"])
            self.assertEqual(current["thread"]["sequence"], 2)
            self.assertEqual(current["status"], "queued")
            self.assertEqual((await self.first.get("/api/agent/inbox",
                params={"view": "closed", "archive_visits": True})).json()["total"], 1)
            for client, path in ((self.customer, self.path), (self.first, self.agent_path)):
                response = await client.post(path + "/messages", headers=old_headers,
                                              json={"text": "Tidak boleh masuk kunjungan baru."})
                self.assertEqual(response.status_code, 409)
            response = await self.customer.post(self.path + "/messages", headers=headers,
                                                json={"text": "Mohon bantuan untuk kunjungan kedua."})
            self.assertEqual(response.status_code, 200, response.text)
            for client in (self.first, self.second):
                response = await client.post("/api/agent/routing", headers=headers, json={"accepting": True})
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
            clock.return_value = base + 59.999
            await self.second.get("/api/agent/me")
            response = await self.first.post(self.agent_path + "/messages?private=true",
                headers=headers, json={"text": "Catatan tidak menghentikan timeout respons pertama."})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
            clock.return_value = base + 60
            reassigned = (await self.second.get(self.agent_path)).json()
            self.assertEqual(reassigned["agent_id"], second_id)
            self.assertEqual(sum(item["kind"] == "system" and "respons pertama" in item["content"]
                                 for item in reassigned["events"]), 1)
            response = await self.first.post(self.agent_path + "/messages", headers=headers,
                                             json={"text": "Agen lama tidak boleh membalas."})
            self.assertEqual(response.status_code, 409)
            response = await self.second.post(self.agent_path + "/messages", headers=headers,
                                              json={"text": "Saya bantu kunjungan kedua."})
            self.assertEqual(response.status_code, 200, response.text)
            clock.return_value = base + 659.999
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "active")
            clock.return_value = base + 660
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "inactive")
            agents = (await self.second.get("/api/agent/agents")).json()
            self.assertEqual(next(row["active_chats"] for row in agents if row["id"] == second_id), 0)
            clock.return_value = base + 661
            response = await self.customer.post(self.path + "/messages", headers=headers,
                                                json={"text": "Terima kasih, chat aktif kembali."})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "active")
            clock.return_value = base + 4260.999
            response = await self.second.post(self.agent_path + "/messages?private=true",
                headers=headers, json={"text": "Catatan tidak memperpanjang batas penutupan."})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "inactive")
            restarted = create_app(self.app.state.store.path)
            clock.return_value = base + 4261
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1234)),
                base_url="http://127.0.0.1:8890", cookies=self.second.cookies,
            ) as client:
                closed = (await client.get(self.agent_path)).json()
                self.assertEqual(closed["status"], "closed")
                self.assertEqual(closed["thread"]["id"], thread)
                self.assertEqual(closed["agent_id"], second_id)
                self.assertEqual(sum("ditutup otomatis" in item["content"] for item in closed["events"]), 1)
                archived = (await client.get("/api/agent/inbox",
                    params={"view": "closed", "archive_visits": True})).json()
                self.assertEqual(archived["total"], 2)
                self.assertEqual(archived["counts"]["closed"], 1)
                self.assertEqual(archived["items"][0]["current_thread_id"], thread)
                historical = (await client.get(self.agent_path,
                    params={"thread_id": initial["thread"]["id"]})).json()
                self.assertFalse(historical["thread"]["active"])
                self.assertEqual(historical["thread"]["events"], previous["thread"]["events"])
                started = datetime.fromisoformat(initial["thread"]["created_at"])
                report = (await client.get("/api/agent/reports", params={
                    "date_from": started.isoformat(), "date_to": (started + timedelta(days=1)).isoformat(),
                    "tz": "Asia/Jakarta", "brand": "group-a",
                })).json()
                self.assertEqual({key: report["summary"][key] for key in (
                    "total_chats", "closed_chats", "customers", "customer_messages", "agent_messages",
                    "response_samples", "duration_samples",
                )}, {"total_chats": 2, "closed_chats": 2, "customers": 1, "customer_messages": 2,
                     "agent_messages": 1, "response_samples": 1, "duration_samples": 2})
                self.assertEqual({row["thread_id"]: row["agent_id"] for row in report["rows"]},
                                 {initial["thread"]["id"]: first_id, thread: second_id})

    async def test_reports_missed_tags_and_exports_use_public_evidence_and_scoped_visits(self):
        import csv
        import io
        import zipfile
        from xml.etree import ElementTree as ET

        admin = await self.extra_agent("Admin Ekspor", role="admin")
        owner = (await self.first.get("/api/agent/me")).json()["id"]
        _, foreign = await self.extra_chat("group-c")
        with self.app.state.store.connect() as db:
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.agent_path.rsplit("/", 1)[-1],)).fetchone()
            original = chat["current_thread_id"]
            db.execute("UPDATE threads SET created_at='2024-01-01T10:00:00Z',"
                       "closed_at='2024-01-01T11:00:00Z',agent_id=? WHERE id=?", (owner, original))
            db.execute("UPDATE agents SET name=? WHERE id=?", (' =1+1 <QA> "name"', owner))
            for tid, sequence, closed, legacy, role, private in (
                ("bot-response", 2, "2024-01-01T11:00:00Z", 0, "bot", 0),
                ("still-active", 3, None, 0, "customer", 0),
                ("legacy-no-proof", 4, "2024-01-01T11:00:00Z", 1, "customer", 0),
            ):
                db.execute("INSERT INTO threads (id,chat_id,sequence,created_at,closed_at,customer_name,login_id,"
                           "category,agent_id,legacy) VALUES (?,?,?,'2024-01-01T10:00:00Z',?,'QA','qa','Pertanyaan umum',?,?)",
                           (tid, chat["id"], sequence, closed, owner, legacy))
                db.execute("INSERT INTO events (id,chat_id,thread_id,author,author_id,sender_role,kind,content,private,created_at) "
                           "VALUES (?,?,?,'QA',?,?,'message','public-or-private-marker',?,'2024-01-01T10:01:00Z')",
                           (str(uuid.uuid4()), chat["id"], tid, owner, role, private))
            db.execute("INSERT INTO events (id,chat_id,thread_id,author,author_id,sender_role,kind,content,private,created_at) "
                       "VALUES (?,?,?,'QA',?,'agent','message','private-reply-marker',1,'2024-01-01T10:01:00Z')",
                       (str(uuid.uuid4()), chat["id"], original, owner))
            for tid, tag in ((original, "support"), (original, "pending"), ("bot-response", "support")):
                db.execute("INSERT INTO thread_tags VALUES (?,?,?)", (tid, chat["id"], tag))
            db.execute("UPDATE threads SET created_at='2024-01-01T10:00:00Z' WHERE chat_id=?", (foreign["chat_id"],))
        params = {"date_from": "2024-01-01T00:00:00Z", "date_to": "2024-01-02T00:00:00Z", "tz": "UTC"}
        response = await self.first.get("/api/agent/reports", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["missed"]["total"], 1)
        self.assertEqual(report["missed"]["hourly"][10]["missed_chats"], 1)
        self.assertEqual(report["missed"]["unknown_legacy"], 1)
        self.assertEqual(report["tag_usage"]["tagged"], 2)
        self.assertEqual(report["tag_usage"]["untagged"], 2)
        self.assertEqual([row["percentage"] for row in report["tag_usage"]["rows"]], [100, 50])
        self.assertEqual(report["availability"]["chats"]["unknown"], 3)
        self.assertNotIn("private-reply-marker", response.text)
        for format in ("csv", "xlsx"):
            result = await admin.get("/api/agent/reports/export",
                                     params={**params, "format": format, "brand": "group-a"})
            self.assertEqual(result.status_code, 200, result.text[:100] if format == "csv" else result.status_code)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertNotIn(foreign["chat_id"].encode(), result.content)
            if format == "csv":
                rows = list(csv.DictReader(io.StringIO(result.content.decode("utf-8-sig"))))
                self.assertEqual(len(rows), 4)
                self.assertTrue(all(row["agent_name"].startswith("' =") for row in rows))
                self.assertNotIn("private-reply-marker", result.text)
            else:
                with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
                    for name in archive.namelist():
                        ET.fromstring(archive.read(name))
                    sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    self.assertEqual(len(sheet.findall("s:sheetData/s:row", ns)), 5)
                    self.assertEqual(sheet.findall(".//s:f", ns), [])
                    self.assertIn(' =1+1 <QA> "name"', [node.text for node in sheet.findall(".//s:t", ns)])
                    self.assertNotIn(foreign["chat_id"], [node.text for node in sheet.findall(".//s:t", ns)])
        self.assertEqual((await self.customer.get("/api/agent/reports/export", params=params)).status_code, 401)
        self.assertEqual((await admin.get("/api/agent/reports/export", params={**params, "format": "pdf"})).status_code, 422)
        for source in ("chats", "tags", "activity", "forms"):
            for format in ("csv", "xlsx"):
                result = await self.first.get("/api/agent/reports/export",
                                              params={**params, "source": source, "format": format})
                self.assertEqual(result.status_code, 403)
                self.assertIn("Hanya admin", result.json()["detail"])
                result = await admin.get("/api/agent/reports/export",
                                         params={**params, "source": source, "format": format, "brand": "group-a"})
                self.assertEqual(result.status_code, 200, result.text[:200])

    async def test_reports_status_intervals_seed_union_group_grants_gaps_and_dst(self):
        import json
        from zoneinfo import ZoneInfo
        from reports import observed_status

        first = (await self.first.get("/api/agent/me")).json()["id"]
        second = (await self.second.get("/api/agent/me")).json()["id"]
        user = {"id": first, "role": "agent"}
        with self.app.state.store.connect() as db:
            db.execute("DELETE FROM agent_status_history")
            def insert(agent, start, end, online=1, accepting=1, ready=("group-a",)):
                db.execute("INSERT INTO agent_status_history"
                           "(agent_id,online,accepting,occurred_at,observed_until,group_ids,ready_groups) VALUES (?,?,?,?,?,?,?)",
                           (agent, online, accepting, start, end, json.dumps(["group-a"]), json.dumps(ready)))
            for person, left, right, online, accepting in (
                (first, "07", "12", 1, 1), (first, "12", "16", 1, 0), (first, "16", "20", 0, 0),
                (second, "00", "10", 0, 0), (second, "10", "14", 1, 1), (second, "14", "20", 0, 0),
            ):
                insert(person, f"2024-01-01T{left}:00:00Z", f"2024-01-01T{right}:00:00Z", online, accepting,
                       ("group-a",) if online and accepting else ())
            args = (db, user, datetime.fromisoformat("2024-01-01T08:00:00Z"),
                    datetime.fromisoformat("2024-01-01T20:00:00Z"), ZoneInfo("UTC"), "2026-01-01T00:00:00Z", "group-a", "")
            report, activity = observed_status(*args)
            self.assertEqual(report["seconds"], 6 * 3600)
            self.assertEqual(report["known_seconds"], 12 * 3600)
            self.assertEqual(next(row for row in activity["days"][0]["agents"] if row["id"] == first)["accepting_seconds"], 4 * 3600)
            db.execute("UPDATE agent_status_history SET ready_groups='[]' WHERE agent_id=?", (second,))
            self.assertEqual(observed_status(*args)[0]["seconds"], 4 * 3600)
            db.execute("UPDATE agent_status_history SET observed_until='2024-01-01T11:00:00Z' "
                       "WHERE agent_id=? AND accepting=1", (first,))
            gap = observed_status(*args)[0]
            self.assertEqual(gap["unknown_seconds"], 3600)
            self.assertEqual(gap["seconds"], 3 * 3600)
            db.execute("DELETE FROM agent_groups WHERE agent_id=?", (second,))
            self.assertEqual(len(observed_status(*args)[1]["days"][0]["agents"]), 2)
            for day, expected in (("2024-03-10", 23), ("2024-11-03", 25)):
                zone = ZoneInfo("America/New_York")
                start = datetime.fromisoformat(day).replace(tzinfo=zone)
                end = start + timedelta(days=1)
                db.execute("DELETE FROM agent_status_history")
                insert(first, start.isoformat(), end.isoformat())
                result, timeline = observed_status(db, user, start, end, zone, "2026-01-01T00:00:00Z", "group-a", first)
                self.assertEqual(result["seconds"], expected * 3600)
                self.assertEqual(result["unknown_seconds"], 0)
                self.assertEqual(len(timeline["days"]), 1)
                clipped = observed_status(db, user, start, end, zone, (start + timedelta(hours=4)).isoformat(), "group-a", first)[0]
                self.assertLess(clipped["seconds"], result["seconds"])

    async def test_reports_forms_preserve_versions_and_export_original_answers(self):
        import csv
        import io
        admin = await self.extra_agent("Forms Reports", role="admin")
        config = (await self.customer.get("/api/widgets/group-a")).json()
        body = {key: config[key] for key in ("title", "greeting", "group_id", "select_group",
                "allowed_groups", "categories", "category_required")}
        body.update(form_fields=[{"id": "method", "label": "Payment method", "type": "select",
                                  "required": True, "options": ["QRIS", "Transfer"]}], embed_origins=[])
        for label in ("Payment method", "New payment question"):
            body["form_fields"][0]["label"] = label
            self.assertEqual((await admin.put("/api/admin/widgets/group-a", headers=self.headers, json=body)).status_code, 200)
            created = await self.customer.post("/api/customer/chats", headers=self.headers, json={
                "widget_id": "group-a", "name": "QA", "login_id": "=FORMULA", "category": "Pertanyaan umum", "answers": {"method": "QRIS"}})
            self.assertEqual(created.status_code, 200, created.text)
        today = datetime.now().date()
        params = {"date_from": f"{today - timedelta(days=1)}T00:00:00Z",
                  "date_to": f"{today + timedelta(days=1)}T00:00:00Z"}
        response = await self.first.get("/api/agent/reports", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        forms = [form for form in response.json()["forms"] if form["widget_id"] == "group-a"]
        self.assertEqual(len(forms), 2)
        self.assertEqual({form["questions"][-1]["label"] for form in forms}, {"Payment method", "New payment question"})
        self.assertNotIn("=FORMULA", response.text)
        for form in forms:
            question = form["questions"][-1]
            self.assertEqual(question["answers"], 1)
            self.assertEqual(question["choices"], [{"answer": "QRIS", "count": 1, "percentage": 100},
                                                  {"answer": "Transfer", "count": 0, "percentage": 0}])
            exported = await admin.get("/api/agent/reports/export",
                params={**params, "source": "forms", "form_id": form["id"]})
            self.assertEqual(exported.status_code, 200, exported.text)
            rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
            self.assertEqual(len(rows), 3)
            self.assertEqual({row["form_id"] for row in rows}, {form["id"]})
            self.assertEqual(next(row["answer"] for row in rows if row["question"] == "ID / Username"), "'=FORMULA")

    async def test_reports_count_visits_scope_dates_and_measure_public_first_responses(self):
        owner = (await self.first.get("/api/agent/me")).json()["id"]
        responder = (await self.second.get("/api/agent/me")).json()["id"]
        _, foreign = await self.extra_chat("group-c")
        historical, legacy = str(uuid.uuid4()), str(uuid.uuid4())
        with self.app.state.store.connect() as db:
            chat = db.execute("SELECT * FROM chats WHERE id=?", (self.agent_path.rsplit("/", 1)[-1],)).fetchone()
            thread = chat["current_thread_id"]
            db.execute("UPDATE threads SET created_at=?,closed_at=?,agent_id=? WHERE id=?",
                       ("2026-11-13T00:00:00+00:00", "2026-11-13T00:05:00+00:00", owner, thread))
            for tid, sequence, start, end, aid, old in (
                (historical, 2, "2026-11-12T17:00:00+00:00", "2026-11-12T17:10:00+00:00", owner, 0),
                (legacy, 3, "2026-11-13T01:00:00+00:00", "2026-11-13T01:30:00+00:00", responder, 1),
            ):
                db.execute("INSERT INTO threads (id,chat_id,sequence,created_at,closed_at,customer_name,login_id,"
                           "category,agent_id,legacy) VALUES (?,?,?,?,?,'Uji','test','Pertanyaan umum',?,?)",
                           (tid, chat["id"], sequence, start, end, aid, old))
            db.execute("UPDATE threads SET created_at=? WHERE chat_id=?",
                       ("2026-11-13T00:00:00+00:00", foreign["chat_id"]))
            for tid, role, author, timestamp, private in (
                (thread, "agent", owner, "2026-11-13T00:00:05+00:00", 0),
                (thread, "customer", chat["customer_id"], "2026-11-13T00:00:10+00:00", 0),
                (thread, "agent", owner, "2026-11-13T00:00:11+00:00", 1),
                (thread, "bot", responder, "2026-11-13T00:00:40+00:00", 0),
                (thread, "agent", owner, "2026-11-13T00:01:00+00:00", 0),
                (historical, "customer", chat["customer_id"], "2026-11-12T17:00:00+00:00", 0),
                (historical, "agent", owner, "2026-11-12T17:01:00+00:00", 0),
            ):
                db.execute("INSERT INTO events (id,chat_id,thread_id,author,author_id,sender_role,kind,"
                           "content,private,created_at) VALUES (?,?,?,'Uji',?,?,'message','private-marker',?,?)",
                           (str(uuid.uuid4()), chat["id"], tid, author, role, private, timestamp))
        params = {"date_from": "2026-11-13T00:00:00+07:00", "date_to": "2026-11-14T00:00:00+07:00",
                  "tz": "Asia/Jakarta"}
        response = await self.first.get("/api/agent/reports", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["summary"], {
            "total_chats": 3, "closed_chats": 3, "assigned_chats": 3, "customers": 1,
            "customer_messages": 2, "agent_messages": 4,
            "first_response_seconds": 45, "response_samples": 2,
            "duration_seconds": 450, "duration_samples": 2,
        })
        self.assertEqual([(row["date"], row["total_chats"]) for row in data["daily"]], [("2026-11-13", 3)])
        self.assertEqual([row["hour"] for row in data["hourly"] if row["total_chats"]], [0, 7, 8])
        self.assertEqual({row["thread_id"] for row in data["rows"]}, {thread, historical, legacy})
        self.assertNotIn("private-marker", response.text)
        by_agent = {row["id"]: row for row in data["agents"]}
        self.assertEqual(by_agent[responder]["first_response_seconds"], 30)
        self.assertEqual(by_agent[owner]["first_response_seconds"], 60)
        self.assertEqual(by_agent[owner]["public_replies"], 3)
        self.assertIsNone(next(row for row in data["rows"] if row["thread_id"] == legacy)["duration_seconds"])
        self.assertEqual((await self.first.get("/api/agent/reports", params={**params, "owner": "mine"})).json()["summary"]["total_chats"], 2)
        foreign_result = (await self.first.get("/api/agent/reports", params={**params, "brand": "group-c"})).json()
        self.assertEqual(foreign_result["rows"], [])
        self.assertEqual(foreign_result["summary"]["total_chats"], 0)
        admin = await self.extra_agent("Admin Reports", role="admin")
        self.assertEqual((await admin.get("/api/agent/reports", params=params)).json()["summary"]["total_chats"], 4)
        self.assertEqual((await self.customer.get("/api/agent/reports", params=params)).status_code, 401)

        with self.app.state.store.connect() as db:
            db.execute("INSERT INTO thread_tags(thread_id,chat_id,tag) VALUES (?,?,?)",
                       (historical, chat["id"], "support"))
        visits = await self.first.get("/api/agent/reports/visits", params=params)
        self.assertEqual(visits.status_code, 200, visits.text)
        self.assertEqual(visits.json()["total"], 3)
        self.assertEqual({row["thread_id"] for row in visits.json()["items"]}, {thread, historical, legacy})
        tagged = (await self.first.get("/api/agent/reports/visits",
                                       params={**params, "metric": "tag", "report_tag": "support"})).json()
        self.assertEqual([row["thread_id"] for row in tagged["items"]], [historical])
        untagged = (await self.first.get("/api/agent/reports/visits",
                                         params={**params, "untagged": True})).json()
        self.assertEqual({row["thread_id"] for row in untagged["items"]}, {thread, legacy})
        self.assertEqual((await self.first.get("/api/agent/reports/visits", params={
            **params, "untagged": True, "tag": "support"})).status_code, 422)
        responses = (await self.first.get("/api/agent/reports/visits",
                                          params={**params, "metric": "response"})).json()
        self.assertEqual({row["thread_id"] for row in responses["items"]}, {thread, historical})
        hourly = (await self.first.get("/api/agent/reports/visits", params={**params, "hour": 0})).json()
        self.assertEqual([row["thread_id"] for row in hourly["items"]], [historical])
        first_page = (await self.first.get("/api/agent/reports/visits", params={**params, "limit": 1})).json()
        second_page = (await self.first.get("/api/agent/reports/visits",
                                          params={**params, "limit": 1, "offset": 1,
                                                  "expected_revision": first_page["revision"]})).json()
        self.assertEqual(first_page["total"], 3)
        self.assertNotEqual(first_page["items"][0]["thread_id"], second_page["items"][0]["thread_id"])
        self.assertEqual((await self.first.get("/api/agent/reports/visits",
                                              params={**params, "expected_revision": first_page["revision"] + 1})).status_code, 409)
        self.assertEqual((await self.first.get("/api/agent/reports/visits",
                                              params={**params, "owner": "mine"})).json()["total"], 2)
        self.assertEqual((await self.first.get("/api/agent/reports/visits",
                                              params={**params, "q": "Pertanyaan umum"})).json()["total"], 3)
        self.assertEqual((await self.first.get("/api/agent/reports/visits",
                                              params={**params, "brand": "group-c"})).json()["total"], 0)
        self.assertEqual((await self.customer.get("/api/agent/reports/visits", params=params)).status_code, 401)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE threads SET closed_at=NULL WHERE id=?", (thread,))
            db.execute("UPDATE chats SET status='active',agent_id=? WHERE id=?", (owner, chat["id"]))
        active = (await self.first.get("/api/agent/reports/visits", params=params)).json()
        self.assertEqual(active["total"], 3)
        self.assertEqual(next(row for row in active["items"] if row["thread_id"] == thread)["status"], "active")
        self.assertEqual((await self.first.get("/api/agent/reports/visits",
                                              params={**params, "metric": "closed"})).json()["total"], 2)

    async def test_reports_follow_current_owner_until_the_closed_visit_snapshot_exists(self):
        response = await self.first.post(self.agent_path + "/claim", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE threads SET created_at='2026-11-13T00:00:00+00:00'")
        params = {"date_from": "2026-11-13T00:00:00Z", "date_to": "2026-11-14T00:00:00Z", "owner": "mine"}
        first = (await self.first.get("/api/agent/reports", params=params)).json()
        self.assertEqual(first["summary"]["total_chats"], 1)
        self.assertEqual(first["summary"]["assigned_chats"], 1)
        receiver = (await self.second.get("/api/agent/me")).json()["id"]
        await self.second.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        response = await self.first.post(self.agent_path + "/transfer", headers=self.headers, json={"agent_id": receiver})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.first.get("/api/agent/reports", params=params)).json()["summary"]["total_chats"], 0)
        result = (await self.second.get("/api/agent/reports", params=params)).json()
        self.assertEqual(result["summary"]["assigned_chats"], 1)
        self.assertEqual(result["rows"][0]["agent_id"], receiver)
        self.assertEqual((await self.second.post(self.agent_path + "/close", headers=self.headers)).status_code, 200)
        closed = (await self.second.get("/api/agent/reports", params=params)).json()
        self.assertEqual(closed["summary"]["closed_chats"], 1)
        self.assertEqual(closed["rows"][0]["agent_id"], receiver)

    async def test_reports_validate_period_and_timezone_and_preserve_empty_dst_days(self):
        self.assertEqual((await self.first.get("/static/reports.js")).status_code, 200)
        self.assertEqual((await self.first.get("/static/team.js")).status_code, 200)
        valid = {"date_from": "2026-03-07T00:00:00-05:00", "date_to": "2026-03-10T00:00:00-04:00",
                 "tz": "America/New_York"}
        response = await self.first.get("/api/agent/reports", params=valid)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual([row["date"] for row in data["daily"]], ["2026-03-07", "2026-03-08", "2026-03-09"])
        self.assertEqual(data["summary"]["total_chats"], 0)
        self.assertIsNone(data["summary"]["first_response_seconds"])
        self.assertIsNone(data["summary"]["duration_seconds"])
        self.assertEqual(data["agents"], [])
        self.assertEqual(data["rows"], [])
        for changes in ({"tz": "Invalid/Zone"}, {"date_from": "2026-03-07T00:00:00"},
                        {"date_from": valid["date_to"]}, {"date_to": "2026-03-06T00:00:00Z"},
                        {"date_to": "2028-03-10T00:00:00Z"}, {"brand": "not-a-group"}):
            with self.subTest(changes=changes):
                self.assertEqual((await self.first.get("/api/agent/reports", params={**valid, **changes})).status_code, 422)

    async def test_reports_refuse_oversized_results_instead_of_truncating_exports(self):
        with self.app.state.store.connect() as db:
            chat = db.execute("SELECT id,current_thread_id FROM chats LIMIT 1").fetchone()
            db.execute("UPDATE threads SET created_at='2026-11-13T00:00:00+00:00'")
            db.executemany(
                "INSERT INTO threads (id,chat_id,sequence,created_at,customer_name,login_id,category) "
                "VALUES (?,?,?,'2026-11-13T00:00:00+00:00','Uji','test','Pertanyaan umum')",
                [(str(uuid.uuid4()), chat["id"], index) for index in range(2, 10001)],
            )
        params = {"date_from": "2026-11-13T00:00:00Z", "date_to": "2026-11-14T00:00:00Z"}
        response = await self.first.get("/api/agent/reports", params=params)
        self.assertEqual(response.status_code, 200, response.text[:200])
        self.assertEqual(response.json()["summary"]["total_chats"], 10000)
        self.assertEqual(len(response.json()["rows"]), 10000)
        with self.app.state.store.connect() as db:
            db.execute("INSERT INTO threads (id,chat_id,sequence,created_at,customer_name,login_id,category) "
                       "VALUES (?,?,10001,'2026-11-13T00:00:00+00:00','Uji','test','Pertanyaan umum')",
                       (str(uuid.uuid4()), chat["id"]))
        response = await self.first.get("/api/agent/reports", params=params)
        self.assertEqual(response.status_code, 422)
        self.assertIn("10.000", response.json()["detail"])

    async def test_canned_responses_admin_crud_group_access_and_persistence(self):
        admin = await self.extra_agent("Admin Template", role="admin")
        first_path = "/api/admin/canned-responses/group-a/salam"
        other_path = "/api/admin/canned-responses/group-c/salam"
        text = "Halo.\nSilakan jelaskan kendalanya."
        self.assertEqual((await admin.put(first_path, headers=self.headers, json={"text": text})).status_code, 200)
        self.assertEqual((await admin.put(other_path, headers=self.headers, json={"text": "Grup lain"})).status_code, 200)
        result = await self.first.get("/api/agent/canned-responses", params={"group_id": "group-a"})
        self.assertEqual(result.json(), [{"group_id": "group-a", "shortcut": "salam", "text": text}])
        self.assertEqual((await self.first.get("/api/agent/canned-responses",
            params={"group_id": "group-c"})).status_code, 403)
        self.assertEqual((await self.customer.get("/api/agent/canned-responses",
            params={"group_id": "group-a"})).status_code, 401)
        for method in ("put", "delete"):
            args = {"json": {"text": "Tidak diizinkan"}} if method == "put" else {}
            self.assertEqual((await getattr(self.first, method)(first_path, headers=self.headers, **args)).status_code, 403)
        self.assertEqual((await self.first.get("/api/admin/config")).status_code, 403)
        changed = "Balasan baru.\nTerima kasih."
        self.assertEqual((await admin.put(first_path, headers=self.headers, json={"text": changed})).status_code, 200)
        reopened = create_app(self.app.state.store.path).state.store
        self.assertEqual(reopened.canned_responses("group-a")[0]["text"], changed)
        self.assertEqual(len((await admin.get("/api/admin/config")).json()["canned_responses"]), 2)
        self.assertEqual((await admin.delete(first_path, headers=self.headers)).status_code, 200)
        self.assertEqual((await admin.delete(first_path, headers=self.headers)).status_code, 404)
        self.assertEqual((await self.first.get("/api/agent/canned-responses",
            params={"group_id": "group-a"})).json(), [])
        self.assertEqual(reopened.canned_responses("group-c")[0]["text"], "Grup lain")

    async def test_canned_response_validation_and_character_limit(self):
        admin = await self.extra_agent("Admin Validasi", role="admin")
        base = "/api/admin/canned-responses/group-a/"
        for shortcut in ("UPPER", "spasi salah", "s" * 65):
            self.assertEqual((await admin.put(base + shortcut, headers=self.headers, json={"text": "Isi"})).status_code, 422)
        for body in ({"text": "   "}, {"text": ""}, {"text": "s" * 4001}, {"text": "Isi", "extra": True}):
            self.assertEqual((await admin.put(base + "valid", headers=self.headers, json=body)).status_code, 422)
        self.assertEqual((await admin.put("/api/admin/canned-responses/tidak-ada/valid",
            headers=self.headers, json={"text": "Isi"})).status_code, 422)
        self.assertEqual((await admin.put(base + "valid", headers=self.headers,
            json={"text": "s" * 4000})).status_code, 200)
        self.assertEqual(len((await self.first.get("/api/agent/canned-responses",
            params={"group_id": "group-a"})).json()[0]["text"]), 4000)

    async def test_general_canned_responses_keep_origin_duplicates_and_group_permissions(self):
        admin = await self.extra_agent("General Admin", role="admin")
        path = "/api/admin/canned-responses/__general__/salam"
        self.assertEqual((await admin.put(path, headers=self.headers,
            json={"text": "General reply"})).status_code, 200)
        self.assertEqual((await admin.put("/api/admin/canned-responses/group-a/salam",
            headers=self.headers, json={"text": "Group reply"})).status_code, 200)
        listing = "/api/agent/canned-responses"
        rows = (await self.first.get(listing, params={"group_id": "group-a"})).json()
        self.assertEqual([(row["group_id"], row["text"]) for row in rows],
                         [("group-a", "Group reply"), ("__general__", "General reply")])
        self.assertEqual((await self.first.get(listing, params={"group_id": "group-c"})).status_code, 403)
        self.assertEqual((await self.first.get(listing, params={"group_id": "__general__"})).status_code, 403)
        self.assertEqual((await self.first.put(path, headers=self.headers,
            json={"text": "Unauthorized"})).status_code, 403)
        self.assertEqual((await self.first.delete(path, headers=self.headers)).status_code, 403)
        self.assertEqual((await self.customer.get(listing,
            params={"group_id": "group-a"})).status_code, 401)
        self.app.state.store.save_group("future", "Future")
        rows = (await admin.get(listing, params={"group_id": "future"})).json()
        self.assertEqual(rows, [{"group_id": "__general__", "shortcut": "salam", "text": "General reply"}])
        rows = (await admin.get(listing, params={"group_id": "__general__"})).json()
        self.assertEqual(len(rows), 1)
        imported = await admin.post("/api/agent/canned-import", headers=self.headers, json={
            "group_id": "__general__", "scope": "shared", "items": [{"shortcut": "salam", "text": "Updated"}]})
        self.assertEqual(imported.status_code, 200, imported.text)
        reopened = create_app(self.app.state.store.path).state.store
        self.assertEqual(reopened.canned_responses("__general__")[0]["text"], "Updated")
        with reopened.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM chat_groups WHERE id='__general__'").fetchone())
        isolated = Store(Path(self.directory.name) / "other-family.sqlite3")
        self.assertEqual(isolated.canned_responses(), [])
        self.assertEqual((await admin.delete(path, headers=self.headers)).status_code, 200)
        self.assertEqual((await self.first.get(listing, params={"group_id": "group-a"})).json(),
                         [{"group_id": "group-a", "shortcut": "salam", "text": "Group reply"}])

    async def test_thread_resume_form_identity_and_author_contract(self):
        first = (await self.first.get(self.agent_path)).json()
        self.assertEqual(first["thread"]["active"], True)
        form = next(e for e in first["thread"]["events"] if e["type"] == "filled_form")
        self.assertEqual(form["fields"][0]["answer"], "test1")
        self.assertEqual(form["author_id"], first["customer_id"])
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post(self.agent_path + "/messages?private=true",
                              headers=self.headers, json={"text": "Status reset thread lama"})
        await self.first.post(self.agent_path + "/close", headers=self.headers)
        closed_visitor = (await self.first.get(self.agent_path)).json()["visitor"]
        self.customer.headers["User-Agent"] = "NextVisitBrowser/1.0"
        await self.customer.get(self.path)
        self.assertEqual((await self.first.get(self.agent_path)).json()["visitor"], closed_visitor)
        result = await self.resume_chat()
        self.assertEqual(result.status_code, 200)
        latest = (await self.first.get(self.agent_path)).json()
        self.assertEqual(latest["id"], first["id"])
        self.assertEqual(latest["customer_id"], first["customer_id"])
        self.assertNotEqual(latest["thread"]["id"], first["thread"]["id"])
        self.assertEqual(latest["thread"]["sequence"], 2)
        self.assertEqual(latest["status"], "queued")
        self.assertIsNone(latest["agent_id"])
        self.assertFalse(any(e["content"] == "Status reset thread lama" for e in latest["events"]))
        archived = (await self.first.get(self.agent_path, params={"thread_id": first["thread"]["id"]})).json()
        self.assertEqual(archived["visitor"], closed_visitor)
        self.assertEqual(latest["visitor"]["user_agent"], "NextVisitBrowser/1.0")
        self.assertFalse(archived["thread"]["active"])
        note = next(e for e in archived["thread"]["events"] if e.get("text") == "Status reset thread lama")
        self.assertEqual(note["author_id"], (await self.first.get("/api/agent/me")).json()["id"])
        self.assertEqual(note["visibility"], "agents")
        public = (await self.customer.get(self.path, params={"thread_id": first["thread"]["id"]})).json()
        self.assertFalse(any(e.get("visibility") == "agents" for e in public["thread"]["events"]))
        self.assertNotIn("last_visit", next(u for u in public["users"] if u["type"] == "customer"))
        self.assertIsNone(next(u for u in latest["users"] if u["type"] == "customer")["last_visit"]["ip"])
        self.assertEqual(latest["access"]["group_ids"], ["group-a"])

    async def test_thread_stale_actions_and_dedupe_are_isolated(self):
        first = (await self.first.get(self.agent_path)).json()
        key = str(uuid.uuid4())
        sent = await self.customer.post(self.path + "/messages", headers={**self.headers,
            "Idempotency-Key": key}, json={"text": "Isi sama"})
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post(self.agent_path + "/close", headers=self.headers)
        with self.app.state.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO response_timeouts (chat_id,agent_id) VALUES (?,?)",
                       (first["id"], (await self.first.get("/api/agent/me")).json()["id"]))
        self.assertEqual((await self.resume_chat()).status_code, 200)
        current = (await self.first.get(self.agent_path)).json()
        old_headers = {**self.headers, "X-Chat-Thread": first["thread"]["id"], "Idempotency-Key": key}
        self.assertEqual((await self.customer.post(self.path + "/messages",
            headers=old_headers, json={"text": "Isi sama"})).status_code, 409)
        for action in ("claim", "takeover", "close"):
            self.assertEqual((await self.first.post(self.agent_path + "/" + action,
                headers=old_headers)).status_code, 409)
        self.assertEqual((await self.customer.post(self.path + "/messages",
            headers={**self.headers, "Idempotency-Key": key}, json={"text": "Isi sama"})).status_code, 409)
        new_headers = {**self.headers, "X-Chat-Thread": current["thread"]["id"], "Idempotency-Key": key}
        delivered = await self.customer.post(self.path + "/messages", headers=new_headers, json={"text": "Isi sama"})
        self.assertEqual(delivered.status_code, 200)
        self.assertNotEqual(delivered.json()["event_id"], sent.json()["event_id"])
        self.assertEqual((await self.customer.post(self.path + "/messages",
            headers=new_headers, json={"text": "Isi sama"})).json(), delivered.json())
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=new_headers)).status_code, 200)
        stale = {**old_headers, "Idempotency-Key": str(uuid.uuid4())}
        self.assertEqual((await self.first.post(self.agent_path + "/messages",
            headers=stale, json={"text": "Jangan kirim ke kunjungan baru"})).status_code, 409)
        self.assertEqual((await self.customer.post(self.path + "/files",
            headers=stale, content=b"\x89PNG\r\n\x1a\nsynthetic")).status_code, 409)
        self.assertEqual((await self.first.post(self.agent_path + "/close", headers=stale)).status_code, 409)
        target = (await self.second.get("/api/agent/me")).json()["id"]
        self.assertEqual((await self.first.post(self.agent_path + "/transfer",
            headers=stale, json={"agent_id": target})).status_code, 409)
        with self.app.state.store.connect() as db:
            row = db.execute("SELECT first_response_at FROM chats WHERE id=?", (first["id"],)).fetchone()
            self.assertIsNone(row["first_response_at"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM response_timeouts WHERE chat_id=?",
                                       (first["id"],)).fetchone()[0], 0)

    async def test_widget_identity_group_change_and_resume_idempotency(self):
        response = await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "widget_id": "group-a", "name": "Widget Uji", "login_id": "widget1", "category": "Pertanyaan umum"})
        identity = response.json()
        path = "/api/agent/chats/" + identity["chat_id"]
        await self.first.post(path + "/claim", headers=self.headers)
        await self.first.post(path + "/close", headers=self.headers)
        self.app.state.store.save_widget("group-a", title="Tujuan Baru", greeting="Uji",
            group_id="group-b", select_group=False, allowed_groups=[],
            categories=["Pertanyaan umum"], category_required=True)
        body = {"widget_id": "group-a", "name": "Widget Uji", "login_id": "widget2",
                "category": "Pertanyaan umum", "previous_thread_id": identity["thread_id"]}
        key = str(uuid.uuid4())
        responses = await asyncio.gather(*(self.resume_chat(identity, body=body, key=key) for _ in range(2)))
        self.assertTrue(all(r.status_code == 200 for r in responses))
        self.assertEqual(responses[0].json(), responses[1].json())
        new = responses[0].json()
        self.assertNotEqual(new["chat_id"], identity["chat_id"])
        self.assertEqual(new["customer_id"], identity["customer_id"])
        self.assertEqual((await self.first.get(path)).json()["brand"], "group-a")
        self.assertEqual((await self.first.get("/api/agent/chats/" + new["chat_id"])).status_code, 404)
        public = await self.customer.get("/api/customer/chats/" + new["chat_id"],
            headers={"Authorization": "Bearer " + new["token"]})
        self.assertEqual(public.json()["brand"], "group-b")
        self.assertEqual(len(public.json()["conversations"]), 2)
        old_public = (await self.customer.get("/api/customer/chats/" + identity["chat_id"],
            headers={"Authorization": "Bearer " + identity["token"]})).json()
        self.assertEqual(old_public["continuation"]["chat_id"], new["chat_id"])
        self.assertNotIn("conversations", (await self.first.get(path)).json())
        self.assertEqual((await self.resume_chat(identity, body=body)).status_code, 409)
        foreign = await self.customer.post("/api/customer/chats", headers={**self.headers,
            "X-Customer-Session": new["token"]}, json={
                "widget_id": "group-b", "name": "Widget Uji", "login_id": "widget2", "category": "Pertanyaan umum"})
        self.assertEqual(foreign.status_code, 401)
        other = await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "widget_id": "group-b", "name": "Widget Uji", "login_id": "widget2", "category": "Pertanyaan umum"})
        self.assertNotEqual(other.json()["customer_id"], new["customer_id"])
        self.assertEqual((await self.resume_chat(identity, body={**body, "login_id": "different"}, key=key)).status_code, 409)

    async def test_bot_author_and_thread_restart_backup(self):
        bot = await self.extra_agent("Bot Sintetis", role="bot", groups=["group-a"])
        self.assertEqual((await bot.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        response = await bot.post(self.agent_path + "/messages",
            headers={**self.headers, "Idempotency-Key": str(uuid.uuid4())}, json={"text": "Balasan bot uji"})
        self.assertEqual(response.status_code, 200)
        detail = (await self.first.get(self.agent_path)).json()
        sent = next(e for e in detail["thread"]["events"] if e.get("text") == "Balasan bot uji")
        self.assertEqual(sent["author_role"], "bot")
        user = next(u for u in detail["users"] if u["id"] == sent["author_id"])
        self.assertEqual(user["role"], "bot")
        await bot.post(self.agent_path + "/close", headers=self.headers)
        self.assertEqual((await self.resume_chat()).status_code, 200)
        latest = (await self.first.get(self.agent_path)).json()
        backup = Path(self.directory.name) / "threads-backup.sqlite3"
        self.app.state.store.backup(backup)
        for path in (self.app.state.store.path, backup):
            restored = create_app(path)
            with restored.state.store.connect() as db:
                chat = db.execute("SELECT * FROM chats WHERE id=?", (detail["id"],)).fetchone()
                self.assertEqual(chat["customer_id"], detail["customer_id"])
                self.assertEqual(chat["current_thread_id"], latest["thread"]["id"])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM threads WHERE chat_id=?",
                                           (detail["id"],)).fetchone()[0], 2)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_thread_migration_preserves_legacy_evidence_and_retries(self):
        import sqlite3
        from contextlib import closing

        key = str(uuid.uuid4())
        delivered = await self.customer.post(self.path + "/messages",
            headers={**self.headers, "Idempotency-Key": key}, json={"text": "Pesan sebelum migrasi"})
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post(self.agent_path + "/messages", headers=self.headers, json={"text": "Agen lama"})
        legacy = Path(self.directory.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy)) as db:
            with self.app.state.store.connect() as source:
                source.backup(db)
            db.execute("DELETE FROM events WHERE kind='filled_form'")
            db.execute("CREATE TABLE old_visits (chat_id TEXT PRIMARY KEY REFERENCES chats(id), "
                       "ip TEXT NOT NULL,ip_scope TEXT NOT NULL,user_agent TEXT,page_url TEXT,referrer TEXT,"
                       "first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL)")
            db.execute("INSERT INTO old_visits SELECT chat_id,ip,ip_scope,user_agent,page_url,referrer,"
                       "first_seen_at,last_seen_at FROM chat_visits")
            db.execute("DROP TABLE chat_visits")
            db.execute("ALTER TABLE old_visits RENAME TO chat_visits")
            db.execute("CREATE TABLE old_requests (chat_id TEXT NOT NULL REFERENCES chats(id),principal TEXT NOT NULL,"
                       "request_id TEXT NOT NULL,fingerprint TEXT NOT NULL,event_id TEXT NOT NULL REFERENCES events(id),"
                       "PRIMARY KEY(chat_id,principal,request_id))")
            db.execute("INSERT INTO old_requests SELECT chat_id,principal,request_id,fingerprint,event_id FROM requests")
            db.execute("DROP TABLE requests")
            db.execute("ALTER TABLE old_requests RENAME TO requests")
            db.execute("DROP TABLE thread_starts")
            db.execute("DROP TABLE thread_report_context")
            db.execute("DROP INDEX IF EXISTS inbox_preview")
            db.execute("DROP INDEX IF EXISTS inbox_unread")
            db.execute("DROP INDEX events_thread")
            db.execute("ALTER TABLE events DROP COLUMN thread_id")
            db.execute("ALTER TABLE events DROP COLUMN author_id")
            db.execute("DROP TRIGGER log_routing_change")
            db.execute("DROP TABLE routing_history")
            for (trigger,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND sql LIKE '%current_thread_id%'"):
                db.execute(f'DROP TRIGGER "{trigger}"')
            db.execute("ALTER TABLE chats DROP COLUMN current_thread_id")
            db.execute("ALTER TABLE chats DROP COLUMN customer_id")
            db.execute("DROP TABLE threads")
            db.execute("DROP TABLE customers")
            db.commit()
        restored = create_app(legacy)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restored, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890", cookies=self.first.cookies) as client:
            response = await client.get(self.agent_path)
            self.assertEqual(response.status_code, 200)
            chat = response.json()
            self.assertTrue(chat["thread"]["legacy"])
            self.assertFalse(any(e["type"] == "filled_form" for e in chat["thread"]["events"]))
            old_agent = next(e for e in chat["thread"]["events"] if e.get("text") == "Agen lama")
            self.assertIsNone(old_agent["author_id"])
            self.assertFalse(old_agent["identity_known"])
            self.assertEqual(chat["visitor"]["ip"], "127.0.0.1")
            retry = await client.post(self.path + "/messages", headers={**self.headers,
                "Authorization": self.customer.headers["Authorization"], "Idempotency-Key": key},
                json={"text": "Pesan sebelum migrasi"})
            self.assertEqual(retry.json(), delivered.json())
        again = create_app(legacy)
        with again.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT current_thread_id FROM chats WHERE id=?",
                                       (chat["id"],)).fetchone()[0], chat["thread"]["id"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_chat_handoff_private_note_and_close(self):
        self.assertEqual((await self.customer.post(
            self.path + "/messages", headers=self.headers, json={"text": "Bantuan"})).status_code, 200)
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        self.assertEqual((await self.second.post(self.agent_path + "/claim", headers=self.headers)).status_code, 409)
        self.assertEqual((await self.first.post(
            self.agent_path + "/messages?private=true", headers=self.headers,
            json={"text": "Catatan agen"})).status_code, 200)
        self.assertEqual((await self.first.post(
            self.agent_path + "/messages", headers=self.headers,
            json={"text": "Halo"})).status_code, 200)
        customer = (await self.customer.get(self.path)).json()
        agent = (await self.first.get(self.agent_path)).json()
        self.assertEqual([x["content"] for x in agent["events"] if x["private"]], ["Catatan agen"])
        self.assertNotIn("Catatan agen", [x["content"] for x in customer["events"]])
        target = (await self.second.get("/api/agent/me")).json()
        response = await self.first.post(self.agent_path + "/transfer", headers=self.headers,
                                         json={"agent_id": target["id"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.first.post(
            self.agent_path + "/messages", headers=self.headers, json={"text": "Tidak boleh"})).status_code, 409)
        self.assertEqual((await self.second.post(self.agent_path + "/close", headers=self.headers)).status_code, 200)
        self.assertEqual((await self.customer.post(
            self.path + "/messages", headers=self.headers, json={"text": "Terlambat"})).status_code, 409)
        self.assertEqual((await self.customer.get(self.path)).json()["status"], "closed")

    async def test_visitor_metadata_source_scope_and_redaction(self):
        response = await self.customer.post("/api/customer/chats",
            headers={**self.headers, "User-Agent": "Synthetic Browser/1.0"}, json={
                "widget_id": "group-a", "name": "Visitor Uji", "login_id": "visitor-test",
                "category": "Pertanyaan umum", "visit": {
                    "page_url": "https://user:password@example.test/help?token=secret#balance",
                    "referrer": "https://example.test/entry?private=secret"}})
        self.assertEqual(response.status_code, 200)
        identity = response.json()
        path = "/api/agent/chats/" + identity["chat_id"]
        visitor = (await self.first.get(path)).json()["visitor"]
        self.assertEqual(visitor["ip"], "127.0.0.1")
        self.assertEqual(visitor["ip_source"], "connection")
        self.assertEqual(visitor["ip_scope"], "loopback")
        self.assertIsNone(visitor["bot_ip"])
        self.assertEqual(visitor["user_agent"], "Synthetic Browser/1.0")
        self.assertEqual(visitor["page_url"], "https://example.test/help")
        self.assertEqual(visitor["referrer"], "https://example.test/entry")
        self.assertNotIn("secret", str(visitor))
        self.assertNotIn("password", str(visitor))
        public = await self.customer.get("/api/customer/chats/" + identity["chat_id"],
                                         headers={"Authorization": "Bearer " + identity["token"]})
        self.assertEqual(public.status_code, 200)
        self.assertNotIn("visitor", public.json())
        outsider = await self.extra_agent("Di Luar Grup", groups=["group-b"])
        self.assertEqual((await outsider.get(path)).status_code, 404)
        self.assertEqual((await self.customer.get(path)).status_code, 401)
        inbox = (await self.first.get("/api/agent/inbox")).json()
        self.assertTrue(all("visitor" not in chat for chat in inbox["items"]))

    async def test_visitor_rejects_spoofing_and_invalid_context(self):
        body = {"brand": "group-a", "name": "Uji", "login_id": "uji", "category": "Pertanyaan umum"}
        for field in ({"ip": "1.1.1.1"}, {"visit": {"ip": "1.1.1.1"}},
                      {"visit": {"page_url": "javascript:alert(1)"}}):
            with self.subTest(field=field):
                response = await self.customer.post("/api/customer/chats", headers=self.headers,
                                                     json={**body, **field})
                self.assertEqual(response.status_code, 422)
        before = (await self.first.get(self.agent_path)).json()["visitor"]
        for header in ("X-Forwarded-For", "Forwarded", "X-Real-IP"):
            for value in ("1.1.1.1", "127.0.0.1"):
                with self.subTest(header=header, value=value):
                    response = await self.customer.get(self.path, headers={header: value})
                    self.assertEqual(response.status_code, 403)
        self.assertEqual((await self.first.get(self.agent_path)).json()["visitor"], before)
        response = await self.customer.get(self.path, headers={"User-Agent": "x" * 513})
        self.assertEqual(response.status_code, 431)
        response = await self.customer.get(self.path, headers={"User-Agent": "x" * 512})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.first.get(self.agent_path)).json()["visitor"]["user_agent"], "x" * 512)

    async def test_geolocation_uses_stored_customer_ip_not_agent_or_browser_supplied_location(self):
        location = {"status": "available", "city": "Bekasi", "country": "Indonesia",
                    "timezone": "Asia/Jakarta", "latitude": -6.2, "longitude": 106.8}
        with self.app.state.store.connect() as db:
            db.execute("UPDATE chat_visits SET ip='8.8.8.8',ip_scope='public'")
        with patch.object(self.app.state.geolocator, "lookup", return_value=location) as lookup:
            data = (await self.first.get(self.agent_path, headers={"CF-IPCity": "Spoofed"})).json()
            self.assertEqual(data["visitor"]["geolocation"], location)
            self.assertEqual(data["visitor"]["bot_ip"], "8.8.8.8")
            lookup.assert_called_once_with("8.8.8.8")
            lookup.reset_mock()
            self.assertNotIn("visitor", (await self.customer.get(self.path)).json())
            outsider = await self.extra_agent("Lokasi Luar Grup", groups=["group-b"])
            self.assertEqual((await outsider.get(self.agent_path)).status_code, 404)
            lookup.assert_not_called()
        for field in ({"geolocation": location}, {"visit": {"geolocation": location}}):
            response = await self.customer.post("/api/customer/chats", headers=self.headers,
                json={"brand": "group-a", "name": "Uji", "login_id": "uji", "category": "Pertanyaan umum", **field})
            self.assertEqual(response.status_code, 422)
        response = await self.customer.get("/static/world-map.svg")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/svg+xml", response.headers["content-type"])

    async def test_visitor_ipv4_ipv6_classification_and_local_connection(self):
        from fastapi import Request
        from visitor import connection_info

        for address, expected in (
            ("127.0.0.1", "loopback"), ("::1", "loopback"),
            ("::ffff:127.0.0.1", "loopback"),
            ("10.0.0.2", "non_public"), ("100.64.0.1", "non_public"),
            ("169.254.1.1", "non_public"), ("192.0.2.5", "non_public"),
            ("224.0.0.1", "non_public"), ("ff02::1", "non_public"),
            ("fec0::1", "non_public"), ("4000::1", "non_public"),
            ("1.1.1.1", "public"), ("2606:4700:4700::1111", "public"),
            ("::ffff:1.1.1.1", "public"),
        ):
            with self.subTest(address=address):
                request = Request({"type": "http", "client": (address, 1234), "headers": []})
                self.assertEqual(connection_info(request)[1], expected)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("::1", 1234)),
            base_url="http://[::1]:8890") as client:
            response = await client.post("/api/customer/chats", headers=self.headers, json={
                "brand": "group-a", "name": "IPv6 Uji", "login_id": "ipv6", "category": "Pertanyaan umum"})
            self.assertEqual(response.status_code, 200)
            detail = (await self.first.get("/api/agent/chats/" + response.json()["chat_id"])).json()
            self.assertEqual(detail["visitor"]["ip"], "::1")
            self.assertIsNone(detail["visitor"]["bot_ip"])
            identity = response.json()
            resumed = await self.customer.get("/api/customer/chats/" + identity["chat_id"],
                headers={"Authorization": "Bearer " + identity["token"]})
            self.assertEqual(resumed.status_code, 200)
            changed = (await self.first.get("/api/agent/chats/" + identity["chat_id"])).json()["visitor"]
            self.assertEqual(changed["ip"], "127.0.0.1")
            self.assertEqual(changed["first_seen_at"], detail["visitor"]["first_seen_at"])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("1.1.1.1", 1234)),
            base_url="http://127.0.0.1:8890") as client:
            self.assertEqual((await client.get("/api/widgets")).status_code, 403)

    async def test_visitor_observation_persistence_and_legacy_migration(self):
        store = self.app.state.store
        initial = (await self.first.get(self.agent_path)).json()["visitor"]
        with store.connect() as db:
            activity = tuple(db.execute("SELECT updated_at,last_message_at FROM chats WHERE id=?",
                                        (self.path.rsplit("/", 1)[-1],)).fetchone())
        with patch("app.now", return_value="2099-01-01T00:00:00+00:00"):
            self.assertEqual((await self.customer.get(
                self.path, headers={"User-Agent": "Browser Resumed/2"})).status_code, 200)
        observed = (await self.first.get(self.agent_path)).json()["visitor"]
        self.assertEqual(observed["first_seen_at"], initial["first_seen_at"])
        self.assertEqual(observed["last_seen_at"], "2099-01-01T00:00:00+00:00")
        self.assertEqual(observed["user_agent"], "Browser Resumed/2")
        with store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT updated_at,last_message_at FROM chats WHERE id=?",
                (self.path.rsplit("/", 1)[-1],)).fetchone()), activity)
        backup = Path(self.directory.name) / "visitor-backup.sqlite3"
        store.backup(backup)
        for path in (store.path, backup):
            restored = create_app(path)
            with restored.state.store.connect() as db:
                record = dict(db.execute("SELECT * FROM chat_visits").fetchone())
                self.assertEqual(record["ip"], observed["ip"])
                self.assertEqual(record["last_seen_at"], observed["last_seen_at"])
        with store.connect() as db:
            db.execute("DROP TABLE chat_visits")
        restored = create_app(store.path)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restored, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890", cookies=self.first.cookies) as client:
            self.assertIsNone((await client.get(self.agent_path)).json()["visitor"])
            self.assertEqual((await client.get(self.path,
                headers={"Authorization": "Bearer wrong"})).status_code, 404)
            with restored.state.store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_visits").fetchone()[0], 0)
            with patch("app.now", return_value="2099-02-01T00:00:00+00:00"):
                response = await client.get(self.path, headers=dict(self.customer.headers))
            self.assertEqual(response.status_code, 200)
            visitor = (await client.get(self.agent_path)).json()["visitor"]
            self.assertEqual(visitor["first_seen_at"], "2099-02-01T00:00:00+00:00")

    async def test_dynamic_group_widget_and_server_bound_routing(self):
        admin = await self.extra_agent("Admin Grup", role="admin")
        self.assertEqual((await self.first.put("/api/admin/groups/vip", headers=self.headers,
            json={"name": "VIP Support"})).status_code, 403)
        self.assertEqual((await admin.put("/api/admin/groups/vip", headers=self.headers,
            json={"name": "VIP Support"})).status_code, 200)
        config = {"title": "Bantuan VIP", "greeting": "Silakan isi data untuk memulai.",
                  "group_id": "vip", "select_group": False, "allowed_groups": [],
                  "categories": ["Pertanyaan umum", "Bantuan VIP"], "category_required": True}
        self.assertEqual((await admin.put("/api/admin/widgets/vip-site", headers=self.headers,
            json=config)).status_code, 200)
        form = (await self.customer.get("/api/widgets/vip-site")).json()
        self.assertEqual(form["group_id"], "vip")
        self.assertFalse(form["select_group"])
        payload = {"widget_id": "vip-site", "name": "Uji VIP", "login_id": "vip-uji",
                   "category": "Bantuan VIP"}
        for change in ({"group_id": "group-a"}, {"brand": "group-a"}, {"category": "General"}):
            self.assertEqual((await self.customer.post("/api/customer/chats", headers=self.headers,
                json={**payload, **change})).status_code, 422)
        created = await self.customer.post("/api/customer/chats", headers=self.headers, json=payload)
        self.assertEqual(created.status_code, 200)
        path = "/api/agent/chats/" + created.json()["chat_id"]
        detail = (await admin.get(path)).json()
        self.assertEqual((detail["brand"], detail["group_name"], detail["widget_id"]),
                         ("vip", "VIP Support", "vip-site"))
        self.assertEqual((await self.first.get(path)).status_code, 404)
        vip = await self.extra_agent("Agen VIP", groups=["vip"])
        await vip.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        self.assertEqual((await vip.get(path)).json()["agent_id"], (await vip.get("/api/agent/me")).json()["id"])
        config["group_id"] = "group-a"
        await admin.put("/api/admin/widgets/vip-site", headers=self.headers, json=config)
        self.assertEqual((await vip.get(path)).json()["group_id"], "vip")
        next_chat = await self.customer.post("/api/customer/chats", headers=self.headers, json=payload)
        next_path = "/api/agent/chats/" + next_chat.json()["chat_id"]
        self.assertEqual((await self.first.get(next_path)).json()["group_id"], "group-a")
        restarted = create_app(self.app.state.store.path)
        self.assertEqual(restarted.state.store.widget("vip-site")["categories"], config["categories"])
        self.assertIn("vip", [group["id"] for group in restarted.state.store.groups()])

    async def test_team_groups_create_edit_and_delete_keep_chat_history(self):
        admin = await self.extra_agent("Admin Tim", role="admin")
        member = await self.extra_agent("Agen Tim", groups=["cs"])
        await self.extra_agent("Bot Tim", role="bot", groups=["group-a"])
        with self.app.state.store.connect() as db:
            ids = {row["name"]: row["id"] for row in db.execute("SELECT id,name FROM agents")}
        body = {"name": "Tim QA", "members": [ids["Agen Tim"]]}
        self.assertEqual((await self.first.post("/api/admin/groups", headers=self.headers, json=body)).status_code, 403)
        for invalid in ({**body, "members": []}, {**body, "members": [ids["Bot Tim"]]},
                        {**body, "members": ["tidak-ada"]}):
            self.assertEqual((await admin.post("/api/admin/groups", headers=self.headers,
                json=invalid)).status_code, 422)
        created = await admin.post("/api/admin/groups", headers=self.headers, json=body)
        self.assertEqual(created.json(), {"ok": True, "id": "tim-qa"})
        self.assertEqual((await admin.post("/api/admin/groups", headers=self.headers,
            json=body)).status_code, 422)
        self.assertIn("tim-qa", (await member.get("/api/agent/me")).json()["groups"])
        self.assertEqual((await admin.put("/api/admin/groups/tim-qa/definition", headers=self.headers,
            json={"name": "Tim QA Baru", "members": [ids["Agen Tim"], ids["Admin Tim"]]})).status_code, 200)
        path, identity = await self.extra_chat("tim-qa")
        deleted = await admin.delete("/api/admin/groups/tim-qa", headers=self.headers)
        self.assertEqual(deleted.status_code, 409)
        self.assertIn("belum ditutup", deleted.json()["detail"])
        customer_path = "/api/customer/chats/" + identity["chat_id"]
        self.assertEqual((await self.customer.post(customer_path + "/close", headers={
            **self.headers, "Authorization": "Bearer " + identity["token"],
            "X-Chat-Thread": identity["thread_id"]})).status_code, 200)
        self.assertEqual((await admin.delete("/api/admin/groups/tim-qa", headers=self.headers)).status_code, 200)
        self.assertNotIn("tim-qa", [group["id"] for group in self.app.state.store.groups()])
        self.assertNotIn("tim-qa", (await member.get("/api/agent/me")).json()["groups"])
        self.assertEqual((await admin.get(path)).json()["group_name"], "Tim QA Baru")
        self.assertEqual((await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "brand": "tim-qa", "name": "Pelanggan", "login_id": "x", "category": "General"})).status_code, 422)
        for response in (await admin.delete("/api/admin/groups/tim-qa", headers=self.headers),
                         await admin.put("/api/admin/groups/tim-qa/definition", headers=self.headers, json=body)):
            self.assertEqual(response.status_code, 404)
        self.assertEqual((await admin.put("/api/admin/groups/tim-qa", headers=self.headers,
            json={"name": "Dipulihkan"})).status_code, 422)
        self.assertEqual((await admin.post("/api/admin/groups", headers=self.headers,
            json={"name": "Tim QA", "members": [ids["Agen Tim"]]})).json()["id"], "tim-qa-2")
        for protected in ("group-a", "cs"):
            response = await admin.delete("/api/admin/groups/" + protected, headers=self.headers)
            self.assertEqual(response.status_code, 409)
        self.assertIn("agen AI", (await admin.delete("/api/admin/groups/group-a", headers=self.headers)).json()["detail"])
        self.assertIn("satu-satunya pilihan", (await admin.delete("/api/admin/groups/cs", headers=self.headers)).json()["detail"])
        await admin.put("/api/admin/groups/qa-site", headers=self.headers, json={"name": "QA Site"})
        widget = {**(await admin.get("/api/admin/config")).json()["widgets"][0], "id": "qa-site", "group_id": "qa-site",
                  "select_group": False, "allowed_groups": []}
        self.assertEqual((await admin.put("/api/admin/widgets/qa-site", headers=self.headers, json=widget)).status_code, 200)
        self.assertEqual((await self.customer.get("/widget/qa-site")).status_code, 200)
        self.assertEqual((await admin.delete("/api/admin/groups/qa-site", headers=self.headers)).status_code, 200)
        for page in ("/widget/qa-site", "/chat/qa-site", "/api/widgets/qa-site"):
            self.assertEqual((await self.customer.get(page)).status_code, 404)
        self.assertNotIn("qa-site", [item["id"] for item in (await admin.get("/api/admin/config")).json()["widgets"]])
        self.assertEqual((await self.customer.post("/api/customer/chats", headers=self.headers, json={
            "widget_id": "qa-site", "name": "Pelanggan", "login_id": "x", "category": "General"})).status_code, 422)
        await admin.put("/api/admin/groups/ai-only", headers=self.headers, json={"name": "AI saja"})
        with self.app.state.store.connect() as db:
            db.execute("INSERT INTO agent_groups VALUES (?, 'ai-only')", (ids["Bot Tim"],))
        response = await admin.delete("/api/admin/groups/ai-only", headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertIn("agen AI", response.json()["detail"])

    async def test_general_form_requires_allowed_group_but_category_is_optional(self):
        form = (await self.customer.get("/api/widgets/general")).json()
        self.assertTrue(form["select_group"])
        self.assertFalse(form["category_required"])
        self.assertEqual([group["id"] for group in form["groups"]], ["cs"])
        payload = {"widget_id": "general", "name": "Uji General", "login_id": "general-uji", "category": ""}
        for change in ({}, {"group_id": "group-a"}, {"group_id": "cs", "category": "Tidak dikenal"}):
            self.assertEqual((await self.customer.post("/api/customer/chats", headers=self.headers,
                json={**payload, **change})).status_code, 422)
        response = await self.customer.post("/api/customer/chats", headers=self.headers,
            json={**payload, "group_id": "cs"})
        self.assertEqual(response.status_code, 200)
        with self.app.state.store.connect() as db:
            row = db.execute("SELECT brand, category FROM chats WHERE id=?", (response.json()["chat_id"],)).fetchone()
            self.assertEqual(tuple(row), ("cs", ""))
        html = (await self.customer.get("/widget/group-a")).text
        self.assertNotIn('id="brand"', html)
        self.assertIn('id="group-field"', html)
        preview = (await self.customer.get("/")).text
        self.assertIn("preview.js", preview)
        self.assertEqual((await self.customer.get("/api/widgets/not-found")).status_code, 404)

    async def test_admin_policy_and_widget_configuration_are_validated_and_persisted(self):
        admin = await self.extra_agent("Admin Konfigurasi", role="admin")
        first = (await self.first.get("/api/agent/me")).json()
        self.assertEqual((await self.first.get("/api/admin/config")).status_code, 403)
        self.assertEqual((await admin.put("/api/admin/groups/invalid id", headers=self.headers,
            json={"name": "Tidak valid"})).status_code, 422)
        for policy in ({"groups": ["unknown"], "chat_limit": 10}, {"groups": [], "chat_limit": 10},
                       {"groups": ["cs"], "chat_limit": 0}):
            self.assertEqual((await admin.put("/api/admin/agents/" + first["id"], headers=self.headers,
                json=policy)).status_code, 422)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 200)
        widget = (await self.customer.get("/api/widgets/group-a")).json()
        config = {key: widget[key] for key in ("title", "greeting", "group_id", "select_group",
                                               "allowed_groups", "categories", "category_required")}
        for change in ({"group_id": "unknown"}, {"select_group": True, "allowed_groups": []},
                       {"allowed_groups": ["unknown"], "select_group": True},
                       {"categories": []}, {"categories": ["Pertanyaan umum", " Pertanyaan umum "]}):
            self.assertEqual((await admin.put("/api/admin/widgets/group-a", headers=self.headers,
                json={**config, **change})).status_code, 422)
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        response = await admin.put("/api/admin/agents/" + first["id"], headers=self.headers,
            json={"groups": ["cs"], "chat_limit": 7})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 401)
        with self.app.state.store.connect() as db:
            row = db.execute("SELECT accepting, chat_limit FROM agents WHERE id=?", (first["id"],)).fetchone()
            self.assertEqual(tuple(row), (0, 7))
            self.assertEqual(db.execute("SELECT agent_id FROM chats WHERE id=?",
                (self.agent_path.split("/")[-1],)).fetchone()[0], first["id"])
        config["greeting"] = "Pembuka uji yang diperbarui."
        await admin.put("/api/admin/widgets/group-a", headers=self.headers, json=config)
        restarted = create_app(self.app.state.store.path)
        self.assertEqual(restarted.state.store.widget("group-a")["greeting"], config["greeting"])
        self.assertEqual(restarted.state.store.widget("group-a")["group_id"], "group-a")
        general = restarted.state.store.widget("general")
        general_config = {key: general[key] for key in config}
        general_config.update(select_group=False, allowed_groups=[])
        restarted.state.store.save_widget("general", **general_config)
        again = create_app(self.app.state.store.path)
        self.assertEqual(again.state.store.widget("general")["allowed_groups"], [])

    async def test_image_authorization_and_limits(self):
        image = b"\x89PNG\r\n\x1a\n" + b"test-image"
        response = await self.customer.post(self.path + "/files", headers=self.headers, content=image)
        self.assertEqual(response.status_code, 200)
        event_id = response.json()["event_id"]
        self.assertEqual((await self.customer.get(self.path + "/files/" + event_id)).content, image)
        self.assertEqual((await self.first.get(self.agent_path + "/files/" + event_id)).content, image)
        response = await self.customer.get(self.path, headers={"Authorization": "Bearer wrong"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual((await self.customer.post(
            self.path + "/files", headers=self.headers, content=b"not an image")).status_code, 415)
        self.assertEqual((await self.customer.post(
            self.path + "/files", headers=self.headers, content=b"x" * (MAX_ATTACHMENT + 1))).status_code, 413)

    async def test_local_and_cross_origin_restrictions(self):
        response = await self.first.post(self.agent_path + "/claim")
        self.assertEqual(response.status_code, 403)
        response = await self.first.post(self.agent_path + "/claim",
                                         headers={**self.headers, "Origin": "https://example.com"})
        self.assertEqual(response.status_code, 403)
        response = await self.first.get("/api/agent/chats", headers={"Host": "example.com"})
        self.assertEqual(response.status_code, 403)
        remote = httpx.ASGITransport(app=self.app, client=("192.0.2.1", 1234))
        async with httpx.AsyncClient(transport=remote, base_url="http://127.0.0.1:8890") as client:
            self.assertEqual((await client.get("/")).status_code, 403)

    async def test_persistence_and_logout(self):
        response = await self.customer.post(
            self.path + "/messages", headers=self.headers, json={"text": "Pesan tersimpan"})
        self.assertEqual(response.status_code, 200)
        restarted = create_app(self.app.state.store.path)
        transport = httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8890",
                                    headers={"Authorization": self.customer.headers["Authorization"]}) as client:
            data = (await client.get(self.path)).json()
            self.assertIn("Pesan tersimpan", [event["content"] for event in data["events"]])
        self.assertEqual((await self.first.post("/api/agent/logout", headers=self.headers)).status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/chats")).status_code, 401)

    async def test_message_retry_is_atomic_and_rejects_changed_payload(self):
        headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        responses = await asyncio.gather(*[
            self.customer.post(self.path + "/messages", headers=headers, json={"text": "Sekali saja"})
            for _ in range(2)
        ])
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(responses[0].json(), responses[1].json())
        events = (await self.customer.get(self.path)).json()["events"]
        self.assertEqual(sum(event["content"] == "Sekali saja" for event in events), 1)
        message = next(event for event in events if event["content"] == "Sekali saja")
        self.assertEqual(message["client_request_id"], headers["Idempotency-Key"])
        self.assertEqual(message["id"], responses[0].json()["event_id"])
        self.assertTrue(all("client_request_id" not in event
                            for event in (await self.first.get(self.agent_path)).json()["events"]))
        changed = await self.customer.post(self.path + "/messages", headers=headers, json={"text": "Berbeda"})
        self.assertEqual(changed.status_code, 409)

    async def test_agent_retry_after_transfer_and_private_scope(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        sent = await self.first.post(self.agent_path + "/messages?private=true", headers=headers,
                                     json={"text": "Catatan tetap internal"})
        target = (await self.second.get("/api/agent/me")).json()
        await self.first.post(self.agent_path + "/transfer", headers=self.headers,
                              json={"agent_id": target["id"]})
        retry = await self.first.post(self.agent_path + "/messages?private=true", headers=headers,
                                      json={"text": "Catatan tetap internal"})
        self.assertEqual(retry.json(), sent.json())
        changed = await self.first.post(self.agent_path + "/messages", headers=headers,
                                        json={"text": "Catatan tetap internal"})
        self.assertEqual(changed.status_code, 409)
        self.assertNotIn("Catatan tetap internal",
                         [e["content"] for e in (await self.customer.get(self.path)).json()["events"]])

    async def test_agent_request_id_is_visible_only_to_sender_and_concurrent_retry_is_atomic(self):
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        messages = []
        for private in (False, True):
            headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
            text = "Catatan sintetis" if private else "Balasan sintetis"
            endpoint = self.agent_path + "/messages" + ("?private=true" if private else "")
            responses = await asyncio.gather(*[
                self.first.post(endpoint, headers=headers, json={"text": text}) for _ in range(2)
            ])
            self.assertTrue(all(response.status_code == 200 for response in responses))
            self.assertEqual(responses[0].json(), responses[1].json())
            messages.append((responses[0].json()["event_id"], headers["Idempotency-Key"], private))

        sender = (await self.first.get(self.agent_path)).json()["events"]
        other = (await self.second.get(self.agent_path)).json()["events"]
        customer = (await self.customer.get(self.path)).json()["events"]
        for event_id, request_id, private in messages:
            own = [event for event in sender if event["id"] == event_id]
            self.assertEqual(len(own), 1)
            self.assertEqual(own[0]["client_request_id"], request_id)
            other_event = next(event for event in other if event["id"] == event_id)
            self.assertNotIn("client_request_id", other_event)
            customer_events = [event for event in customer if event["id"] == event_id]
            if private:
                self.assertEqual(customer_events, [])
            else:
                self.assertEqual(len(customer_events), 1)
                self.assertNotIn("client_request_id", customer_events[0])

    async def test_offline_transfer_does_not_change_owner_and_heartbeat_recovers(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        target = (await self.second.get("/api/agent/me")).json()
        with self.app.state.store.connect() as db:
            db.execute("UPDATE sessions SET last_seen=0 WHERE agent_id=?", (target["id"],))
        statuses = (await self.first.get("/api/agent/agents")).json()
        self.assertFalse(next(a for a in statuses if a["id"] == target["id"])["online"])
        transfer = await self.first.post(self.agent_path + "/transfer", headers=self.headers,
                                         json={"agent_id": target["id"]})
        self.assertEqual(transfer.status_code, 409)
        owner = (await self.first.get(self.agent_path)).json()["agent_id"]
        self.assertEqual(owner, (await self.first.get("/api/agent/me")).json()["id"])
        await self.second.get("/api/agent/me")
        transfer = await self.first.post(self.agent_path + "/transfer", headers=self.headers,
                                         json={"agent_id": target["id"]})
        self.assertEqual(transfer.status_code, 200)

    async def test_successful_logins_do_not_lock_out_agents_or_reset_other_accounts(self):
        for _ in range(4):
            self.assertIsNone(self.app.state.store.login("Tidak Ada", "salah"))
        for _ in range(35):
            token = self.app.state.store.login("Agen A", "password-ujian-a")
            self.assertIsNotNone(token)
        self.assertIsNone(self.app.state.store.login("Tidak Ada", "salah"))
        from storage import LoginLimited
        with self.assertRaises(LoginLimited):
            self.app.state.store.login("Tidak Ada", "salah")

    async def test_inbox_reads_do_not_repeat_the_running_background_routing_sweep(self):
        async with self.app.router.lifespan_context(self.app):
            with patch("app.asyncio.to_thread", wraps=asyncio.to_thread) as run:
                response = await self.first.get("/api/agent/inbox")
                self.assertEqual(response.status_code, 200, response.text)
                run.assert_not_called()

    async def test_routing_confirmation_does_not_wait_for_another_background_sweep(self):
        async with self.app.router.lifespan_context(self.app):
            with patch("app.available_agent", side_effect=AssertionError("routing sweep must stay in the worker")):
                response = await self.first.post("/api/agent/routing", headers=self.headers,
                                                 json={"accepting": True})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {"accepting": True})
            self.assertEqual((await self.first.get("/api/agent/me")).json()["accepting"], 1)

    async def test_login_limit_survives_app_restart(self):
        for _ in range(5):
            response = await self.customer.post("/api/agent/login", headers=self.headers,
                json={"name": "Tidak Ada", "password": "salah"})
            self.assertEqual(response.status_code, 401)
        restarted = create_app(self.app.state.store.path)
        transport = httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8890") as client:
            blocked = await client.post("/api/agent/login", headers=self.headers,
                json={"name": "TIDAK ADA", "password": "salah"})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.headers["retry-after"], "900")
        with self.app.state.store.connect() as db:
            db.execute("UPDATE login_attempts SET attempted_at=0")
        recovered = await self.customer.post("/api/agent/login", headers=self.headers,
            json={"name": "Tidak Ada", "password": "salah"})
        self.assertEqual(recovered.status_code, 401)

    async def test_admin_resets_only_the_selected_accounts_login_failures_without_revoking_sessions(self):
        admin = await self.extra_agent("Login admin", role="admin")
        target = (await self.first.get("/api/agent/me")).json()["id"]
        route = f"/api/admin/agents/{target}/login-attempts"
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET accepting=1 WHERE id=?", (target,))
            before = tuple(db.execute(
                "SELECT salt,password_hash,role,accepting,security_version,suspended,ai_identity "
                "FROM agents WHERE id=?", (target,)).fetchone())
        for _ in range(5):
            self.assertIsNone(self.app.state.store.login("AGEN A", "wrong", "synthetic-ip"))
        with self.assertRaisesRegex(ValueError, "15 menit"):
            self.app.state.store.login("Agen A", "password-ujian-a", "synthetic-ip")
        self.assertIsNone(self.app.state.store.login("Agen A", "wrong", "other-synthetic-ip"))
        self.assertIsNone(self.app.state.store.login("Agen B", "wrong", "synthetic-ip"))
        self.assertEqual((await self.first.delete(route, headers=self.headers)).status_code, 403)
        self.assertEqual((await self.customer.delete(route, headers=self.headers)).status_code, 401)
        self.assertEqual((await admin.delete(route)).status_code, 403)
        reset = await admin.delete(route, headers=self.headers)
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(reset.json(), {"ok": True, "cleared_attempts": 6})
        with self.app.state.store.connect() as db:
            self.assertEqual(tuple(db.execute(
                "SELECT salt,password_hash,role,accepting,security_version,suspended,ai_identity "
                "FROM agents WHERE id=?", (target,)).fetchone()), before)
            self.assertEqual([tuple(row) for row in db.execute("SELECT name FROM login_attempts")], [("agen b",)])
        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 200)
        self.assertIsNotNone(self.app.state.store.login("Agen A", "password-ujian-a", "synthetic-ip"))
        self.assertEqual((await admin.delete(route, headers=self.headers)).json()["cleared_attempts"], 0)
        self.assertEqual((await admin.delete(
            "/api/admin/agents/missing/login-attempts", headers=self.headers)).status_code, 404)

    async def test_login_reset_allows_admin_self_but_preserves_ip_limit_and_suspension(self):
        admin = await self.extra_agent("Login admin", role="admin")
        identity = (await admin.get("/api/agent/me")).json()["id"]
        self.assertIsNone(self.app.state.store.login("Login admin", "wrong", "synthetic-ip"))
        self.assertEqual((await admin.delete(
            f"/api/admin/agents/{identity}/login-attempts", headers=self.headers)).status_code, 200)
        target = (await self.first.get("/api/agent/me")).json()["id"]
        for _ in range(30):
            self.assertIsNone(self.app.state.store.login("Unknown " + str(_), "wrong", "synthetic-ip"))
        self.assertEqual((await admin.delete(
            f"/api/admin/agents/{target}/login-attempts", headers=self.headers)).status_code, 200)
        with self.assertRaisesRegex(ValueError, "15 menit"):
            self.app.state.store.login("Agen A", "password-ujian-a", "synthetic-ip")
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET suspended=1 WHERE id=?", (target,))
        self.assertIsNone(self.app.state.store.login("Agen A", "wrong", "other-synthetic-ip"))
        self.assertEqual((await admin.delete(
            f"/api/admin/agents/{target}/login-attempts", headers=self.headers)).status_code, 200)
        self.assertIsNone(self.app.state.store.login("Agen A", "password-ujian-a", "other-synthetic-ip"))
        bot = await self.extra_agent("Login bot", role="bot", groups=["group-a"])
        bot_id = (await bot.get("/api/agent/me")).json()["id"]
        self.assertEqual((await admin.delete(
            f"/api/admin/agents/{bot_id}/login-attempts", headers=self.headers)).status_code, 403)

    async def test_image_retry_and_backup_restore(self):
        headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        image = b"\x89PNG\r\n\x1a\n" + b"test-image"
        first = await self.customer.post(self.path + "/files", headers=headers, content=image)
        second = await self.customer.post(self.path + "/files", headers=headers, content=image)
        self.assertEqual(first.json(), second.json())
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET accepting=1")
        backup = Path(self.directory.name) / "backup.sqlite3"
        self.app.state.store.backup(backup)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            self.app.state.store.backup(backup)
        restored = create_app(backup)
        with restored.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_groups").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT SUM(accepting) FROM agents").fetchone()[0], 0)
        transport = httpx.ASGITransport(app=restored, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8890",
                                    headers={"Authorization": self.customer.headers["Authorization"]},
                                    cookies=self.first.cookies) as client:
            file = await client.get(self.path + "/files/" + first.json()["event_id"])
            self.assertEqual(file.content, image)
            self.assertEqual((await client.get("/api/agent/me")).status_code, 401)
            retry = await client.post(self.path + "/files", headers=headers, content=image)
            self.assertEqual(retry.json(), first.json())

    async def test_media_process_shares_file_auth_and_retry_without_running_routing(self):
        from app import create_media_app

        with self.assertRaisesRegex(RuntimeError, "CHAT_MEDIA_ONLY"):
            create_media_app()
        headers = {**await self.interaction_headers(), "Idempotency-Key": str(uuid.uuid4())}
        media = create_app(self.app.state.store.path,
                           postgres_config=self.app.state.store.postgres_config, media_only=True)
        transport = httpx.ASGITransport(app=media, client=("127.0.0.1", 1234))
        content = b"\x00\x00\x00\x14ftypisom\x00\x00\x00\x00isom" + b"synthetic-video"
        with patch("app.agent_status_change", side_effect=AssertionError("Media tidak boleh menjalankan routing")), \
             patch("app.ChangeFeed.start", side_effect=AssertionError("Media tidak boleh membuka LISTEN")):
            async with media.router.lifespan_context(media), httpx.AsyncClient(
                    transport=transport, base_url=str(self.customer.base_url),
                    headers={"Authorization": self.customer.headers["Authorization"]}) as client:
                self.assertIsNone(media.state.change_feed)
                self.assertEqual((await client.get("/_internal/media-health")).status_code, 204)
                for path in ("/agent", "/api/agent/me", self.path, "/api/machine/chats"):
                    self.assertEqual((await client.get(path)).status_code, 404)
                uploaded = await client.post(self.path + "/files", headers=headers, content=content)
                self.assertEqual(uploaded.status_code, 200, uploaded.text)
                event_id = uploaded.json()["event_id"]
                download = self.path + "/files/" + event_id
                partial = await client.get(download, headers={"Range": "bytes=4-11"})
                self.assertEqual((partial.status_code, partial.content), (206, content[4:12]))
                self.assertEqual((await client.post(
                    self.path + "/files", headers={**headers, "Origin": "https://other.example"},
                    content=content)).status_code, 403)
                self.assertEqual((await client.get(download, headers={"Authorization": "Bearer invalid"})).status_code, 404)
                client.headers.pop("Authorization")
                client.cookies.update(self.first.cookies)
                agent_file = self.agent_path + "/files/" + event_id
                self.assertEqual((await client.get(agent_file)).content, content)
        retried = await self.customer.post(self.path + "/files", headers=headers, content=content)
        self.assertEqual(retried.json(), uploaded.json())
        await self.first.post("/api/agent/logout", headers=self.headers)
        async with httpx.AsyncClient(transport=transport, base_url=str(self.first.base_url),
                                     cookies=client.cookies) as revoked:
            self.assertEqual((await revoked.get(agent_file)).status_code, 401)

    async def test_slow_attachment_transaction_does_not_block_the_event_loop(self):
        from app import attachment_type

        headers = {**await self.interaction_headers(), "Idempotency-Key": str(uuid.uuid4())}
        prepared, started = threading.Event(), threading.Event()
        observed = []
        connect = self.app.state.store.connect

        def prepare(*args, **kwargs):
            mime = attachment_type(*args, **kwargs)
            prepared.set()
            return mime

        def slow_connect():
            if prepared.is_set():
                observed.append(time.perf_counter())
                started.set()
                time.sleep(0.2)
            return connect()

        async def heartbeat():
            while not started.is_set():
                await asyncio.sleep(0.002)
            return time.perf_counter()

        with patch("app.attachment_type", side_effect=prepare), \
             patch.object(self.app.state.store, "connect", side_effect=slow_connect):
            upload, heartbeat_at = await asyncio.gather(
                self.customer.post(self.path + "/files", headers=headers,
                                   content=b"\x89PNG\r\n\x1a\nsynthetic"),
                heartbeat())
        self.assertEqual(upload.status_code, 200, upload.text)
        self.assertLess(heartbeat_at - observed[0], 0.1, "Transaksi upload memblokir event loop")

    async def test_baseline_database_is_upgraded_without_losing_sessions(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post(self.agent_path + "/messages", headers=self.headers,
                               json={"text": "Respons sebelum metadata role"})
        with self.app.state.store.connect() as db:
            db.execute("DROP VIEW machine_presence_grants")
            db.execute("DROP INDEX IF EXISTS inbox_unread")
            db.execute("ALTER TABLE sessions DROP COLUMN last_seen")
            db.execute("ALTER TABLE events DROP COLUMN sender_role")
            db.execute("DROP TABLE agent_groups")
            for column in ("role", "accepting", "chat_limit", "last_assigned_at"):
                db.execute(f"ALTER TABLE agents DROP COLUMN {column}")
            for column in ("last_message_at", "assigned_at", "first_response_at"):
                db.execute(f"ALTER TABLE chats DROP COLUMN {column}")
        restarted = create_app(self.app.state.store.path)
        token = self.first.cookies.get("agent_session")
        user = restarted.state.store.agent(token)
        self.assertEqual(user["name"], "Agen A")
        self.assertEqual(user["role"], "agent")
        self.assertEqual(set(user["groups"]), {"group-a", "group-b", "group-c"})
        self.assertFalse(user["accepting"])
        with restarted.state.store.connect() as db:
            chat = db.execute("SELECT * FROM chats").fetchone()
            self.assertEqual(chat["agent_id"], user["id"])
            self.assertIsNotNone(chat["first_response_at"])
            self.assertGreater(chat["last_message_at"], 0)
            self.assertEqual(db.execute("SELECT sender_role FROM events WHERE kind='message'").fetchone()[0],
                             "legacy")

    async def test_supervise_inbox_only_lists_assigned_other_agents_in_allowed_groups(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        active, active_identity = await self.extra_chat()
        inactive, inactive_identity = await self.extra_chat()
        for path in (active, inactive):
            self.assertEqual((await self.second.post(path + "/claim", headers=self.headers)).status_code, 200)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE chats SET status='inactive' WHERE id=?", (inactive_identity["chat_id"],))
        await self.extra_chat()
        foreign, _ = await self.extra_chat("group-b")
        foreign_agent = await self.extra_agent("Agen luar grup", groups=["group-b"])
        await foreign_agent.post(foreign + "/claim", headers=self.headers)
        closed, _ = await self.extra_chat()
        await self.second.post(closed + "/claim", headers=self.headers)
        await self.second.post(closed + "/close", headers=self.headers)
        response = await self.first.get("/api/agent/inbox", params={"scope": "supervise", "limit": 1})
        self.assertEqual(response.status_code, 200)
        first = response.json()
        second = (await self.first.get("/api/agent/inbox", params={"scope": "supervise", "limit": 1, "offset": 1})).json()
        self.assertEqual(first["total"], 2)
        self.assertEqual({item["id"] for item in first["items"] + second["items"]},
                         {active_identity["chat_id"], inactive_identity["chat_id"]})
        self.assertEqual((await self.first.get("/api/agent/inbox", params={"scope": "supervise", "owner": "mine"})).json()["total"], 0)
        self.assertEqual((await self.first.get("/api/agent/inbox", params={"scope": "invalid"})).status_code, 422)
        detail = (await self.first.get(active)).json()
        self.assertEqual((await self.first.post(active + "/close", headers=self.headers)).status_code, 409)
        self.assertEqual((await self.first.get(active)).json()["agent_id"], detail["agent_id"])

    async def test_inbox_search_filters_pagination_and_private_preview_are_scoped(self):
        for _ in range(3):
            await self.extra_chat()
        foreign, identity = await self.extra_chat("group-b")
        await self.customer.post("/api/customer/chats/" + identity["chat_id"] + "/messages",
            headers={**self.headers, "Authorization": "Bearer " + identity["token"]},
            json={"text": "rahasia-lintas-brand"})
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post(self.agent_path + "/messages", headers=self.headers, json={"text": "Balasan publik"})
        await self.first.post(self.agent_path + "/messages?private=true", headers=self.headers,
                               json={"text": "Catatan private 100%_uji"})
        first = (await self.first.get("/api/agent/inbox?limit=2")).json()
        second = (await self.first.get("/api/agent/inbox?limit=2&offset=2")).json()
        self.assertEqual(first["total"], 4)
        self.assertEqual(len({chat["id"] for chat in first["items"] + second["items"]}), 4)
        self.assertNotIn(identity["chat_id"], [chat["id"] for chat in first["items"] + second["items"]])
        self.assertEqual(first["counts"], {"open": 4, "closed": 0, "queued": 3, "mine": 1})
        search = (await self.first.get("/api/agent/inbox", params={"q": "100%_uji"})).json()
        self.assertEqual([chat["id"] for chat in search["items"]], [self.agent_path.split("/")[-1]])
        self.assertEqual(search["items"][0]["preview"], "Balasan publik")
        self.assertEqual((await self.first.get("/api/agent/inbox", params={"q": "rahasia-lintas-brand"})).json()["total"], 0)
        self.assertEqual((await self.first.get("/api/agent/inbox?owner=mine")).json()["total"], 1)
        self.assertEqual((await self.first.get("/api/agent/inbox?status=queued")).json()["total"], 3)
        self.assertEqual((await self.first.get("/api/agent/inbox?brand=group-b")).json()["total"], 0)
        admin = await self.extra_agent("Admin Pencarian", role="admin")
        self.assertEqual((await admin.get("/api/agent/inbox?brand=group-b")).json()["items"][0]["id"],
                         foreign.split("/")[-1])
        await self.first.post(self.agent_path + "/close", headers=self.headers)
        self.assertEqual((await self.first.get("/api/agent/inbox?view=closed")).json()["total"], 1)
        for params in ({"limit": 101}, {"offset": -1}, {"status": "invalid"}, {"brand": "invalid"}):
            self.assertEqual((await self.first.get("/api/agent/inbox", params=params)).status_code, 422)

    async def test_inbox_cursor_is_scoped_and_keeps_equal_timestamp_pages_stable(self):
        for _ in range(5):
            await self.extra_chat()
        foreign, _ = await self.extra_chat("group-b")
        with self.app.state.store.connect() as db:
            db.execute("UPDATE chats SET updated_at='2026-01-01T00:00:00+00:00'")
        query = {"pagination": "cursor", "limit": 2}
        first = (await self.first.get("/api/agent/inbox", params=query)).json()
        found = [item["id"] for item in first["items"]]
        token = first["next_page_id"]
        added, _ = await self.extra_chat()
        while token:
            response = await self.first.get("/api/agent/inbox", params={**query, "page_id": token})
            self.assertEqual(response.status_code, 200, response.text)
            data = response.json()
            found.extend(item["id"] for item in data["items"])
            token = data["next_page_id"]
        self.assertEqual(len(found), 6)
        self.assertEqual(found, sorted(set(found), reverse=True))
        self.assertNotIn(foreign.rsplit("/", 1)[-1], found)
        self.assertNotIn(added.rsplit("/", 1)[-1], found)
        fresh = (await self.first.get("/api/agent/inbox", params=query)).json()
        self.assertEqual(fresh["items"][0]["id"], added.rsplit("/", 1)[-1])
        token = first["next_page_id"]
        for changed in ({"brand": "group-a"}, {"sort": "oldest"}, {"offset": 1},
                        {"pagination": "offset"}, {"page_id": "not-a-cursor"}):
            response = await self.first.get("/api/agent/inbox", params={**query, "page_id": token, **changed})
            self.assertEqual(response.status_code, 422)
        response = await self.second.get("/api/agent/inbox", params={**query, "page_id": token})
        self.assertEqual(response.status_code, 422)
        self.assertEqual((await self.first.get("/api/agent/inbox", params={
            **query, "sort": "oldest"})).json()["items"][0]["id"], min(found))

    async def test_inbox_conditional_reads_invalidate_on_messages_reads_and_scope_changes(self):
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        query = {"pagination": "cursor"}
        first = await self.first.get("/api/agent/inbox", params=query)
        etag = first.headers["etag"]
        unchanged = await self.first.get("/api/agent/inbox", params=query, headers={"If-None-Match": etag})
        self.assertEqual(unchanged.status_code, 304)
        self.assertEqual(unchanged.content, b"")
        self.assertEqual((await self.second.get("/api/agent/inbox", params=query,
            headers={"If-None-Match": etag})).status_code, 200)
        await self.customer.post(self.path + "/messages", headers=self.headers,
                                 json={"text": "needle!100%_sintetis"})
        changed = await self.first.get("/api/agent/inbox", params=query, headers={"If-None-Match": etag})
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed.headers["etag"], etag)
        self.assertEqual(changed.json()["items"][0]["unread_count"], 1)
        with self.app.state.store.connect() as db:
            event_id = db.execute("SELECT id FROM events WHERE chat_id=? AND kind='message' "
                                  "AND sender_role='customer' ORDER BY rowid DESC LIMIT 1",
                                  (self.path.rsplit("/", 1)[-1],)).fetchone()[0]
        read = await self.first.post(self.agent_path + "/read", headers=self.headers,
                                     json={"event_id": event_id})
        self.assertEqual(read.status_code, 200)
        seen = await self.first.get("/api/agent/inbox", params=query,
                                    headers={"If-None-Match": changed.headers["etag"]})
        self.assertEqual(seen.status_code, 200)
        self.assertEqual(seen.json()["items"][0]["unread_count"], 0)
        await self.first.post(self.agent_path + "/read", headers=self.headers, json={"event_id": event_id})
        self.assertEqual((await self.first.get("/api/agent/inbox", params=query,
            headers={"If-None-Match": seen.headers["etag"]})).status_code, 304)
        search = await self.first.get("/api/agent/inbox", params={**query, "q": "needle!100%_"})
        self.assertEqual(search.json()["total"], 1)
        agent_id = (await self.first.get("/api/agent/me")).json()["id"]
        with self.app.state.store.connect() as db:
            db.execute("DELETE FROM agent_groups WHERE agent_id=? AND brand='group-a'",
                       (agent_id,))
        restricted = await self.first.get("/api/agent/inbox", params=query,
                                          headers={"If-None-Match": seen.headers["etag"]})
        self.assertEqual(restricted.status_code, 200)
        self.assertEqual(restricted.json()["items"], [])
        self.assertEqual(restricted.json()["counts"]["open"], 0)

    async def test_inbox_unread_total_counts_own_messages_independent_of_filter_and_page(self):
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        sent = [(await self.customer.post(self.path + "/messages", headers=self.headers,
                                          json={"text": text})).json()["event_id"]
                for text in ("Pertama", "Kedua")]
        await self.extra_chat()
        query = {"pagination": "cursor", "limit": 1, "q": "tidak ditemukan"}
        first = await self.first.get("/api/agent/inbox", params=query)
        self.assertEqual(first.json()["unread_count"], 2)
        self.assertEqual(first.json()["items"], [])
        self.assertEqual((await self.second.get("/api/agent/inbox")).json()["unread_count"], 0)
        self.assertEqual((await self.first.post(self.agent_path + "/read", headers=self.headers,
                                               json={"event_id": sent[0]})).status_code, 200)
        changed = await self.first.get("/api/agent/inbox", params=query,
                                       headers={"If-None-Match": first.headers["etag"]})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()["unread_count"], 1)
        self.assertEqual((await self.first.post(self.agent_path + "/read", headers=self.headers,
                                               json={"event_id": sent[1]})).status_code, 200)
        self.assertEqual((await self.first.get("/api/agent/inbox")).json()["unread_count"], 0)

    async def test_inbox_summary_and_revision_rollback_with_chat_and_survive_reopen(self):
        before = await self.first.get("/api/agent/inbox?pagination=cursor")
        with self.assertRaisesRegex(RuntimeError, "synthetic rollback"):
            with self.app.state.store.connect() as db:
                db.begin_write()
                db.execute("UPDATE chats SET status='closed',brand='group-b' WHERE id=?",
                           (self.path.rsplit("/", 1)[-1],))
                raise RuntimeError("synthetic rollback")
        unchanged = await self.first.get("/api/agent/inbox?pagination=cursor",
                                          headers={"If-None-Match": before.headers["etag"]})
        self.assertEqual(unchanged.status_code, 304)
        store = self.app.state.store
        reopened = Store(store.path, postgres_config=store.postgres_config)
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT SUM(amount) FROM inbox_counts").fetchone()[0], 1)
        data = (await self.first.get("/api/agent/inbox?pagination=cursor")).json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["counts"]["open"], 1)

    async def test_archive_tag_choices_include_scoped_catalog_and_historical_tags(self):
        admin = await self.extra_agent("Admin Tag Arsip", role="admin")
        for group, name in (("__general__", "Shared"), ("group-a", "Support"),
                            ("group-a", "Old tag"), ("group-b", "Other group")):
            response = await admin.post(f"/api/admin/tags/{group}", headers=self.headers, json={"name": name})
            self.assertEqual(response.status_code, 200, response.text)
        thread = (await self.customer.get(self.path)).json()["current_thread_id"]
        response = await admin.put(self.agent_path + "/tags", headers=self.headers,
                                   json={"tag": "Old tag", "active": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.customer.post(self.path + "/close",
            headers={**self.headers, "X-Chat-Thread": thread})).status_code, 200)
        self.assertEqual((await admin.delete("/api/admin/tags/group-a/old%20tag",
                                             headers=self.headers)).status_code, 200)
        other_path, other = await self.extra_chat("group-b")
        self.assertEqual((await admin.put(other_path + "/tags", headers=self.headers,
                                          json={"tag": "Other group", "active": True})).status_code, 200)
        self.assertEqual((await self.customer.post("/api/customer/chats/" + other["chat_id"] + "/close",
            headers={**self.headers, "Authorization": "Bearer " + other["token"],
                     "X-Chat-Thread": other["thread_id"]})).status_code, 200)
        self.assertEqual((await admin.delete("/api/admin/tags/group-b/other%20group",
                                             headers=self.headers)).status_code, 200)
        response = await self.first.get("/api/agent/archive-tags")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({item["tag"] for item in response.json()["items"]}, {"support", "old tag", "shared"})
        self.assertEqual({item["tag"] for item in (await admin.get("/api/agent/archive-tags")).json()["items"]},
                         {"support", "old tag", "other group", "shared"})
        self.assertEqual((await self.customer.get("/api/agent/archive-tags")).status_code, 401)

    async def test_archive_search_returns_closed_visits_while_new_visit_is_open(self):
        first = (await self.first.get(self.agent_path)).json()
        first_thread = first["thread"]["id"]
        first_headers = {**self.headers, "X-Chat-Thread": first_thread}
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=first_headers)).status_code, 200)
        await self.customer.post(self.path + "/messages", headers=first_headers, json={"text": "pesan pertama"})
        self.assertEqual((await self.first.post(self.agent_path + "/close", headers=first_headers)).status_code, 200)
        resumed = await self.resume_chat()
        self.assertEqual(resumed.status_code, 200, resumed.text)
        second_thread = resumed.json()["thread_id"]
        second_headers = {**self.headers, "X-Chat-Thread": second_thread}
        self.assertEqual((await self.second.post(self.agent_path + "/claim", headers=second_headers)).status_code, 200)
        await self.customer.post(self.path + "/messages", headers=second_headers, json={"text": "pesan kedua"})
        self.assertEqual((await self.second.post(self.agent_path + "/close", headers=second_headers)).status_code, 200)
        resumed = await self.resume_chat(body={
            "brand": "group-a", "name": "Nama Terbaru", "login_id": "terbaru",
            "category": "Pertanyaan umum", "previous_thread_id": second_thread})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE threads SET created_at='2026-11-13T00:00:00+00:00' WHERE id IN (?,?)",
                       (first_thread, second_thread))
            db.execute("INSERT INTO thread_tags(thread_id,chat_id,tag) VALUES (?,?,?)",
                       (first_thread, first["id"], "tag-pertama"))
        legacy = (await self.first.get("/api/agent/inbox", params={"view": "closed", "q": first["id"]})).json()
        self.assertEqual(legacy["total"], 0)
        base = {"view": "closed", "archive_visits": True, "pagination": "cursor", "limit": 1}
        match = (await self.first.get("/api/agent/inbox", params={**base, "q": "test1"})).json()
        self.assertEqual(match["total"], 1)
        item = match["items"][0]
        self.assertEqual((item["id"], item["thread_id"], item["customer_name"]),
                         (first["id"], first_thread, "Pelanggan Uji"))
        self.assertEqual(item["status"], "closed")
        self.assertEqual(item["current_thread_id"], resumed.json()["thread_id"])
        detail = (await self.first.get(self.agent_path, params={"thread_id": item["thread_id"]})).json()
        self.assertEqual(detail["thread"]["id"], first_thread)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={**base, "q": "pesan kedua"})).json()["items"][0]["thread_id"], second_thread)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={**base, "q": "terbaru"})).json()["total"], 0)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={**base, "tag": "tag-pertama", "owner": "mine"})).json()["items"][0]["thread_id"], first_thread)
        self.assertEqual((await self.second.get("/api/agent/inbox",
            params={**base, "tag": "tag-pertama", "owner": "mine"})).json()["total"], 0)
        untagged = await self.first.get("/api/agent/inbox", params={**base, "untagged": True})
        self.assertEqual(untagged.json()["total"], 1)
        self.assertEqual(untagged.json()["items"][0]["thread_id"], second_thread)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={**base, "untagged": True, "owner": "mine"})).json()["total"], 0)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={**base, "untagged": True, "tag": "tag-pertama"})).status_code, 422)
        all_visits = (await self.first.get("/api/agent/inbox", params={**base, "q": first["id"]})).json()
        self.assertEqual((await self.first.get("/api/agent/inbox", params={
            **base, "q": first["id"], "page_id": all_visits["next_page_id"], "untagged": True})).status_code, 422)
        next_page = (await self.first.get("/api/agent/inbox",
            params={**base, "q": first["id"], "page_id": all_visits["next_page_id"]})).json()
        self.assertEqual(all_visits["total"], 2)
        self.assertEqual({all_visits["items"][0]["thread_id"], next_page["items"][0]["thread_id"]},
                         {first_thread, second_thread})
        other = await self.extra_agent("Agen Grup Lain", groups=["group-b"])
        self.assertEqual((await other.get("/api/agent/inbox",
            params={**base, "q": first["id"]})).json()["total"], 0)
        self.assertEqual((await other.get("/api/agent/inbox",
            params={**base, "untagged": True})).json()["total"], 0)

    async def test_archive_dates_sorting_and_count_filters_are_scoped(self):
        closed = [(self.agent_path, self.agent_path.rsplit("/", 1)[-1])]
        for _ in range(3):
            path, identity = await self.extra_chat()
            closed.append((path, identity["chat_id"]))
        for index, (path, _) in enumerate(closed):
            client = self.first if index == 0 else self.second
            self.assertEqual((await client.post(path + "/claim", headers=self.headers)).status_code, 200)
            self.assertEqual((await client.post(path + "/close", headers=self.headers)).status_code, 200)
        admin = await self.extra_agent("Admin Arsip", role="admin")
        foreign, foreign_identity = await self.extra_chat("group-b")
        await admin.post(foreign + "/claim", headers=self.headers)
        await admin.post(foreign + "/close", headers=self.headers)
        starts = ["2026-11-13T00:00:00+00:00", "2026-11-13T23:59:59+00:00",
                  "2026-11-12T23:59:59+00:00", "2026-11-14T00:00:00+00:00"]
        with self.app.state.store.connect() as db:
            for (_, chat_id), started in zip(closed, starts):
                db.execute("UPDATE chats SET created_at='2020-01-01T00:00:00+00:00' WHERE id=?", (chat_id,))
                db.execute("UPDATE threads SET created_at=? WHERE chat_id=?", (started, chat_id))
            db.execute("UPDATE threads SET login_id='foreign-archive-only' WHERE chat_id=?",
                       (foreign_identity["chat_id"],))
        all_chats = (await self.first.get("/api/agent/inbox", params={"view": "closed"})).json()
        self.assertEqual(all_chats["total"], 4)
        self.assertEqual(all_chats["counts"]["closed"], 4)
        self.assertEqual([item["id"] for item in all_chats["items"]],
                         [closed[index][1] for index in (3, 1, 0, 2)])
        query = {"view": "closed", "archive_visits": True, "date_from": "2026-11-13T07:00:00+07:00",
                 "date_to": "2026-11-14T07:00:00+07:00", "limit": 1}
        first = (await self.first.get("/api/agent/inbox", params=query)).json()
        second = (await self.first.get("/api/agent/inbox", params={**query, "offset": 1})).json()
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["counts"]["closed"], 4)
        self.assertEqual([item["id"] for item in first["items"] + second["items"]],
                         [closed[1][1], closed[0][1]])
        self.assertEqual(first["items"][0]["started_at"], starts[1])
        oldest = (await self.first.get("/api/agent/inbox", params={**query, "sort": "oldest"})).json()
        self.assertEqual(oldest["items"][0]["id"], closed[0][1])
        mine = (await self.first.get("/api/agent/inbox", params={**query, "owner": "mine"})).json()
        self.assertEqual(mine["total"], 1)
        self.assertEqual(mine["items"][0]["id"], closed[0][1])
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={**query, "brand": "group-b"})).json()["total"], 0)
        self.assertEqual((await self.first.get("/api/agent/inbox",
            params={"view": "closed", "archive_visits": True, "q": "foreign-archive-only"})).json()["total"], 0)
        self.assertEqual((await admin.get("/api/agent/inbox",
            params={"view": "closed", "archive_visits": True, "q": "foreign-archive-only"})).json()["total"], 1)
        for invalid in ({"sort": "invalid"}, {"date_from": "not-a-date"},
                        {"date_from": "2026-11-13T00:00:00"},
                        {"date_from": "2026-11-14T00:00:00Z", "date_to": "2026-11-13T00:00:00Z"},
                        {"date_from": "2026-11-13T00:00:00Z", "date_to": "2026-11-13T00:00:00Z"}):
            self.assertEqual((await self.first.get("/api/agent/inbox",
                params={"view": "closed", **invalid})).status_code, 422)

    async def test_notification_cursor_is_bounded_and_excludes_private_foreign_and_other_owners(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        baseline = (await self.first.get("/api/agent/updates")).json()
        self.assertEqual(baseline["events"], [])
        chat_id = self.agent_path.split("/")[-1]
        with self.app.state.store.connect() as db:
            timestamp = db.execute("SELECT created_at FROM chats WHERE id=?", (chat_id,)).fetchone()[0]
            thread_id = db.execute("SELECT current_thread_id FROM chats WHERE id=?", (chat_id,)).fetchone()[0]
            db.executemany(
                "INSERT INTO events (id, chat_id, author, kind, content, private, created_at, sender_role,thread_id) "
                "VALUES (?, ?, 'Pelanggan Uji', 'message', 'Pesan sintetis', 0, ?, 'customer',?)",
                [(str(uuid.uuid4()), chat_id, timestamp, thread_id) for _ in range(105)])
            for role, private in (("agent", 0), ("agent", 1), ("system", 1)):
                db.execute(
                    "INSERT INTO events (id,chat_id,author,kind,content,private,created_at,sender_role,thread_id) "
                    "VALUES (?, ?, 'Agen A', 'message', 'Internal', ?, ?, ?, ?)",
                    (str(uuid.uuid4()), chat_id, private, timestamp, role, thread_id))
        await self.extra_chat("group-b")
        batch = (await self.first.get("/api/agent/updates", params={"after": baseline["cursor"]})).json()
        self.assertEqual(len(batch["events"]), 100)
        remaining = (await self.first.get("/api/agent/updates", params={"after": batch["cursor"]})).json()
        self.assertEqual(len(remaining["events"]), 5)
        self.assertEqual(len({event["id"] for event in batch["events"] + remaining["events"]}), 105)
        self.assertTrue(all(event["chat_id"] == chat_id for event in batch["events"] + remaining["events"]))
        self.assertTrue(all("content" not in event for event in batch["events"]))
        self.assertEqual((await self.first.get("/api/agent/updates",
            params={"after": remaining["cursor"]})).json()["events"], [])
        other_path, other_identity = await self.extra_chat()
        await self.second.post(other_path + "/claim", headers=self.headers)
        await self.customer.post("/api/customer/chats/" + other_identity["chat_id"] + "/messages",
            headers={**self.headers, "Authorization": "Bearer " + other_identity["token"]},
            json={"text": "Pesan untuk agen lain"})
        self.assertEqual((await self.first.get("/api/agent/updates",
            params={"after": remaining["cursor"]})).json()["events"], [])

    async def test_empty_notification_baseline_detects_first_chat(self):
        empty = create_app(Path(self.directory.name) / "empty.sqlite3")
        empty.state.store.create_agent("Agen Kosong", "password-ujian-kosong", groups=["group-a"])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=empty, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890",
        ) as client:
            await client.post("/api/agent/login", headers=self.headers,
                              json={"name": "Agen Kosong", "password": "password-ujian-kosong"})
            baseline = (await client.get("/api/agent/updates")).json()
            self.assertEqual(baseline["cursor"], 0)
            created = await client.post("/api/customer/chats", headers=self.headers, json={
                "brand": "group-a", "name": "Uji Pertama", "login_id": "id-uji",
                "category": "Pertanyaan umum"})
            updates = (await client.get("/api/agent/updates?after=0")).json()
            self.assertEqual([event["chat_id"] for event in updates["events"]], [created.json()["chat_id"]])
            self.assertEqual(updates["events"][0]["category"], "queue")

    async def test_notification_updates_deliver_current_assignment_only_to_its_owner(self):
        baseline = (await self.first.get("/api/agent/updates")).json()["cursor"]
        second_baseline = (await self.second.get("/api/agent/updates")).json()["cursor"]
        path, identity = await self.extra_chat()
        queued = (await self.first.get("/api/agent/updates", params={"after": baseline})).json()
        self.assertEqual([item["category"] for item in queued["events"]], ["queue"])
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        with self.app.state.store.connect() as db:
            row = db.execute("SELECT * FROM chats WHERE id=?", (identity["chat_id"],)).fetchone()
            assign(db, row, {"id": first_id, "name": "Agen A"}, time.time(), "Chat ditugaskan otomatis ke Agen A.")
        assigned = (await self.first.get("/api/agent/updates", params={"after": queued["cursor"]})).json()
        self.assertEqual([item["category"] for item in assigned["events"]], ["assignment"])
        self.assertEqual((await self.second.get("/api/agent/updates",
            params={"after": second_baseline})).json()["events"], [])
        transfer = await self.first.post(path + "/transfer", headers=self.headers, json={"agent_id": second_id})
        self.assertEqual(transfer.status_code, 200, transfer.text)
        received = (await self.second.get("/api/agent/updates", params={"after": second_baseline})).json()
        self.assertEqual([item["category"] for item in received["events"]], ["assignment"])
        self.assertEqual((await self.first.get("/api/agent/updates",
            params={"after": assigned["cursor"]})).json()["events"], [])

    async def test_takeover_does_not_notify_the_new_owner_about_an_old_assignment(self):
        baseline = (await self.second.get("/api/agent/updates")).json()["cursor"]
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        with self.app.state.store.connect() as db:
            row = db.execute("SELECT * FROM chats WHERE id=?", (self.agent_path.split("/")[-1],)).fetchone()
            assign(db, row, {"id": first_id, "name": "Agen A"}, time.time(), "Chat ditugaskan otomatis ke Agen A.")
        await self.first.post("/api/agent/logout", headers=self.headers)
        takeover = await self.second.post(self.agent_path + "/takeover", headers=self.headers)
        self.assertEqual(takeover.status_code, 200, takeover.text)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE routing_history SET occurred_at=(SELECT occurred_at FROM routing_history "
                       "WHERE chat_id=? AND agent_id=? ORDER BY id DESC LIMIT 1) WHERE chat_id=?",
                       (self.agent_path.split("/")[-1], first_id, self.agent_path.split("/")[-1]))
        updates = (await self.second.get("/api/agent/updates", params={"after": baseline})).json()
        self.assertEqual(updates["events"], [])

    async def test_status_heartbeat_and_session_refresh_skip_the_global_write_lock(self):
        store = self.app.state.store
        if store.postgres_config is None:
            self.skipTest("Lock tulis global hanya ada pada PostgreSQL HA")
        ids = [(await client.get("/api/agent/me")).json()["id"] for client in (self.first, self.second)]
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            async with self.app.router.lifespan_context(self.app):
                await asyncio.sleep(1.3)
                clock.return_value = base + 16
                holder = store.connect()
                db = holder.__enter__()
                try:
                    db.begin_write()
                    started = time.monotonic()
                    me = await self.first.get("/api/agent/me")
                    elapsed = time.monotonic() - started
                    await asyncio.sleep(1.3)
                finally:
                    holder.__exit__(None, None, None)
        self.assertEqual(me.status_code, 200, me.text)
        self.assertLess(elapsed, 0.9)
        expected = datetime.fromtimestamp(base + 16, timezone.utc).isoformat()
        with store.connect() as db:
            for agent_id in ids:
                latest = db.execute("SELECT observed_until FROM agent_status_history WHERE agent_id=? "
                                    "ORDER BY id DESC LIMIT 1", (agent_id,)).fetchone()
                self.assertEqual(latest["observed_until"], expected)
            self.assertEqual(db.execute("SELECT MAX(last_seen) FROM sessions WHERE agent_id=?",
                                        (ids[0],)).fetchone()[0], base + 16)

    async def test_status_heartbeats_are_aligned_into_one_write_per_interval(self):
        ids = [(await client.get("/api/agent/me")).json()["id"] for client in (self.first, self.second)]
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            async with self.app.router.lifespan_context(self.app):
                await asyncio.sleep(1.3)
                with self.app.state.store.connect() as db:
                    # Agen kedua tercatat 7 detik lebih awal: heartbeat bergiliran sebelum diselaraskan.
                    db.execute("UPDATE agent_status_history SET observed_until=? WHERE agent_id=? AND id="
                               "(SELECT MAX(id) FROM agent_status_history WHERE agent_id=?)",
                               (datetime.fromtimestamp(base - 7, timezone.utc).isoformat(), ids[1], ids[1]))
                    rows = db.execute("SELECT COUNT(*) FROM agent_status_history").fetchone()[0]
                clock.return_value = base + 9
                await asyncio.sleep(1.3)
                with self.app.state.store.connect() as db:
                    observed = {row[0]: row[1] for row in db.execute(
                        "SELECT agent_id,MAX(observed_until) FROM agent_status_history GROUP BY agent_id")}
        expected = datetime.fromtimestamp(base + 9, timezone.utc).isoformat()
        self.assertEqual(observed[ids[0]], expected)
        self.assertEqual(observed[ids[1]], expected)
        with self.app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_status_history").fetchone()[0], rows)

    async def test_busy_write_lock_returns_retryable_503_without_closing_the_chat(self):
        store = self.app.state.store
        if store.postgres_config is None:
            self.skipTest("Lock tulis global hanya ada pada PostgreSQL HA")
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)
        holder = store.connect()
        db = holder.__enter__()
        try:
            db.begin_write()
            started = time.monotonic()
            busy = await self.first.post(self.agent_path + "/close", headers=self.headers)
            elapsed = time.monotonic() - started
        finally:
            holder.__exit__(None, None, None)
        self.assertEqual(busy.status_code, 503, busy.text)
        self.assertEqual(busy.headers.get("x-chat-retry"), "safe")
        self.assertLess(elapsed, 3)
        self.assertNotEqual((await self.customer.get(self.path)).json()["status"], "closed")
        self.assertEqual((await self.first.post(self.agent_path + "/close", headers=self.headers)).status_code, 200)

    async def test_busy_write_after_a_committed_write_is_not_marked_safe_to_retry(self):
        import app as app_module
        from database import LockUnavailable

        store = self.app.state.store
        if store.postgres_config is None:
            self.skipTest("Pelacakan commit hanya berlaku pada PostgreSQL HA")
        self.assertEqual((await self.first.post(self.agent_path + "/claim", headers=self.headers)).status_code, 200)

        def commit_then_busy(db, chat):
            with store.connect() as other:
                other.execute("UPDATE chats SET customer_name=customer_name WHERE id=?", (chat["id"],))
            raise LockUnavailable({"C": "55P03", "M": "synthetic lock timeout"})

        with patch.object(app_module, "finish_thread", side_effect=commit_then_busy):
            busy = await self.first.post(self.agent_path + "/close", headers=self.headers)
        self.assertEqual(busy.status_code, 503, busy.text)
        self.assertIsNone(busy.headers.get("x-chat-retry"))

    async def test_brand_form_validation_and_sender_role_do_not_depend_on_display_name(self):
        for change in ({"login_id": " "}, {"category": "Akun"}, {"category": ""}):
            invalid = await self.customer.post("/api/customer/chats", headers=self.headers, json={
                "brand": "group-a", "name": "Uji", "login_id": "id-uji", "category": "Pertanyaan umum", **change})
            self.assertEqual(invalid.status_code, 422)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE chats SET customer_name='Agen A'")
        await self.customer.post(self.path + "/messages", headers=self.headers, json={"text": "Dari pelanggan"})
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        await self.first.post(self.agent_path + "/messages", headers=self.headers, json={"text": "Dari agen"})
        await self.first.post(self.agent_path + "/messages?private=true", headers=self.headers,
                               json={"text": "Dari internal"})
        detail = (await self.first.get(self.agent_path)).json()
        self.assertEqual([(event["content"], event["sender_role"]) for event in detail["events"]
                          if event["kind"] == "message"],
                         [("Dari pelanggan", "customer"), ("Dari agen", "agent"), ("Dari internal", "agent")])
        customer = (await self.customer.get(self.path)).json()
        self.assertNotIn("Dari internal", [event["content"] for event in customer["events"]])

    async def test_group_scope_covers_details_messages_files_and_transfers(self):
        foreign = await self.extra_agent("Agen Tambang", groups=["group-b"])
        admin = await self.extra_agent("Admin Uji", role="admin")
        path, identity = await self.extra_chat("group-b")
        customer_path = "/api/customer/chats/" + identity["chat_id"]
        headers = {**self.headers, "Authorization": "Bearer " + identity["token"],
                   "Idempotency-Key": str(uuid.uuid4())}
        image = b"\x89PNG\r\n\x1a\n" + b"test-image"
        uploaded = await self.customer.post(customer_path + "/files", headers=headers, content=image)
        file_path = path + "/files/" + uploaded.json()["event_id"]
        self.assertNotIn(identity["chat_id"], [c["id"] for c in (
            await self.first.get("/api/agent/chats")).json()])
        self.assertEqual((await self.first.get(path)).status_code, 404)
        self.assertEqual((await self.first.get(file_path)).status_code, 404)
        for action, body in (("claim", {}), ("takeover", {}), ("close", {}),
                             ("transfer", {"agent_id": (await self.second.get("/api/agent/me")).json()["id"]}),
                             ("messages", {"text": "Dilarang"})):
            self.assertEqual((await self.first.post(
                path + "/" + action, headers=self.headers, json=body)).status_code, 404)
        self.assertEqual((await self.first.post(path + "/files", headers=self.headers,
                                               content=image)).status_code, 404)
        self.assertEqual((await foreign.get(file_path)).content, image)
        self.assertEqual((await admin.get(path)).status_code, 200)
        self.assertEqual((await admin.get(file_path)).content, image)
        self.assertEqual((await admin.post("/api/agent/routing", headers=self.headers,
                                          json={"accepting": True})).status_code, 422)
        self.assertEqual((await foreign.post(path + "/claim", headers=self.headers)).status_code, 200)
        target = (await self.first.get("/api/agent/me")).json()
        self.assertEqual((await foreign.post(path + "/transfer", headers=self.headers,
                                            json={"agent_id": target["id"]})).status_code, 422)
        visible = (await self.first.get("/api/agent/agents")).json()
        self.assertNotIn("Agen Tambang", [a["name"] for a in visible])

    async def test_assignment_respects_accepting_groups_capacity_and_atomic_claims(self):
        first = (await self.first.get("/api/agent/me")).json()
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET chat_limit=1")
        other_path, _ = await self.extra_chat()
        responses = await asyncio.gather(*[
            self.first.post(path + "/claim", headers=self.headers) for path in (self.agent_path, other_path)
        ])
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        owned_path = (self.agent_path, other_path)[next(i for i, r in enumerate(responses) if r.status_code == 200)]
        queued_path = other_path if owned_path == self.agent_path else self.agent_path
        self.assertEqual((await self.first.get(queued_path)).json()["status"], "queued")
        await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        self.assertEqual((await self.first.get(queued_path)).json()["status"], "queued")
        await self.second.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        second = (await self.second.get("/api/agent/me")).json()
        self.assertEqual((await self.first.get(queued_path)).json()["agent_id"], second["id"])
        foreign_path, _ = await self.extra_chat("group-b")
        self.assertEqual((await self.second.get(foreign_path)).status_code, 404)
        await self.first.post(owned_path + "/close", headers=self.headers)
        next_path, _ = await self.extra_chat()
        self.assertEqual((await self.first.get(next_path)).json()["agent_id"], first["id"])
        await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": False})
        await self.first.post(next_path + "/close", headers=self.headers)
        paused_path, _ = await self.extra_chat()
        self.assertEqual((await self.first.get(paused_path)).json()["status"], "queued")
        await self.second.post("/api/agent/logout", headers=self.headers)
        with self.app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT accepting FROM agents WHERE id=?",
                                        (second["id"],)).fetchone()[0], 0)

    async def test_ai_assignment_priority_and_capacity_fallback(self):
        for client in (self.first, self.second):
            await client.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        bot = await self.extra_agent("AI Uji", role="bot", groups=["group-a"], chat_limit=2)
        bot_id = (await bot.get("/api/agent/me")).json()["id"]
        await bot.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        bot_paths = []
        for _ in range(2):
            path, _ = await self.extra_chat()
            self.assertEqual((await self.first.get(path)).json()["agent_id"], bot_id)
            bot_paths.append(path)
        path, _ = await self.extra_chat()
        fallback = (await self.first.get(path)).json()
        self.assertEqual(fallback["status"], "active")
        self.assertNotEqual(fallback["agent_id"], bot_id)
        await bot.post(bot_paths[0] + "/close", headers=self.headers)
        path, _ = await self.extra_chat()
        self.assertEqual((await self.first.get(path)).json()["agent_id"], bot_id)

    async def test_unavailable_ai_falls_back_to_accepting_human_or_waits(self):
        await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        human_id = (await self.first.get("/api/agent/me")).json()["id"]
        bot = await self.extra_agent("AI Cadangan", role="bot", groups=["group-a"])
        bot_id = (await bot.get("/api/agent/me")).json()["id"]
        for reason in ("off", "offline", "wrong_group"):
            with self.subTest(reason=reason):
                await bot.get("/api/agent/me")
                await bot.post("/api/agent/routing", headers=self.headers,
                               json={"accepting": reason != "off"})
                with self.app.state.store.connect() as db:
                    if reason == "offline":
                        db.execute("UPDATE sessions SET last_seen=0 WHERE agent_id=?", (bot_id,))
                    elif reason == "wrong_group":
                        db.execute("UPDATE agent_groups SET brand='group-b' WHERE agent_id=?", (bot_id,))
                path, _ = await self.extra_chat()
                self.assertEqual((await self.first.get(path)).json()["agent_id"], human_id)
        await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": False})
        path, _ = await self.extra_chat()
        waiting = (await self.first.get(path)).json()
        self.assertEqual(waiting["status"], "queued")
        self.assertIsNone(waiting["agent_id"])
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agent_groups SET brand='group-a' WHERE agent_id=?", (bot_id,))
        await bot.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
        self.assertEqual((await self.first.get(path)).json()["agent_id"], bot_id)

    async def test_supervise_note_and_online_takeover_preserve_ownership_and_privacy(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        owner = (await self.first.get("/api/agent/me")).json()["id"]
        supervisor = (await self.second.get("/api/agent/me")).json()["id"]
        thread = (await self.first.get(self.agent_path)).json()["current_thread_id"]
        headers = {**self.headers, "X-Chat-Thread": thread}
        self.assertEqual((await self.second.post(self.agent_path + "/messages?private=true", headers=self.headers,
                                                json={"text": "Tanpa thread"})).status_code, 409)
        note_headers = {**headers, "Idempotency-Key": str(uuid.uuid4())}
        note = await self.second.post(self.agent_path + "/messages?private=true", headers=note_headers,
                                      json={"text": "Catatan supervisi sintetis"})
        self.assertEqual(note.status_code, 200, note.text)
        duplicate = await self.second.post(self.agent_path + "/messages?private=true", headers=note_headers,
                                           json={"text": "Catatan supervisi sintetis"})
        self.assertEqual(duplicate.json(), note.json())
        detail = (await self.first.get(self.agent_path)).json()
        self.assertEqual(sum(e["content"] == "Catatan supervisi sintetis" for e in detail["events"]), 1)
        written = next(e for e in detail["events"] if e["content"] == "Catatan supervisi sintetis")
        self.assertTrue(written["private"])
        self.assertEqual(written["author_id"], supervisor)
        self.assertEqual(detail["agent_id"], owner)
        self.assertNotIn("Catatan supervisi sintetis", (await self.customer.get(self.path)).text)
        self.assertEqual((await self.second.post(self.agent_path + "/messages", headers=headers,
                                                json={"text": "Tidak boleh"})).status_code, 409)
        endpoint = self.agent_path + "/supervise-takeover"
        self.assertEqual((await self.second.post(endpoint, headers=self.headers,
                                                json={"owner_id": owner})).status_code, 409)
        outsider = await self.extra_agent("Agen luar", groups=["group-b"])
        self.assertEqual((await outsider.post(endpoint, headers=headers, json={"owner_id": owner})).status_code, 404)
        self.assertEqual((await outsider.post(self.agent_path + "/messages?private=true",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"text": "Tidak boleh"})).status_code, 404)
        self.assertEqual((await self.second.post(endpoint, headers=headers,
                                                json={"owner_id": "stale"})).status_code, 409)
        response = await self.second.post(endpoint, headers=headers, json={"owner_id": owner})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], supervisor)
        self.assertEqual((await self.first.post(self.agent_path + "/messages", headers=headers,
                                               json={"text": "Balasan terlambat"})).status_code, 409)

    async def test_supervise_transfer_validates_snapshot_scope_and_destination_without_takeover(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        before = (await self.first.get(self.agent_path)).json()
        owner = before["agent_id"]
        supervisor = (await self.second.get("/api/agent/me")).json()["id"]
        target = await self.extra_agent("Penerima supervisi", groups=["group-a"])
        target_id = (await target.get("/api/agent/me")).json()["id"]
        outsider = await self.extra_agent("Luar supervisi", groups=["group-b"])
        outsider_id = (await outsider.get("/api/agent/me")).json()["id"]
        headers = {**self.headers, "X-Chat-Thread": before["current_thread_id"]}
        endpoint = self.agent_path + "/transfer"
        body = {"owner_id": owner, "agent_id": target_id, "note": "Catatan transfer supervisi sintetis"}
        for client, request_headers, payload, expected in (
            (self.second, self.headers, body, 409),
            (self.second, {**headers, "X-Chat-Thread": "stale"}, body, 409),
            (self.second, headers, {**body, "owner_id": "stale"}, 409),
            (outsider, headers, body, 404),
            (self.second, headers, {"agent_id": target_id}, 409),
            (self.second, headers, {**body, "agent_id": owner}, 422),
            (self.second, headers, {**body, "agent_id": outsider_id}, 422),
            (self.second, headers, {**body, "group_id": "group-c"}, 422),
        ):
            with self.subTest(payload=payload, expected=expected):
                result = await client.post(endpoint, headers=request_headers, json=payload)
                self.assertEqual(result.status_code, expected, result.text)
                detail = (await self.first.get(self.agent_path)).json()
                self.assertEqual(detail["agent_id"], owner)
                self.assertEqual(detail["events"], before["events"])
        with self.app.state.store.connect() as db:
            db.execute("UPDATE sessions SET last_seen=0 WHERE agent_id=?", (target_id,))
        self.assertEqual((await self.second.post(endpoint, headers=headers, json=body)).status_code, 409)
        await target.get("/api/agent/me")
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET chat_limit=0 WHERE id=?", (target_id,))
        self.assertEqual((await self.second.post(endpoint, headers=headers, json=body)).status_code, 409)
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET chat_limit=20 WHERE id=?", (target_id,))
        result = await self.second.post(endpoint, headers=headers, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        detail = (await self.first.get(self.agent_path)).json()
        self.assertEqual(detail["agent_id"], target_id)
        self.assertEqual(detail["current_thread_id"], before["current_thread_id"])
        self.assertFalse(any("diambil alih" in e["content"] for e in detail["events"]))
        note = next(e for e in detail["events"] if e["content"] == body["note"])
        self.assertTrue(note["private"])
        self.assertEqual(note["author_id"], supervisor)
        audit = next(e for e in detail["events"] if "Transfer melalui supervisi" in e["content"])
        self.assertTrue(audit["private"])
        public = (await self.customer.get(self.path)).json()["events"]
        self.assertFalse(any(e["content"] in {note["content"], audit["content"]} for e in public))
        self.assertEqual((await self.first.post(self.agent_path + "/messages", headers=headers,
                                               json={"text": "Balasan pemilik lama"})).status_code, 409)
        self.assertEqual((await self.second.post(endpoint, headers=headers, json=body)).status_code, 409)

    async def test_supervise_transfer_to_group_queues_without_taking_ownership(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        before = (await self.first.get(self.agent_path)).json()
        supervisor = (await self.second.get("/api/agent/me")).json()["id"]
        with self.app.state.store.connect() as db:
            db.execute("INSERT INTO agent_groups VALUES (?,?)", (supervisor, "group-c"))
        response = await self.second.post(self.agent_path + "/transfer",
            headers={**self.headers, "X-Chat-Thread": before["current_thread_id"]},
            json={"owner_id": before["agent_id"], "group_id": "group-c", "note": "Pindah grup"})
        self.assertEqual(response.status_code, 200, response.text)
        detail = (await self.second.get(self.agent_path)).json()
        self.assertEqual(detail["brand"], "group-c")
        self.assertEqual(detail["status"], "queued")
        self.assertIsNone(detail["agent_id"])
        self.assertEqual(detail["current_thread_id"], before["current_thread_id"])
        note = next(e for e in detail["events"] if e["content"] == "Pindah grup")
        self.assertTrue(note["private"])
        self.assertEqual(note["author_id"], supervisor)
        self.assertTrue(next(e for e in detail["events"] if "Transfer melalui supervisi" in e["content"])["private"])

    async def test_offline_takeover_is_explicit_atomic_and_audited(self):
        await self.first.post(self.agent_path + "/claim", headers=self.headers)
        owner = (await self.first.get("/api/agent/me")).json()["id"]
        self.assertEqual((await self.second.post(self.agent_path + "/takeover",
                                                headers=self.headers)).status_code, 409)
        admin = await self.extra_agent("Admin Alih", role="admin")
        with self.app.state.store.connect() as db:
            db.execute("UPDATE sessions SET last_seen=0 WHERE agent_id=(SELECT id FROM agents WHERE name='Agen A')")
        unchanged = (await self.second.get(self.agent_path)).json()
        self.assertEqual(unchanged["agent_id"], owner)
        results = await asyncio.gather(*[
            client.post(self.agent_path + "/takeover", headers=self.headers) for client in (self.second, admin)
        ])
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        detail = (await self.second.get(self.agent_path)).json()
        audit = [e for e in detail["events"] if "diambil alih" in e["content"]]
        self.assertEqual(len(audit), 1)
        self.assertTrue(audit[0]["private"])
        self.assertFalse(any("diambil alih" in e["content"] for e in (
            await self.customer.get(self.path)).json()["events"]))

    async def test_first_response_deadline_does_not_count_notes_or_customer_messages(self):
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            await self.first.post(self.agent_path + "/claim", headers=self.headers)
            owner = (await self.first.get("/api/agent/me")).json()["id"]
            await self.second.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
            clock.return_value = base + 50
            await self.second.get("/api/agent/me")
            await self.first.post(self.agent_path + "/messages?private=true", headers=self.headers,
                                   json={"text": "Masih diperiksa"})
            clock.return_value = base + 59.999
            await self.customer.post(self.path + "/messages", headers=self.headers, json={"text": "Halo?"})
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], owner)
            clock.return_value = base + 60
            replacement = (await self.second.get(self.agent_path)).json()
            target = (await self.second.get("/api/agent/me")).json()["id"]
            self.assertEqual(replacement["agent_id"], target)
            clock.return_value = base + 70
            self.assertEqual((await self.second.post(self.agent_path + "/messages", headers=self.headers,
                                                     json={"text": "Halo, saya bantu"})).status_code, 200)
            clock.return_value = base + 300
            self.assertEqual((await self.second.get(self.agent_path)).json()["agent_id"], target)

    async def test_all_timed_out_agents_are_eligible_again_at_two_minute_cooldown_boundary(self):
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            ids = [(await client.get("/api/agent/me")).json()["id"] for client in (self.first, self.second)]
            for client in (self.first, self.second):
                self.assertEqual((await client.post("/api/agent/routing", headers=self.headers,
                    json={"accepting": True})).status_code, 200)

            async def check(offset):
                clock.return_value = base + offset
                with self.app.state.store.connect() as db:
                    db.execute("UPDATE sessions SET last_seen=?", (base + offset,))
                return (await self.customer.get(self.path)).json()

            self.assertEqual((await check(60))["agent_id"], ids[1])
            self.assertEqual((await check(120))["status"], "queued")
            with self.app.state.store.connect() as db:
                expiries = {row["agent_id"]: row["retry_at"] for row in db.execute("SELECT * FROM response_timeouts")}
            self.assertEqual(expiries, {ids[0]: base + 180, ids[1]: base + 240})
            create_app(self.app.state.store.path)
            self.assertIsNone((await check(179.999))["agent_id"])
            self.assertEqual((await check(180))["agent_id"], ids[0])

    async def test_idle_maintenance_and_recent_session_heartbeat_skip_the_write_lock(self):
        from database import SQLiteConnection
        run, captured = asyncio.to_thread, {}

        async def capture(function, *args, **kwargs):
            captured.setdefault(function.__name__, function)
            return await run(function, *args, **kwargs)

        with patch("app.asyncio.to_thread", side_effect=capture):
            async with self.app.router.lifespan_context(self.app):
                pass
        maintain, writes = captured["maintain"], []
        original = SQLiteConnection.begin_write

        def counting(connection):
            writes.append(1)
            return original(connection)

        def history():
            with self.app.state.store.connect() as db:
                return db.execute("SELECT COUNT(*),MAX(observed_until) FROM agent_status_history").fetchone()

        base = time.time()
        with patch.object(SQLiteConnection, "begin_write", counting):
            with patch("app.time.time", return_value=base):
                maintain()
            rows, observed = history()
            for offset, expected_writes in ((5, 0), (14, 0), (16, 0)):
                writes.clear()
                with patch("app.time.time", return_value=base + offset):
                    maintain()
                self.assertEqual(len(writes), expected_writes, offset)
            self.assertEqual(history()[0], rows)
            self.assertGreater(history()[1], observed)
            token = self.first.cookies["agent_session"]
            self.app.state.store.heartbeat(token)
            writes.clear()
            self.app.state.store.heartbeat(token)
            self.assertEqual(writes, [])
            with self.app.state.store.connect() as db:
                db.execute("UPDATE sessions SET last_seen=0")
            self.app.state.store.heartbeat(token)
            self.assertEqual(writes, [])
            self.assertTrue(self.app.state.store.agent(token))

    async def test_customer_typing_and_visitor_heartbeat_do_not_queue_behind_the_write_lock(self):
        from database import SQLiteConnection
        writes, original = [], SQLiteConnection.begin_write

        def counting(connection):
            writes.append(1)
            return original(connection)

        visitor = (await self.customer.post("/api/widgets/group-a/visitors", headers=self.headers,
            json={"visit": {"page_url": "https://example.test/home"}})).json()
        with patch.object(SQLiteConnection, "begin_write", counting):
            typing = await self.customer.post(self.path + "/typing", headers=self.headers,
                                              json={"active": True, "text": "mau tanya"})
            self.assertEqual(typing.status_code, 200, typing.text)
            with patch("app.time.time", return_value=time.time() + 3):
                beat = await self.customer.post("/api/visitors/" + visitor["id"] + "/visit", headers=self.headers,
                    json={"token": visitor["token"], "visit": {"page_url": "https://example.test/support"}})
            self.assertEqual(beat.status_code, 200, beat.text)
        self.assertEqual(writes, [])
        with self.app.state.store.connect() as db:
            self.assertEqual(db.execute("SELECT text FROM chat_typing").fetchone()[0], "mau tanya")
            self.assertEqual(db.execute("SELECT url FROM website_pages WHERE visitor_id=? ORDER BY id DESC",
                                        (visitor["id"],)).fetchone()[0], "https://example.test/support")

    async def test_routing_worker_recovers_after_transient_database_failure(self):
        run = asyncio.to_thread
        for error in (TimeoutError("synthetic transport timeout"),
                      InterfaceError("synthetic disconnected socket"),
                      DatabaseUnavailable("synthetic unavailable primary")):
            with self.subTest(error=type(error).__name__):
                attempts = 0
                recovered = asyncio.Event()

                async def interrupted(function, *args, **kwargs):
                    nonlocal attempts
                    if function.__name__ == "maintain":
                        attempts += 1
                        if attempts == 2:
                            raise error
                    result = await run(function, *args, **kwargs)
                    if function.__name__ == "maintain" and attempts >= 3:
                        recovered.set()
                    return result

                with patch("app.asyncio.to_thread", side_effect=interrupted), self.assertLogs("app", level="ERROR"):
                    async with self.app.router.lifespan_context(self.app):
                        await asyncio.wait_for(recovered.wait(), timeout=5)
                        self.assertGreaterEqual(attempts, 3)
                        self.assertEqual((await self.first.get("/api/agent/me")).status_code, 200)

    async def test_routing_worker_reassigns_at_deadline_without_claim_or_api_polling(self):
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            for client in (self.first, self.second):
                response = await client.post("/api/agent/routing", headers=self.headers,
                                             json={"accepting": True})
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
            async with self.app.router.lifespan_context(self.app):
                clock.return_value = base + 59.999
                for client in (self.first, self.second):
                    self.assertEqual((await client.get("/api/agent/me")).status_code, 200)
                self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
                clock.return_value = base + 60
                reassigned = await self.wait_for_background_assignment(self.agent_path, second_id)
                self.assertEqual(reassigned["status"], "active")
                self.assertEqual(reassigned["assigned_at"], base + 60)
                detail = (await self.second.get(self.agent_path)).json()
                self.assertEqual(sum(event["kind"] == "system" and "respons pertama" in event["content"]
                                     for event in detail["events"]), 1)
                self.assertEqual(sum(event["content"] == "Chat ditugaskan otomatis ke Agen B."
                                     for event in detail["events"]), 1)
                denied = await self.first.post(self.agent_path + "/messages", headers=self.headers,
                                               json={"text": "Balasan agen yang sudah timeout."})
                self.assertEqual(denied.status_code, 409)

    async def test_routing_prefers_fewer_active_chats_over_oldest_assignment(self):
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            self.assertEqual((await self.first.post(
                self.agent_path + "/claim", headers=self.headers)).status_code, 200)
            first_extra, _ = await self.extra_chat()
            clock.return_value = base + 1
            self.assertEqual((await self.first.post(
                first_extra + "/claim", headers=self.headers)).status_code, 200)
            second_extra, _ = await self.extra_chat()
            clock.return_value = base + 2
            self.assertEqual((await self.second.post(
                second_extra + "/claim", headers=self.headers)).status_code, 200)
            for client in (self.first, self.second):
                response = await client.post("/api/agent/routing", headers=self.headers,
                                             json={"accepting": True})
                self.assertEqual(response.status_code, 200, response.text)
            agents = {row["id"]: row for row in (await self.first.get("/api/agent/agents")).json()}
            self.assertEqual(agents[first_id]["active_chats"], 2)
            self.assertEqual(agents[second_id]["active_chats"], 1)
            self.assertTrue(all(agents[agent_id]["online"] and agents[agent_id]["accepting"]
                                for agent_id in (first_id, second_id)))
            path, _ = await self.extra_chat()
            self.assertEqual((await self.first.get(path)).json()["agent_id"], second_id)

    async def test_routing_worker_releases_full_queue_in_order_when_capacity_returns(self):
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        with self.app.state.store.connect() as db:
            db.execute("UPDATE agents SET chat_limit=1")
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            for client in (self.first, self.second):
                response = await client.post("/api/agent/routing", headers=self.headers,
                                             json={"accepting": True})
                self.assertEqual(response.status_code, 200, response.text)
            occupied, _ = await self.extra_chat()
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
            self.assertEqual((await self.second.get(occupied)).json()["agent_id"], second_id)
            clock.return_value = base + 1
            oldest, _ = await self.extra_chat()
            clock.return_value = base + 2
            newest, _ = await self.extra_chat()
            for path in (oldest, newest):
                queued = (await self.first.get(path)).json()
                self.assertEqual(queued["status"], "queued")
                self.assertIsNone(queued["agent_id"])
            async with self.app.router.lifespan_context(self.app):
                self.assertEqual((await self.first.post(
                    self.agent_path + "/close", headers=self.headers)).status_code, 200)
                assigned = await self.wait_for_background_assignment(oldest, first_id)
                self.assertEqual(assigned["status"], "active")
                queued = (await self.second.get(newest)).json()
                self.assertEqual(queued["status"], "queued")
                self.assertIsNone(queued["agent_id"])
                self.assertEqual((await self.second.post(
                    occupied + "/close", headers=self.headers)).status_code, 200)
                assigned = await self.wait_for_background_assignment(newest, second_id)
                self.assertEqual(assigned["status"], "active")
                inbox = (await self.first.get("/api/agent/inbox")).json()
                self.assertEqual(inbox["counts"], {"open": 2, "closed": 2, "queued": 0, "mine": 1})

    async def test_routing_worker_waits_for_offline_agent_then_routes_after_heartbeat(self):
        second_id = (await self.second.get("/api/agent/me")).json()["id"]
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            for client in (self.first, self.second):
                response = await client.post("/api/agent/routing", headers=self.headers,
                                             json={"accepting": True})
                self.assertEqual(response.status_code, 200, response.text)
            async with self.app.router.lifespan_context(self.app):
                clock.return_value = base + 60
                queued = await self.wait_for_background_assignment(self.agent_path, None)
                self.assertEqual(queued["status"], "queued")
                agents = {row["id"]: row for row in (await self.first.get("/api/agent/agents")).json()}
                self.assertTrue(agents[second_id]["accepting"])
                self.assertFalse(agents[second_id]["online"])
                self.assertEqual(agents[second_id]["active_chats"], 0)
                self.assertEqual((await self.second.get("/api/agent/me")).status_code, 200)
                assigned = await self.wait_for_background_assignment(self.agent_path, second_id)
                self.assertEqual(assigned["status"], "active")

    async def test_unanswered_queue_never_reassigns_to_timed_out_agent(self):
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
            clock.return_value = base + 60
            await self.first.get("/api/agent/me")
            for _ in range(2):
                detail = (await self.first.get(self.agent_path)).json()
                self.assertEqual(detail["status"], "queued")
                self.assertIsNone(detail["agent_id"])
            self.assertEqual(sum("respons pertama" in e["content"] for e in detail["events"]), 1)
            await self.second.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
            target = (await self.second.get("/api/agent/me")).json()["id"]
            self.assertEqual((await self.second.get(self.agent_path)).json()["agent_id"], target)

    async def test_inactive_threshold_capacity_and_customer_reactivation(self):
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            with self.app.state.store.connect() as db:
                db.execute("UPDATE chats SET last_message_at=?", (base,))
                db.execute("UPDATE agents SET chat_limit=1")
            await self.first.post(self.agent_path + "/claim", headers=self.headers)
            await self.first.post(self.agent_path + "/messages", headers=self.headers, json={"text": "Halo"})
            await self.first.post("/api/agent/routing", headers=self.headers, json={"accepting": True})
            clock.return_value = base + 599.999
            await self.first.post(self.agent_path + "/messages?private=true", headers=self.headers,
                                   json={"text": "Catatan tidak menunda inactive"})
            self.assertEqual((await self.first.get(self.agent_path)).json()["status"], "active")
            clock.return_value = base + 600
            self.assertEqual((await self.first.get(self.agent_path)).json()["status"], "inactive")
            await self.first.get("/api/agent/me")
            new_path, _ = await self.extra_chat()
            self.assertEqual((await self.first.get(new_path)).json()["status"], "active")
            await self.first.post(self.agent_path + "/messages?private=true", headers=self.headers,
                                   json={"text": "Tetap inactive"})
            self.assertEqual((await self.first.get(self.agent_path)).json()["status"], "inactive")
            clock.return_value = base + 601
            await self.customer.post(self.path + "/files", headers=self.headers,
                                      content=b"\x89PNG\r\n\x1a\n" + b"test")
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "active")
            self.assertEqual((await self.first.get("/api/agent/agents")).json()[0]["active_chats"], 2)

    async def test_inactivity_timeouts_are_admin_settings_that_drive_inactive_and_close(self):
        admin = await self.extra_agent("Admin Timeout", role="admin")
        config = (await admin.get("/api/admin/config")).json()["timeouts"]
        self.assertEqual(config, {"first_response_enabled": True, "first_response_minutes": 1,
                                  "inactive_enabled": True, "inactive_minutes": 10,
                                  "close_enabled": True, "close_minutes": 60, "available": True})
        chosen = {"first_response_enabled": True, "first_response_minutes": 3,
                  "inactive_enabled": False, "inactive_minutes": 10,
                  "close_enabled": True, "close_minutes": 30}
        self.assertEqual((await self.first.put("/api/admin/timeouts", headers=self.headers,
                                               json=chosen)).status_code, 403)
        for invalid in ({**chosen, "inactive_enabled": True, "close_minutes": 10},
                        {**chosen, "close_minutes": 0}, {**chosen, "close_minutes": "30"},
                        {**chosen, "extra": 1}):
            response = await admin.put("/api/admin/timeouts", headers=self.headers, json=invalid)
            self.assertEqual(response.status_code, 422, invalid)
        saved = await admin.put("/api/admin/timeouts", headers=self.headers, json=chosen)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json(), {**chosen, "available": True})
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            with self.app.state.store.connect() as db:
                db.execute("UPDATE chats SET last_message_at=?", (base,))
            await self.first.post(self.agent_path + "/claim", headers=self.headers)
            await self.first.post(self.agent_path + "/messages", headers=self.headers, json={"text": "Halo"})
            clock.return_value = base + 1799
            self.assertEqual((await self.first.get(self.agent_path)).json()["status"], "active")
            clock.return_value = base + 1800
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "closed")
            events = (await self.customer.get(self.path)).json()["events"]
            self.assertEqual([e["content"] for e in events if "ditutup otomatis" in e["content"]],
                             ["Chat ditutup otomatis setelah 30 menit tanpa pesan."])

    async def test_employee_hybrid_toggle_is_admin_only_and_read_with_separate_key(self):
        admin = await self.extra_agent("Admin Hybrid", role="admin")
        self.assertEqual((await admin.get("/api/admin/config")).json()["employee_hybrid"],
                         {"enabled": False, "revision": 0, "available": True, "reader_configured": False})
        self.assertEqual((await self.first.put("/api/admin/employee-hybrid", headers=self.headers,
                                               json={"enabled": True, "base_revision": 0})).status_code, 403)
        for invalid in ({"enabled": "true", "base_revision": 0}, {"enabled": True, "base_revision": 0, "x": 1}):
            response = await admin.put("/api/admin/employee-hybrid", headers=self.headers, json=invalid)
            self.assertEqual(response.status_code, 422, invalid)
        saved = await admin.put("/api/admin/employee-hybrid", headers=self.headers,
                                json={"enabled": True, "base_revision": 0})
        self.assertEqual(saved.json(), {"enabled": True, "revision": 1, "available": True, "reader_configured": False})
        stale = await admin.put("/api/admin/employee-hybrid", headers=self.headers,
                                json={"enabled": False, "base_revision": 0})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual((await admin.get("/api/employee-hybrid")).status_code, 401)
        keyed = create_app(Path(self.directory.name) / "chat.sqlite3", employee_hybrid_key="k" * 32)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=keyed, client=("127.0.0.1", 1234)),
                                     base_url="http://127.0.0.1:8890") as bot:
            wrong = await bot.get("/api/employee-hybrid", headers={"X-Employee-Hybrid-Key": "x" * 32})
            self.assertEqual(wrong.status_code, 401)
            read = await bot.get("/api/employee-hybrid", headers={"X-Employee-Hybrid-Key": "k" * 32})
        self.assertEqual(read.json(), {"enabled": True, "revision": 1})
        self.assertEqual(read.headers["cache-control"], "no-store")

    async def test_first_response_timeout_follows_setting_and_can_be_disabled(self):
        admin = await self.extra_agent("Admin Respons", role="admin")
        settings = {"first_response_enabled": True, "first_response_minutes": 3,
                    "inactive_enabled": True, "inactive_minutes": 10,
                    "close_enabled": True, "close_minutes": 60}
        self.assertEqual((await admin.put("/api/admin/timeouts", headers=self.headers,
                                          json=settings)).status_code, 200)
        first_id = (await self.first.get("/api/agent/me")).json()["id"]
        base = time.time()
        with patch("app.time.time", return_value=base) as clock:
            self.assertEqual((await self.first.post(self.agent_path + "/claim",
                                                    headers=self.headers)).status_code, 200)
            with self.app.state.store.connect() as db:
                db.execute("UPDATE chats SET assigned_at=?,first_response_at=NULL", (base,))
            clock.return_value = base + 179
            await self.first.get("/api/agent/me")
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
            self.assertEqual((await admin.put("/api/admin/timeouts", headers=self.headers, json={
                **settings, "first_response_enabled": False})).status_code, 200)
            clock.return_value = base + 600
            await self.first.get("/api/agent/me")
            self.assertEqual((await self.first.get(self.agent_path)).json()["agent_id"], first_id)
            self.assertEqual((await admin.put("/api/admin/timeouts", headers=self.headers,
                                              json=settings)).status_code, 200)
            await self.first.get("/api/agent/me")
            detail = (await admin.get(self.agent_path)).json()
            self.assertNotEqual(detail["agent_id"], first_id)
            self.assertEqual(sum("Belum ada respons pertama dalam 3 menit" in e["content"]
                                 for e in detail["events"]), 1)

    async def test_close_deadline_survives_restart_notes_and_retry(self):
        base = time.time()
        headers = {**self.headers, "Idempotency-Key": str(uuid.uuid4())}
        with patch("app.time.time", return_value=base) as clock:
            with self.app.state.store.connect() as db:
                db.execute("UPDATE chats SET last_message_at=?", (base,))
            await self.first.post(self.agent_path + "/claim", headers=self.headers)
            sent = await self.first.post(self.agent_path + "/messages", headers=headers, json={"text": "Halo"})
            clock.return_value = base + 3599.999
            await self.first.post(self.agent_path + "/messages?private=true", headers=self.headers,
                                   json={"text": "Catatan tidak menunda penutupan"})
            self.assertEqual((await self.customer.get(self.path)).json()["status"], "inactive")
            restarted = create_app(self.app.state.store.path)
            clock.return_value = base + 3600
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1234)),
                base_url="http://127.0.0.1:8890", headers=self.customer.headers,
            ) as client:
                self.assertEqual((await client.get(self.path)).json()["status"], "closed")
            retry = await self.first.post(self.agent_path + "/messages", headers=headers, json={"text": "Halo"})
            self.assertEqual(retry.json(), sent.json())
            late = await self.customer.post(self.path + "/messages", headers=self.headers, json={"text": "Terlambat"})
            self.assertEqual(late.status_code, 409)
            events = (await self.customer.get(self.path)).json()["events"]
            self.assertEqual(sum("ditutup otomatis" in e["content"] for e in events), 1)

    async def test_worker_closes_without_http_and_policy_changes_revoke_sessions(self):
        async with self.app.router.lifespan_context(self.app):
            with self.app.state.store.connect() as db:
                db.execute("UPDATE chats SET last_message_at=?", (time.time() - 3601,))
            await asyncio.sleep(1.2)
            with self.app.state.store.connect() as db:
                self.assertEqual(db.execute("SELECT status FROM chats").fetchone()[0], "closed")
        token = self.first.cookies["agent_session"]
        self.app.state.store.configure_agent("Agen A", role="agent", groups=["group-b"], chat_limit=2)
        self.assertIsNone(self.app.state.store.agent(token))
        await self.first.post("/api/agent/login", headers=self.headers,
                              json={"name": "Agen A", "password": "password-ujian-a"})
        self.assertEqual((await self.first.get(self.agent_path)).status_code, 404)
        self.assertEqual((await self.first.get("/api/agent/me")).json()["groups"], ["group-b"])


class TunnelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "chat.sqlite3"
        self.origin = "https://staging.example.test"
        self.allowed_ips = ("1.1.1.1/32", "2606:4700:4700::1111/128")
        self.app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips)
        configure_test_widgets(self.app.state.store)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
            base_url=self.origin,
            headers={"CF-Connecting-IP": "1.1.1.1", "X-Forwarded-Proto": "https",
                     "X-Forwarded-For": "9.9.9.9", "Origin": self.origin,
                     "X-Requested-With": "chat-platform"},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_public_customers_keeps_agent_routes_on_allowlist(self):
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         public_customers=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=self.origin, headers={**self.client.headers, "cf-connecting-ip": "8.8.8.8"},
        ) as visitor:
            self.assertEqual((await visitor.get("/api/widgets/group-a")).status_code, 200)
            self.assertEqual((await visitor.get("/")).headers["location"], "/chat/general")
            for path in ("/agent", "/api/agent/me", "/api/admin/agents"):
                self.assertEqual((await visitor.get(path)).status_code, 403, path)
        self.assertEqual((await self.client.get("/agent")).status_code, 200)
        with self.assertRaisesRegex(ValueError, "allowlist"):
            create_app(self.path, public_origin=self.origin, public_customers=True)

    async def test_trusted_proxy_only_reaches_public_hostname(self):
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         public_customers=True, trusted_proxy_ips=("172.30.0.2",))

        async def status(peer, path="/api/widgets/group-a", base_url=self.origin, headers=None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=(peer, 1234)), base_url=base_url,
                headers=self.client.headers if headers is None else headers,
            ) as client:
                return (await client.get(path)).status_code

        self.assertEqual(await status("172.30.0.2"), 200)
        self.assertEqual(await status("172.30.0.9"), 403)
        self.assertEqual(await status("172.30.0.2", "/agent", headers={
            **self.client.headers, "cf-connecting-ip": "8.8.8.8"}), 403)
        self.assertEqual(await status("172.30.0.2", "/agent", "http://localhost", headers={}), 403)
        with self.assertRaisesRegex(ValueError, "Proxy tepercaya"):
            create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                       trusted_proxy_ips=("8.8.8.8",))

    async def test_ipv4_edge_records_client_not_proxy_and_preserves_canonical_ingress(self):
        origin = "https://ipv4.example.test"
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         ipv4_edge_origin=origin, ipv4_edge_key="a" * 43)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=origin, headers={**self.client.headers, "host": "ipv4.example.test",
                "origin": origin, "cf-connecting-ip": "8.8.8.8",
                "x-chat-ipv4-edge-key": "a" * 43, "x-chat-ipv4-client-ip": "1.1.1.1"},
        ) as client:
            response = await client.post("/api/customer/chats", json={
                "widget_id": "group-a", "name": "IPv4 edge synthetic",
                "login_id": "synthetic", "category": "Pertanyaan umum"})
            self.assertEqual(response.status_code, 200, response.text)
            for path in ("/api/machine/me", "/_monitor/health"):
                self.assertEqual((await client.get(path)).status_code, 403, path)
            self.assertEqual((await client.get("/api/widgets/group-a",
                headers={"x-chat-ipv4-client-ip": "8.8.8.8"})).status_code, 403)
            self.assertEqual((await client.post("/api/customer/chats", headers={"Origin": self.origin},
                json={"widget_id": "group-a", "name": "Wrong origin",
                      "login_id": "synthetic", "category": "Pertanyaan umum"})).status_code, 403)
        with app.state.store.connect() as db:
            row = db.execute("SELECT ip,ip_source FROM chat_visits").fetchone()
            self.assertEqual(tuple(row), ("1.1.1.1", "ipv4_edge"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=self.origin, headers=self.client.headers,
        ) as canonical:
            self.assertEqual((await canonical.get("/api/widgets/group-a")).status_code, 200)
            self.assertEqual((await canonical.get("/api/widgets/group-a", headers={
                "x-chat-ipv4-edge-key": "a" * 43, "x-chat-ipv4-client-ip": "1.1.1.1"})).status_code, 403)

    async def test_ipv6_customer_records_ipv4_through_edge_probe_and_keeps_it(self):
        # ±30% pelanggan tersambung lewat IPv6; panel Workspace B hanya mencocokkan riwayat login IPv4.
        origin = "https://ipv4.example.test"
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         ipv4_edge_origin=origin, ipv4_edge_key="a" * 43)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        canonical_headers = {**self.client.headers, "cf-connecting-ip": "2606:4700:4700::1111"}
        edge_headers = {"host": "ipv4.example.test", "x-forwarded-proto": "https", "cf-connecting-ip": "8.8.8.8",
                        "x-chat-ipv4-edge-key": "a" * 43, "x-chat-ipv4-client-ip": "1.1.1.1"}
        async with httpx.AsyncClient(transport=transport, base_url=self.origin, headers=canonical_headers) as canonical, \
                httpx.AsyncClient(transport=transport, base_url=origin, headers=edge_headers) as edge:
            widget = await canonical.get("/api/widgets/group-a")
            self.assertEqual(widget.json()["ipv4_probe_origin"], origin)
            self.assertIn(f"connect-src 'self' {origin}", widget.headers["content-security-policy"])
            chat = (await canonical.post("/api/customer/chats", json={
                "widget_id": "group-a", "name": "IPv6 synthetic", "login_id": "synthetic",
                "category": "Pertanyaan umum"})).json()
            path = f"/api/customer/chats/{chat['chat_id']}/ipv4"
            auth = {"Authorization": "Bearer " + chat["token"]}

            def visit():
                with app.state.store.connect() as db:
                    return tuple(db.execute("SELECT ip,ip_source FROM chat_visits").fetchone())

            self.assertEqual(visit(), ("2606:4700:4700::1111", "cloudflare_tunnel"))
            preflight = await edge.options(path, headers={
                "Origin": self.origin, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,x-requested-with"})
            self.assertEqual(preflight.status_code, 204, preflight.text)
            self.assertEqual(preflight.headers["access-control-allow-origin"], self.origin)
            for headers in ({"Origin": "https://evil.example", "X-Requested-With": "chat-platform", **auth},
                            {"Origin": self.origin, **auth}):
                self.assertEqual((await edge.post(path, headers=headers)).status_code, 403)
            self.assertEqual((await edge.options(path, headers={
                "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})).status_code, 403)
            self.assertEqual((await edge.post(path, headers={
                "Origin": self.origin, "X-Requested-With": "chat-platform",
                "Authorization": "Bearer wrong"})).status_code, 404)
            probe = await edge.post(path, headers={"Origin": self.origin, "X-Requested-With": "chat-platform", **auth})
            self.assertEqual(probe.status_code, 204, probe.text)
            self.assertEqual(probe.headers["access-control-allow-origin"], self.origin)
            self.assertEqual(visit(), ("1.1.1.1", "ipv4_edge"))
            # Polling berikutnya lewat domain utama (IPv6) tidak menimpa IPv4 yang sudah terverifikasi.
            self.assertEqual((await canonical.get(f"/api/customer/chats/{chat['chat_id']}", headers=auth)).status_code, 200)
            self.assertEqual(visit(), ("1.1.1.1", "ipv4_edge"))
            self.assertEqual((await canonical.post(path, headers=auth)).status_code, 404)

    async def test_ipv4_edge_rejects_missing_spoofed_duplicate_and_non_ipv4_metadata(self):
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         ipv4_edge_origin="https://ipv4.example.test", ipv4_edge_key="a" * 43)
        base = [("host", "ipv4.example.test"), ("cf-connecting-ip", "8.8.8.8"),
                ("x-forwarded-proto", "https")]
        variants = [
            [],
            [("x-chat-ipv4-edge-key", "b" * 43), ("x-chat-ipv4-client-ip", "1.1.1.1")],
            [("x-chat-ipv4-edge-key", "a" * 43)] * 2 + [("x-chat-ipv4-client-ip", "1.1.1.1")],
            [("x-chat-ipv4-edge-key", "a" * 43)] + [("x-chat-ipv4-client-ip", "1.1.1.1")] * 2,
        ]
        variants += [[("x-chat-ipv4-edge-key", "a" * 43), ("x-chat-ipv4-client-ip", address)]
                     for address in ("2606:4700:4700::1111", "::ffff:1.1.1.1",
                                     "127.0.0.1", "10.0.0.1", "not-an-ip")]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
                                     base_url="https://ipv4.example.test") as client:
            for metadata in variants:
                with self.subTest(metadata=metadata):
                    self.assertEqual((await client.get("/api/widgets/group-a",
                        headers=base + metadata)).status_code, 403)

    def test_ipv4_edge_requires_separate_origin_and_key_before_database_creation(self):
        path = Path(self.directory.name) / "invalid-edge.sqlite3"
        for origin, key in ((None, "a" * 43), ("https://ipv4.example.test", ""),
                            (self.origin, "a" * 43), ("http://ipv4.example.test", "a" * 43),
                            ("https://ipv4.example.test", "short")):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                create_app(path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                           ipv4_edge_origin=origin, ipv4_edge_key=key)
        self.assertFalse(path.exists())

    async def test_customer_alias_uses_same_store_and_requires_its_own_origin(self):
        alias = "https://chat.example.net"
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         customer_alias_origins=(alias,))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=alias, headers={**self.client.headers, "host": "chat.example.net", "origin": alias},
        ) as client:
            for path in ("/chat/group-a", "/widget/group-a", "/api/widgets/group-a", "/static/customer.js"):
                self.assertEqual((await client.get(path)).status_code, 200, path)
            self.assertEqual((await client.get("/api/widgets/group-a/logo")).status_code, 404)
            response = await client.post("/api/customer/chats", json={
                "widget_id": "group-a", "name": "Alias customer",
                "login_id": "synthetic", "category": "Pertanyaan umum"})
            self.assertEqual(response.status_code, 200, response.text)
            identity = response.json()
            path = "/api/customer/chats/" + identity["chat_id"]
            token = {"Authorization": "Bearer " + identity["token"], "Idempotency-Key": str(uuid.uuid4())}
            self.assertEqual((await client.get(path)).status_code, 404)
            self.assertEqual((await client.get(path, headers=token)).status_code, 200)
            self.assertEqual((await self.client.get(path, headers=token)).status_code, 200)
            response = await client.post(path + "/messages", headers=token, json={"text": "Alias message"})
            self.assertEqual(response.status_code, 200, response.text)
            for origin in (self.origin, "https://other.example.net", "null", ""):
                response = await client.post(path + "/messages", headers={**token, "Origin": origin},
                                             json={"text": "Wrong origin"})
                self.assertEqual(response.status_code, 403, response.text)
            for header, value in (("CF-Connecting-IP", ""), ("X-Forwarded-Proto", "http"),
                                  ("Host", "chat.example.net:443"), ("Host", "unknown.example.net")):
                response = await client.get("/chat/group-a", headers={header: value})
                self.assertEqual(response.status_code, 403, response.text)
        with app.state.store.connect() as db:
            visit = db.execute("SELECT ip,ip_source FROM chat_visits").fetchone()
            self.assertEqual(tuple(visit), ("1.1.1.1", "cloudflare_tunnel"))

    async def test_customer_alias_never_exposes_agents_admin_machine_or_monitor(self):
        alias = "https://chat.example.net"
        app = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                         customer_alias_origins=(alias,))
        app.state.store.create_agent("Primary CS", "password-primary-test", groups=["group-a"])
        response = await self.client.post("/api/agent/login",
            json={"name": "Primary CS", "password": "password-primary-test"})
        self.assertEqual(response.status_code, 200, response.text)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=alias, headers={**self.client.headers, "host": "chat.example.net", "origin": alias,
                "cookie": f"agent_session={self.client.cookies['agent_session']}"},
        ) as client:
            for path in ("/", "/agent", "/agent/", "/api/agent/me", "/api/admin/config",
                         "/api/machine", "/api/machine/me", "/_monitor/health"):
                self.assertEqual((await client.get(path)).status_code, 403, path)
            self.assertEqual((await client.post("/api/agent/login", json={
                "name": "Primary CS", "password": "password-primary-test"})).status_code, 403)
        self.assertEqual((await self.client.get("/api/agent/me")).status_code, 200)

    def test_customer_alias_config_is_explicit_and_validated_before_database_creation(self):
        invalid_path = Path(self.directory.name) / "invalid-alias.sqlite3"
        for origin, aliases in (
            (None, ("https://chat.example.net",)),
            (self.origin, (self.origin,)),
            (self.origin, ("http://chat.example.net",)),
            (self.origin, ("https://chat.example.net/",)),
            (self.origin, ("https://chat.example.net:443",)),
            (self.origin, ("https://user@chat.example.net",)),
            (self.origin, ("https://localhost",)),
            (self.origin, ("",)),
            (self.origin, ("https://chat.example.net", "https://chat.example.net")),
        ):
            with self.subTest(origin=origin, aliases=aliases), self.assertRaises(ValueError):
                create_app(invalid_path, public_origin=origin, customer_alias_origins=aliases,
                           allowed_ips=self.allowed_ips if origin else ())
        self.assertFalse(invalid_path.exists())

    async def test_monitor_endpoint_only_allows_its_configured_ip_and_checks_database(self):
        monitored = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                               monitor_ip="8.8.8.8")
        transport = httpx.ASGITransport(app=monitored, client=("127.0.0.1", 1234),
                                       raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=self.origin,
                                     headers=self.client.headers) as client:
            monitor = {"CF-Connecting-IP": "8.8.8.8"}
            response = await client.get("/_monitor/health", headers=monitor)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.content, b"")
            self.assertEqual(response.headers["cache-control"], "no-store")
            for path in ("/agent", "/api/widgets", "/api/machine/me", "/_monitor/health/"):
                self.assertEqual((await client.get(path, headers=monitor)).status_code, 403)
            self.assertEqual((await client.post("/_monitor/health", headers=monitor)).status_code, 403)
            self.assertEqual((await client.get("/_monitor/health")).status_code, 403)
            self.assertEqual((await client.get("/_monitor/health",
                headers={"CF-Connecting-IP": "9.9.9.9"})).status_code, 403)
            with patch.object(monitored.state.store, "connect", side_effect=OSError("database unavailable")):
                self.assertEqual((await client.get("/_monitor/health", headers=monitor)).status_code, 500)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=monitored, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890",
        ) as client:
            self.assertEqual((await client.get("/_monitor/health")).status_code, 403)

    def test_monitor_ip_must_be_one_public_address_with_staging_origin(self):
        invalid_path = Path(self.directory.name) / "invalid-monitor.sqlite3"
        for origin, address in ((None, "8.8.8.8"), (self.origin, "8.8.8.0/24"),
                                (self.origin, "127.0.0.1"), (self.origin, "not-an-ip")):
            with self.subTest(origin=origin, address=address), self.assertRaises(ValueError):
                create_app(invalid_path, public_origin=origin, allowed_ips=self.allowed_ips if origin else (),
                           monitor_ip=address)
        self.assertFalse(invalid_path.exists())

    async def test_monitor_reports_missing_or_stale_successful_backup(self):
        marker = Path(self.directory.name) / "backup-success"
        monitored = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips,
                               monitor_ip="8.8.8.8", monitor_backup_marker=marker)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=monitored, client=("127.0.0.1", 1234)),
            base_url=self.origin,
            headers={"CF-Connecting-IP": "8.8.8.8", "X-Forwarded-Proto": "https"},
        ) as client:
            self.assertEqual((await client.get("/_monitor/health")).status_code, 503)
            marker.touch()
            self.assertEqual((await client.get("/_monitor/health")).status_code, 204)
            stale = time.time() - 30 * 3600 - 1
            os.utime(marker, (stale, stale))
            self.assertEqual((await client.get("/_monitor/health")).status_code, 503)
            future = time.time() + 60
            os.utime(marker, (future, future))
            self.assertEqual((await client.get("/_monitor/health")).status_code, 503)

    async def test_tunnel_customer_cs_cookie_and_ip_provenance_survive_restart(self):
        self.app.state.store.create_agent("CS Staging", "password-staging-test", groups=["group-a"])
        response = await self.client.post("/api/agent/login",
            json={"name": "CS Staging", "password": "password-staging-test"})
        self.assertEqual(response.status_code, 200, response.text)
        cookie = response.headers["set-cookie"]
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertEqual((await self.client.get("/api/agent/me")).status_code, 200)
        response = await self.client.post("/api/customer/chats", json={
            "brand": "group-a", "name": "Pelanggan Staging", "login_id": "synthetic", "category": "Pertanyaan umum"})
        self.assertEqual(response.status_code, 200, response.text)
        identity = response.json()
        path = "/api/agent/chats/" + identity["chat_id"]
        detail = (await self.client.get(path)).json()
        self.assertEqual(detail["visitor"]["ip"], "1.1.1.1")
        self.assertEqual(detail["visitor"]["bot_ip"], "1.1.1.1")
        self.assertEqual(detail["visitor"]["ip_source"], "cloudflare_tunnel")
        self.assertEqual(detail["visitor"]["ip_scope"], "public")
        public = await self.client.get("/api/customer/chats/" + identity["chat_id"],
                                       headers={"Authorization": "Bearer " + identity["token"]})
        self.assertEqual(public.status_code, 200)
        self.assertNotIn("visitor", public.json())
        detail = (await self.client.get(path)).json()
        restarted = create_app(self.path, public_origin=self.origin, allowed_ips=self.allowed_ips)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1234)),
            base_url=self.origin, headers=self.client.headers, cookies=self.client.cookies,
        ) as client:
            self.assertEqual((await client.get(path)).json()["visitor"], detail["visitor"])

    async def test_tunnel_denies_unlisted_missing_ambiguous_and_non_https_metadata(self):
        for header, value in (
            ("CF-Connecting-IP", "8.8.8.8"),
            ("CF-Connecting-IP", "1.1.1.1, 8.8.8.8"),
            ("CF-Connecting-IP", ""),
            ("X-Forwarded-Proto", "http"),
            ("X-Forwarded-Proto", "https,http"),
            ("Forwarded", "for=1.1.1.1;proto=https"),
            ("X-Real-IP", "1.1.1.1"),
            ("Host", "other.example.test"),
            ("Host", "staging.example.test:443"),
        ):
            with self.subTest(header=header, value=value):
                response = await self.client.get("/agent", headers={header: value})
                self.assertEqual(response.status_code, 403, response.text)
        for missing in ("CF-Connecting-IP", "X-Forwarded-Proto"):
            request = self.client.build_request("GET", "/agent")
            del request.headers[missing]
            self.assertEqual((await self.client.send(request)).status_code, 403)
        request = self.client.build_request("GET", "/agent")
        request.headers = httpx.Headers([
            *request.headers.multi_items(), ("CF-Connecting-IP", "8.8.8.8")])
        self.assertEqual((await self.client.send(request)).status_code, 403)
        self.assertEqual((await self.client.get("/agent",
            headers={"CF-Connecting-IP": "2606:4700:4700::1111"})).status_code, 200)

    async def test_tunnel_rejects_remote_peer_and_local_host_forwarding(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("1.1.1.1", 1234)),
            base_url=self.origin, headers=self.client.headers,
        ) as client:
            self.assertEqual((await client.get("/agent")).status_code, 403)
        self.assertEqual((await self.client.get("/api/machine/me",
            headers={"Host": "localhost:8890"})).status_code, 403)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:8890",
        ) as client:
            self.assertEqual((await client.get("/api/machine/me")).status_code, 401)
            self.assertEqual((await client.get("/agent")).status_code, 200)

    async def test_tunnel_requires_same_origin_writes_and_blocks_machine_namespace(self):
        for origin in ("https://other.example.test", "null", ""):
            response = await self.client.post("/api/customer/chats", headers={"Origin": origin}, json={})
            self.assertEqual(response.status_code, 403, response.text)
        for method, path in (("GET", "/api/machine"), ("GET", "/api/machine/me"),
                             ("POST", "/api/machine/presence"), ("POST", "/api/machine/chats/test/actions")):
            response = await self.client.request(method, path)
            self.assertEqual(response.status_code, 403, response.text)
        request = self.client.build_request("POST", "/api/customer/chats", json={})
        del request.headers["Origin"]
        self.assertEqual((await self.client.send(request)).status_code, 403)
        request = self.client.build_request("POST", "/api/customer/chats", json={})
        del request.headers["X-Requested-With"]
        self.assertEqual((await self.client.send(request)).status_code, 403)

    async def test_tunnel_is_opt_in_and_invalid_config_fails_before_database_creation(self):
        local = create_app(self.path)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=local, client=("127.0.0.1", 1234)),
            base_url=self.origin, headers=self.client.headers,
        ) as client:
            self.assertEqual((await client.get("/agent")).status_code, 403)
        invalid_path = Path(self.directory.name) / "invalid.sqlite3"
        for origin, ips in (
            ("http://staging.example.test", ("1.1.1.1",)),
            ("https://staging.example.test/", ("1.1.1.1",)),
            ("https://staging.example.test:443", ("1.1.1.1",)),
            ("https://user@staging.example.test", ("1.1.1.1",)),
            ("https://localhost", ("1.1.1.1",)),
            (self.origin, ()),
            (self.origin, ("0.0.0.0/0",)),
            (self.origin, ("::/0",)),
            (self.origin, ("not-an-ip",)),
            (None, ("1.1.1.1",)),
        ):
            with self.subTest(origin=origin, ips=ips), self.assertRaises(ValueError):
                create_app(invalid_path, public_origin=origin, allowed_ips=ips)
        self.assertFalse(invalid_path.exists())
