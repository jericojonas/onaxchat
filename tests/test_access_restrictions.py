import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from io import BytesIO

import httpx
from fastapi import Request

from access_restrictions import (
    AccessConflict, Cloudflare, CloudflareError, expression, normalize_ips,
)
from app import create_app


HOST = "staging.example.test"
INITIAL = ("1.1.1.1/32", "9.9.9.9/32")


class FakeCloudflare(Cloudflare):
    def __init__(self):
        self.current = expression(HOST, {"enabled": True, "ips": list(INITIAL)}, "8.8.8.8")
        self.failure = None
        self.calls = 0

    def synchronize(self, previous, target):
        self.calls += 1
        if self.current not in {previous, target}:
            raise AccessConflict("External rule change")
        if self.failure == "before":
            raise CloudflareError("Connection failed")
        self.current = target
        if self.failure == "after":
            raise CloudflareError("Confirmation failed")


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "chat.sqlite3"
        self.cloudflare = FakeCloudflare()
        self.app = self.make_app()
        self.app.state.store.create_agent("Admin", "admin-test-password", role="admin", groups=["cs"])
        self.app.state.store.create_agent("Agent", "agent-test-password", role="agent", groups=["cs"])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
            base_url="https://" + HOST,
            headers={"CF-Connecting-IP": "1.1.1.1", "X-Forwarded-Proto": "https",
                     "Origin": "https://" + HOST, "X-Requested-With": "chat-platform"},
        )
        self.addAsyncCleanup(self.client.aclose)
        response = await self.client.post("/api/agent/login",
            json={"name": "Admin", "password": "admin-test-password"})
        self.assertEqual(response.status_code, 200)

    def make_app(self):
        return create_app(self.path, public_origin="https://" + HOST, allowed_ips=INITIAL,
                          monitor_ip="8.8.8.8", access_cloudflare=self.cloudflare)

    async def save(self, ips, enabled=True, revision=0):
        return await self.client.put("/api/admin/access-restrictions",
            json={"enabled": enabled, "ips": ips, "revision": revision})

    async def test_only_agent_paths_are_restricted_and_monitor_machine_guards_remain(self):
        outsider = {"CF-Connecting-IP": "4.4.4.4"}
        for path in ("/agent", "/agent/", "/api/agent/me", "/api/admin/config",
                     "/api/%61gent/me", "/api/agent/login"):
            self.assertEqual((await self.client.get(path, headers=outsider)).status_code, 403, path)
        for path in ("/widget/group-a", "/api/widgets/group-a", "/static/embed.js"):
            self.assertEqual((await self.client.get(path, headers=outsider)).status_code, 200, path)
        for headers in (outsider, {}, {"CF-Connecting-IP": "8.8.8.8"}):
            self.assertEqual((await self.client.get("/api/machine/me", headers=headers)).status_code, 403)
        monitor = {"CF-Connecting-IP": "8.8.8.8"}
        self.assertEqual((await self.client.get("/_monitor/health", headers=monitor)).status_code, 204)
        self.assertEqual((await self.client.get("/widget/group-a", headers=monitor)).status_code, 403)
        self.assertEqual((await self.client.get("/_monitor/health", headers=outsider)).status_code, 403)

    async def test_customer_alias_is_public_without_opening_primary_agent_access(self):
        alias = "https://chat.example.net"
        app = create_app(self.path, public_origin="https://" + HOST, allowed_ips=INITIAL,
                         customer_alias_origins=(alias,), monitor_ip="8.8.8.8",
                         access_cloudflare=self.cloudflare)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=alias,
            headers={"CF-Connecting-IP": "4.4.4.4", "X-Forwarded-Proto": "https",
                     "Origin": alias, "X-Requested-With": "chat-platform"},
        ) as client:
            for path in ("/chat/group-a", "/widget/group-a", "/static/embed.js",
                         "/api/widgets/group-a"):
                self.assertEqual((await client.get(path)).status_code, 200, path)
            response = await client.post("/api/customer/chats", json={
                "widget_id": "group-a", "name": "Public alias customer",
                "login_id": "synthetic", "category": "Pertanyaan umum"})
            self.assertEqual(response.status_code, 200, response.text)
            for path in ("/agent", "/api/agent/me", "/api/admin/config", "/api/machine/me"):
                self.assertEqual((await client.get(path)).status_code, 403, path)
        self.assertEqual((await self.client.get("/api/agent/me",
            headers={"CF-Connecting-IP": "4.4.4.4"})).status_code, 403)
        self.assertEqual((await self.client.get("/api/agent/me")).status_code, 200)

    async def test_ipv4_edge_uses_client_whitelist_and_rechecks_after_policy_change(self):
        origin = "https://ipv4.example.test"
        app = create_app(self.path, public_origin="https://" + HOST, allowed_ips=INITIAL,
                         monitor_ip="8.8.8.8", access_cloudflare=self.cloudflare,
                         ipv4_edge_origin=origin, ipv4_edge_key="a" * 43)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url=origin, headers={"CF-Connecting-IP": "8.8.8.8",
                "X-Forwarded-Proto": "https", "Origin": origin,
                "X-Requested-With": "chat-platform", "X-Chat-IPv4-Edge-Key": "a" * 43,
                "X-Chat-IPv4-Client-IP": "1.1.1.1"},
        ) as client:
            response = await client.post("/api/agent/login",
                json={"name": "Admin", "password": "admin-test-password"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await client.get("/api/agent/me")).status_code, 200)
            outsider = {"CF-Connecting-IP": "9.9.9.9", "X-Chat-IPv4-Client-IP": "4.4.4.4"}
            self.assertEqual((await client.get("/api/widgets/group-a", headers=outsider)).status_code, 200)
            self.assertEqual((await client.get("/api/agent/me", headers=outsider)).status_code, 403)
            response = await client.put("/api/admin/access-restrictions",
                json={"enabled": True, "ips": ["1.1.1.1", "9.9.9.9", "4.4.4.4"], "revision": 0})
            self.assertEqual(response.status_code, 200, response.text)
            response = await self.client.put("/api/admin/access-restrictions",
                headers={"CF-Connecting-IP": "9.9.9.9"},
                json={"enabled": True, "ips": ["9.9.9.9"], "revision": 1})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await client.get("/api/agent/me")).status_code, 403)

    async def test_validation_admin_only_lockout_and_live_persistence(self):
        for ips in ([], ["0.0.0.0/0"], ["127.0.0.1"], ["not-an-ip"], ["9.9.9.9"], ["1.*.1.*"]):
            self.assertEqual((await self.save(ips)).status_code, 400, ips)
        self.assertEqual(self.cloudflare.calls, 0)
        response = await self.save(["1.1.1.1", "2606:4700:4700::1111", "112.134.*.*"])
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        self.assertEqual(saved["ips"], ["1.1.1.1/32", "2606:4700:4700::1111/128", "112.134.0.0/16"])
        self.assertEqual(saved["revision"], 1)
        self.assertFalse(saved["pending"])
        self.assertNotIn("token", json.dumps(saved))
        self.assertEqual((await self.save(["1.1.1.1"])).status_code, 409)
        restarted = self.make_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1)),
                                    base_url=self.client.base_url, headers=self.client.headers,
                                    cookies=self.client.cookies) as client:
            config = (await client.get("/api/admin/config")).json()["access_restrictions"]
            self.assertEqual(config["ips"], saved["ips"])
            self.assertEqual(config["revision"], 1)
        await self.client.post("/api/agent/login",
                               json={"name": "Agent", "password": "agent-test-password"})
        self.assertEqual((await self.save(["1.1.1.1"], revision=1)).status_code, 403)

    async def test_interrupted_sync_is_fail_closed_and_retry_survives_restart(self):
        desired = ["1.1.1.1", "4.4.4.4"]
        self.cloudflare.failure = "before"
        response = await self.save(desired)
        self.assertEqual(response.status_code, 502)
        self.assertTrue((await self.client.get("/api/admin/config")).json()["access_restrictions"]["pending"])
        for address in ("9.9.9.9", "4.4.4.4"):
            self.assertEqual((await self.client.get("/agent",
                headers={"CF-Connecting-IP": address})).status_code, 403)
        self.assertEqual((await self.save(["1.1.1.1"])).status_code, 409)
        self.cloudflare.failure = "after"
        self.assertEqual((await self.save(desired)).status_code, 502)
        restarted = self.make_app()
        self.cloudflare.failure = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted, client=("127.0.0.1", 1)),
                                    base_url=self.client.base_url, headers=self.client.headers,
                                    cookies=self.client.cookies) as client:
            response = await client.put("/api/admin/access-restrictions",
                json={"enabled": True, "ips": desired, "revision": 0})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["revision"], 1)
            self.assertFalse(response.json()["pending"])
            self.assertEqual((await client.get("/agent", headers={"CF-Connecting-IP": "4.4.4.4"})).status_code, 200)
            self.assertEqual((await client.get("/agent", headers={"CF-Connecting-IP": "9.9.9.9"})).status_code, 403)

    async def test_unrestricted_still_requires_login_and_never_opens_machine_api(self):
        self.assertEqual((await self.save([], enabled=False)).status_code, 200)
        outsider = {"CF-Connecting-IP": "4.4.4.4"}
        self.assertEqual((await self.client.get("/agent", headers=outsider)).status_code, 200)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1)),
                                    base_url=self.client.base_url, headers=self.client.headers) as client:
            self.assertEqual((await client.get("/api/agent/me", headers=outsider)).status_code, 401)
            self.assertEqual((await client.get("/api/machine/me", headers=outsider)).status_code, 403)

    async def test_removing_an_ip_ends_its_already_open_agent_stream(self):
        endpoint = next(route.endpoint for route in self.app.routes if route.path == "/api/agent/stream")
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        request = Request({
            "type": "http", "method": "GET", "path": "/api/agent/stream",
            "headers": [(b"cookie", ("agent_session=" + self.client.cookies["agent_session"]).encode())],
            "client": ("9.9.9.9", 1), "query_string": b"",
            "state": {"ip_source": "cloudflare_tunnel"},
        }, receive)
        iterator = endpoint(request, None).body_iterator
        await anext(iterator)
        self.assertEqual((await self.save(["1.1.1.1"])).status_code, 200)
        try:
            self.assertIn("event: denied", await asyncio.wait_for(anext(iterator), 2))
        finally:
            await iterator.aclose()


