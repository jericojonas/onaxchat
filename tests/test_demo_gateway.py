import asyncio
import base64
import tempfile
import unittest
from pathlib import Path

import httpx

from demo_gateway import DemoLimit, DemoManager, Turnstile, create_gateway


class DemoGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.now = 10000.0
        self.manager = DemoManager(
            "demo.example.test", Path(self.directory.name), ("172.18.0.2",),
            idle_seconds=30, max_lifetime_seconds=120, max_sessions=3,
            starts_per_hour=3, clock=lambda: self.now,
        )
        await self.manager.startup()
        self.router = create_gateway(self.manager)

    async def asyncTearDown(self):
        await self.manager.shutdown()

    async def test_each_visitor_gets_a_separate_database_and_limited_agent(self):
        first = await self.manager.create_session("198.51.100.10")
        second = await self.manager.create_session("198.51.100.11")

        self.assertNotEqual(first.app.state.store.path, second.app.state.store.path)
        self.assertIn("demo", [item["id"] for item in first.app.state.store.widgets()])
        with first.app.state.store.connect() as db:
            agent = db.execute("SELECT role FROM agents").fetchone()
        self.assertEqual(agent["role"], "admin")
        self.assertNotEqual(
            self.manager._agent_password(first.session_id),
            self.manager._agent_password(second.session_id),
        )

        self.assertTrue(await self.manager.end_session(first.session_id))
        self.assertFalse(first.directory.exists())
        self.assertTrue(second.directory.exists())

    async def test_idle_expiry_and_maximum_lifetime_remove_only_expired_sandboxes(self):
        idle = await self.manager.create_session("198.51.100.20")
        active = await self.manager.create_session("198.51.100.21")
        self.now += 20
        self.assertTrue(await self.manager.touch(active.session_id))
        self.now += 11
        await self.manager.expire()
        self.assertFalse(idle.directory.exists())
        self.assertTrue(active.directory.exists())

        self.now += 90
        await self.manager.expire()
        self.assertFalse(active.directory.exists())

    async def test_idle_expiry_cancels_a_long_lived_request_before_deleting_data(self):
        session = await self.manager.create_session("198.51.100.25")
        entered = asyncio.Event()

        async def hold_request():
            acquired = await self.manager.acquire(session.session_id)
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                await self.manager.release(session.session_id)

        task = asyncio.create_task(hold_request())
        await entered.wait()
        self.now += 31
        await self.manager.expire()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(session.directory.exists())

    async def test_session_and_rate_limits_are_enforced(self):
        manager = DemoManager(
            "demo.example.test", Path(self.directory.name) / "limited", ("172.18.0.2",),
            idle_seconds=30, max_lifetime_seconds=120, max_sessions=1,
            starts_per_hour=1, clock=lambda: self.now,
        )
        await manager.startup()
        try:
            session = await manager.create_session("198.51.100.30")
            with self.assertRaises(DemoLimit) as capacity:
                await manager.create_session("198.51.100.31")
            self.assertEqual(capacity.exception.status_code, 503)
            await manager.end_session(session.session_id)
            with self.assertRaises(DemoLimit) as rate_limit:
                await manager.create_session("198.51.100.30")
            self.assertEqual(rate_limit.exception.status_code, 429)
        finally:
            await manager.shutdown()

    async def test_public_gateway_requires_trusted_proxy_and_authenticates_agent_routes(self):
        transport = httpx.ASGITransport(app=self.router, client=("172.18.0.2", 1234))
        headers = {
            "x-forwarded-proto": "https",
            "cf-connecting-ip": "198.51.100.40",
            "origin": "https://demo.example.test",
        }
        async with httpx.AsyncClient(transport=transport, base_url="https://demo.example.test",
                                     headers=headers) as client:
            landing = await client.get("/")
            self.assertEqual(landing.headers["referrer-policy"], "no-referrer")
            created = await client.post("/api/demo/sessions")
            self.assertEqual(created.status_code, 201, created.text)
            data = created.json()
            for key in ("sandbox_url", "customer_url", "agent_url", "invite_url"):
                self.assertTrue(data[key].startswith("https://demo.example.test/"), data[key])
            self.assertEqual((await client.get("/api/demo/sessions")).status_code, 405)

            home = await client.get("/sandbox")
            self.assertEqual(home.status_code, 200)
            self.assertEqual(home.headers["cache-control"], "no-store")
            self.assertIn(data["agent_password"], home.text)
            self.assertNotIn("{{", home.text)
            upload = await client.post("/api/customer/chats/not-a-chat/files", content=b"demo")
            self.assertEqual(upload.status_code, 403)
            self.assertEqual((await client.get("/api/widgets")).status_code, 200)
            customer_page = await client.get("/chat/demo")
            self.assertIn('data-public-demo="true"', customer_page.text)
            styles = await client.get("/static/app.css")
            self.assertIn('[data-public-demo="true"] #attach-image', styles.text)
            self.assertEqual((await client.get("/api/agent/me")).status_code, 401)
            login = await client.post("/api/agent/login", headers={"x-requested-with": "chat-platform"}, json={
                "name": data["agent_name"], "password": data["agent_password"]})
            self.assertEqual(login.status_code, 200, login.text)
            self.assertEqual((await client.get("/api/agent/me")).status_code, 200)
            config = await client.get("/api/admin/config")
            self.assertEqual(config.status_code, 200)
            self.assertTrue(config.json()["widgets"][0]["welcome_message"])
            me = (await client.get("/api/agent/me")).json()
            photo = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * (3 * 1024 * 1024)).decode()
            for path, body in ((f"agents/{me['id']}/profile", {"display_name": "Demo", "photo": photo}),
                               ("groups/demo/logo", {"photo": photo})):
                saved = await client.put(f"/api/admin/{path}", json=body,
                                         headers={"x-requested-with": "chat-platform"})
                self.assertEqual(saved.status_code, 200, saved.text)
            self.assertIn('data-widget="demo"', (await client.get("/site")).text)
            framed = await client.get("/widget/demo?embed=1&parent_origin=https%3A%2F%2Fdemo.example.test")
            self.assertIn("frame-ancestors 'self' https://demo.example.test",
                          framed.headers["content-security-policy"])
            oversized = await client.post("/api/agent/login", content=b"x" * (2 * 1024 * 1024 + 1))
            self.assertEqual(oversized.status_code, 413)
            (next(iter(self.manager.sessions.values())).directory / "filler").write_bytes(
                b"x" * (30 * 1024 * 1024))
            self.assertEqual((await client.post("/api/agent/logout")).status_code, 507)
            self.assertEqual((await client.post("/__demo/activity")).status_code, 204)

            ended = await client.post("/__demo/end")
            self.assertEqual(ended.status_code, 204)
            self.assertEqual(ended.headers["clear-site-data"], '"storage"')
            self.assertEqual(len(self.manager.sessions), 0)
            self.assertEqual((await client.get("/api/widgets")).status_code, 410)
            stale = await client.get("/agent")
            self.assertEqual((stale.status_code, stale.headers["location"]), (303, "/?expired=1"))

        async with httpx.AsyncClient(transport=transport, base_url=f"https://{'a' * 32}.example.test",
                                     headers=headers) as client:
            self.assertEqual((await client.get("/")).status_code, 404)

        untrusted = httpx.ASGITransport(app=self.router, client=("172.18.0.3", 1234))
        async with httpx.AsyncClient(transport=untrusted, base_url="https://demo.example.test",
                                     headers=headers) as client:
            self.assertEqual((await client.get("/")).status_code, 403)

    async def test_invite_joins_an_existing_sandbox_and_clears_data_from_another(self):
        transport = httpx.ASGITransport(app=self.router, client=("172.18.0.2", 1234))
        headers = {
            "x-forwarded-proto": "https",
            "cf-connecting-ip": "198.51.100.60",
            "origin": "https://demo.example.test",
        }
        async with httpx.AsyncClient(transport=transport, base_url="https://demo.example.test",
                                     headers=headers) as host:
            created = await host.post("/api/demo/sessions")
            self.assertEqual(created.headers["clear-site-data"], '"storage"')
            session_id = created.json()["invite_url"].split("#join=")[1]

        async with httpx.AsyncClient(transport=transport, base_url="https://demo.example.test",
                                     headers=headers) as guest:
            joined = await guest.post("/api/demo/sessions/join", json={"id": session_id})
            self.assertEqual(joined.json()["agent_name"], created.json()["agent_name"])
            self.assertIn("clear-site-data", joined.headers)
            self.assertEqual((await guest.get("/chat/demo")).status_code, 200)
            again = await guest.post("/api/demo/sessions/join", json={"id": session_id})
            self.assertNotIn("clear-site-data", again.headers)
            for body in ({"id": "0" * 32}, {"id": 5}, []):
                self.assertEqual(
                    (await guest.post("/api/demo/sessions/join", json=body)).status_code, 410)
            foreign = await guest.post("/api/demo/sessions/join", json={"id": session_id},
                                       headers={"origin": "https://evil.test"})
            self.assertEqual(foreign.status_code, 403)
        self.assertEqual(len(self.manager.sessions), 1)

    async def test_visitor_keeps_one_sandbox_across_reloads(self):
        transport = httpx.ASGITransport(app=self.router, client=("172.18.0.2", 1234))
        headers = {
            "x-forwarded-proto": "https",
            "cf-connecting-ip": "198.51.100.70",
            "origin": "https://demo.example.test",
        }
        async with httpx.AsyncClient(transport=transport, base_url="https://demo.example.test",
                                     headers=headers) as client:
            self.assertEqual((await client.get("/api/demo/sessions/current")).status_code, 204)
            created = await client.post("/api/demo/sessions")
            cookie = created.headers["set-cookie"]
            for attribute in ("__Host-demo_session=", "HttpOnly", "Secure", "Path=/"):
                self.assertIn(attribute, cookie)
            self.assertNotIn("Domain=", cookie)

            restored = await client.get("/api/demo/sessions/current")
            self.assertEqual(restored.json(), created.json())
            for _ in range(5):
                again = await client.post("/api/demo/sessions")
                self.assertEqual(again.status_code, 200)
                self.assertEqual(again.json(), created.json())
            self.assertEqual(len(self.manager.sessions), 1)

            await self.manager.end_session(next(iter(self.manager.sessions)))
            stale = await client.get("/api/demo/sessions/current")
            self.assertEqual(stale.status_code, 204)
            self.assertIn("Max-Age=0", stale.headers["set-cookie"])

    async def test_ipv6_addresses_in_one_subnet_share_the_rate_limit(self):
        for suffix in ("1", "2", "3"):
            session = await self.manager.create_session(f"2001:db8:1:2::{suffix}")
            await self.manager.end_session(session.session_id)
        with self.assertRaises(DemoLimit) as limited:
            await self.manager.create_session("2001:db8:1:2:ffff::4")
        self.assertEqual(limited.exception.status_code, 429)
        await self.manager.create_session("2001:db8:1:3::1")

    async def test_turnstile_is_required_to_create_but_not_to_restore(self):
        turnstile = Turnstile("site-key", "secret-key", "demo.example.test")
        replies = []
        turnstile._siteverify = lambda token, address: replies.pop(0)
        router = create_gateway(self.manager, turnstile)
        transport = httpx.ASGITransport(app=router, client=("172.18.0.2", 1234))
        headers = {
            "x-forwarded-proto": "https",
            "cf-connecting-ip": "198.51.100.80",
            "origin": "https://demo.example.test",
        }
        valid = {"success": True, "hostname": "demo.example.test", "action": "start-demo"}
        async with httpx.AsyncClient(transport=transport, base_url="https://demo.example.test",
                                     headers=headers) as client:
            self.assertIn('data-sitekey="site-key"', (await client.get("/")).text)
            self.assertNotIn("secret-key", (await client.get("/")).text)
            self.assertEqual((await client.post("/api/demo/sessions")).status_code, 403)
            for rejected in ({"success": False}, {**valid, "hostname": "evil.test"},
                             {**valid, "action": "other"}):
                replies.append(rejected)
                response = await client.post("/api/demo/sessions",
                                             headers={"cf-turnstile-response": "token"})
                self.assertEqual(response.status_code, 403)
            self.assertEqual(len(self.manager.sessions), 0)

            replies.append(valid)
            created = await client.post("/api/demo/sessions",
                                        headers={"cf-turnstile-response": "token"})
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual((await client.post("/api/demo/sessions")).status_code, 200)

    async def test_turnstile_outage_does_not_create_a_sandbox(self):
        turnstile = Turnstile("site-key", "secret-key", "demo.example.test")

        def unreachable(token, address):
            raise OSError("unreachable")

        turnstile._siteverify = unreachable
        with self.assertRaises(DemoLimit) as outage:
            await turnstile.verify("token", "198.51.100.81")
        self.assertEqual(outage.exception.status_code, 503)

    async def test_active_sessions_survive_manager_restart(self):
        session = await self.manager.create_session("198.51.100.50")
        directory = session.directory
        await self.manager.shutdown()

        restored = DemoManager(
            "demo.example.test", Path(self.directory.name), ("172.18.0.2",),
            idle_seconds=30, max_lifetime_seconds=120, max_sessions=3,
            starts_per_hour=3, clock=lambda: self.now,
        )
        await restored.startup()
        try:
            self.assertIn(session.session_id, restored.sessions)
            self.assertTrue(directory.exists())
            self.assertEqual(restored._agent_password(session.session_id),
                             self.manager._agent_password(session.session_id))
        finally:
            await restored.shutdown()


if __name__ == "__main__":
    unittest.main()