class CloudflareTests(unittest.TestCase):
    def test_patch_targets_one_rule_and_requires_readback_confirmation(self):
        client = Cloudflare("test-credential", "a" * 32, "b" * 32, "c" * 32)
        rule = {"id": "c" * 32, "action": "block", "enabled": True,
                "expression": "previous", "description": "Staging"}
        responses = [
            {"rules": [rule]}, {"rules": [{**rule, "expression": "target"}]},
            {"rules": [{**rule, "expression": "target"}]},
        ]
        def response(request, timeout):
            return BytesIO(json.dumps({"success": True, "result": responses.pop(0)}).encode())
        with patch("access_restrictions.urlopen", side_effect=response) as send:
            client.synchronize("previous", "target")
        self.assertEqual([call.args[0].method for call in send.call_args_list], ["GET", "PATCH", "GET"])
        patch_request = send.call_args_list[1].args[0]
        self.assertTrue(patch_request.full_url.endswith("/rules/" + "c" * 32))
        self.assertEqual(json.loads(patch_request.data)["expression"], "target")
        with patch.object(client, "rule", return_value={**rule, "expression": "external"}):
            with self.assertRaises(AccessConflict):
                client.synchronize("previous", "target")
        with patch.object(client, "rule", return_value=rule), patch.object(client, "request"):
            with self.assertRaises(CloudflareError):
                client.synchronize("previous", "target")

    def test_wildcards_and_expression_size_are_validated_before_cloudflare(self):
        self.assertEqual(normalize_ips(["112.134.*.*", "112.134.0.1/16"]), ["112.134.0.0/16"])
        large = normalize_ips([f"2606:4700:ffff:ffff:ffff:ffff:ffff:{4096+i:x}" for i in range(100)])
        with self.assertRaisesRegex(ValueError, "terlalu panjang"):
            expression(HOST, {"enabled": True, "ips": large})
