import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from html import escape
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app import create_app as create_chat_app


_LOGGER = logging.getLogger(__name__)
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_SESSION_COOKIE = "__Host-demo_session"
_PAGES = Path(__file__).resolve().parent / "demo_pages"
# Pengunjung memegang role admin, jadi upload dan ukuran sandbox harus dibatasi.
_MAX_REQUEST_BYTES = 2 * 1024 * 1024
# Foto profil dan logo dibatasi aplikasi 5 MB; base64 di JSON menambah sepertiganya.
_MAX_IMAGE_REQUEST_BYTES = 7 * 1024 * 1024
_IMAGE_UPLOAD_PATH = re.compile(r"/api/admin/(agents/[^/]+/profile|groups/[^/]+/logo)")
_WELCOME_MESSAGE = "Halo! Terima kasih sudah menghubungi Demo Support. Agent kami akan segera membalas."
_MAX_SANDBOX_BYTES = 30 * 1024 * 1024
_SAMPLE_RESPONSES = {
    "halo": "Halo, terima kasih sudah menghubungi kami. Ada yang bisa kami bantu?",
    "cek": "Mohon tunggu sebentar, kami cek dulu ya.",
    "selesai": "Apakah masih ada hal lain yang bisa kami bantu?",
}


class Turnstile:
    VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

    def __init__(self, site_key, secret_key, hostname):
        if not site_key or not secret_key:
            raise ValueError("Site key dan secret key Turnstile harus diisi keduanya.")
        self.site_key = site_key
        self._secret_key = secret_key
        self.hostname = hostname

    async def verify(self, token, address):
        if not token or len(token) > 2048:
            return False
        try:
            result = await asyncio.to_thread(self._siteverify, token, address)
        except (OSError, ValueError) as exc:
            _LOGGER.error("Verifikasi Turnstile gagal dihubungi: %s", exc)
            raise DemoLimit("Verifikasi anti-bot sedang tidak tersedia. Coba lagi nanti.",
                            503, "verify_unavailable", 60) from exc
        if not result.get("success"):
            _LOGGER.warning("Token Turnstile ditolak: %s", result.get("error-codes"))
            return False
        return result.get("hostname") == self.hostname and result.get("action") == "start-demo"

    def _siteverify(self, token, address):
        body = urlencode({"secret": self._secret_key, "response": token, "remoteip": address})
        with urlopen(self.VERIFY_URL, data=body.encode("ascii"), timeout=5) as response:
            return json.load(response)


class DemoRequestError(Exception):
    pass


class DemoLimit(Exception):
    def __init__(self, message, status_code, code, retry_after=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass
class DemoSession:
    session_id: str
    directory: Path
    app: ASGIApp
    lifespan: object
    created_at: float
    last_activity: float
    agent_name: str
    active_requests: int = 0
    active_tasks: set = field(default_factory=set)
    ending: bool = False


class DemoManager:
    def __init__(self, host, data_root, trusted_proxy_ips, *, idle_seconds=1800,
                 max_lifetime_seconds=7200, max_sessions=10, starts_per_hour=3,
                 clock=time.time):
        self.host = host.casefold().rstrip(".")
        if not self.host or len(self.host) > 253 or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in self.host.split(".")):
            raise ValueError("Hostname demo tidak valid.")
        try:
            self.trusted_proxy_hosts = frozenset(str(ip_address(value)) for value in trusted_proxy_ips)
        except ValueError as exc:
            raise ValueError("Proxy demo harus berupa alamat IP literal.") from exc
        if not self.trusted_proxy_hosts or any(
                not ip_address(value).is_private for value in self.trusted_proxy_hosts):
            raise ValueError("Proxy demo harus memakai alamat IP privat yang eksplisit.")
        if idle_seconds <= 0 or max_lifetime_seconds < idle_seconds or max_sessions <= 0 or starts_per_hour <= 0:
            raise ValueError("Batas waktu dan jumlah sandbox tidak valid.")
        self.root = Path(data_root).resolve()
        self.idle_seconds = idle_seconds
        self.max_lifetime_seconds = max_lifetime_seconds
        self.max_sessions = max_sessions
        self.starts_per_hour = starts_per_hour
        self.clock = clock
        self.sessions: dict[str, DemoSession] = {}
        self._attempts: dict[str, list[float]] = {}
        self._lock = asyncio.Lock()
        self._secret: bytes | None = None

    async def startup(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self._secret = self._load_secret()
        now = self.clock()
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir() or not _SESSION_ID.fullmatch(directory.name):
                continue
            metadata_path = directory / "session.json"
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                _LOGGER.error("Menghapus metadata sandbox rusak %s: %s", directory.name, exc)
                self._remove_directory(directory, directory.name)
                continue
            session_id = directory.name
            created_at = metadata.get("created_at")
            last_activity = metadata.get("last_activity")
            if (metadata.get("id") != session_id or isinstance(created_at, bool)
                    or not isinstance(created_at, (int, float)) or isinstance(last_activity, bool)
                    or not isinstance(last_activity, (int, float))):
                _LOGGER.error("Menghapus metadata sandbox tidak valid %s", session_id)
                self._remove_directory(directory, session_id)
                continue
            if self._expired(created_at, last_activity, now):
                self._remove_directory(directory, session_id)
                continue
            database = directory / "chat.sqlite3"
            if not database.is_file():
                _LOGGER.error("Menghapus sandbox %s karena database-nya hilang", session_id)
                self._remove_directory(directory, session_id)
                continue
            session = await self._make_session(session_id, directory, created_at, last_activity)
            self.sessions[session_id] = session

    def _load_secret(self):
        secret_path = self.root / ".demo-secret"
        if not secret_path.exists() and any(
                item.is_dir() and _SESSION_ID.fullmatch(item.name) for item in self.root.iterdir()):
            raise RuntimeError("Kunci demo hilang sementara sandbox lama masih tersimpan.")
        try:
            descriptor = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            secret = secret_path.read_bytes()
            os.chmod(secret_path, 0o600)
        else:
            secret = secrets.token_bytes(32)
            with os.fdopen(descriptor, "wb") as key_file:
                key_file.write(secret)
        if len(secret) != 32:
            raise RuntimeError("Kunci demo harus tepat 32 byte.")
        return secret

    def verify_proxy(self, request: Request):
        if not request.client or request.client.host not in self.trusted_proxy_hosts:
            raise DemoRequestError("Koneksi harus melalui konektor Cloudflare yang dikonfigurasi.")
        if (request.headers.getlist("x-forwarded-proto") != ["https"]
                or len(request.headers.getlist("cf-connecting-ip")) != 1
                or any(header in request.headers for header in ("forwarded", "x-real-ip"))):
            raise DemoRequestError("Metadata Cloudflare Tunnel tidak valid.")
        try:
            return str(ip_address(request.headers["cf-connecting-ip"]))
        except ValueError as exc:
            raise DemoRequestError("Alamat pengunjung Cloudflare tidak valid.") from exc

    def _agent_password(self, session_id):
        if self._secret is None:
            raise RuntimeError("Manager demo belum siap.")
        return hmac.new(self._secret, b"agent:" + session_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]

    def _new_chat_app(self, session_id, directory):
        if self._secret is None:
            raise RuntimeError("Manager demo belum siap.")
        app = create_chat_app(
            directory / "chat.sqlite3",
            public_origin=f"https://{self.host}",
            trusted_proxy_ips=tuple(self.trusted_proxy_hosts),
            public_demo=True,
        )
        # Banyak pengunjung datang lewat IPv6; DB-IP City Lite juga mencakupnya.
        app.state.geolocator.allow_ipv6 = True
        return app

    def _seed_demo(self, app, session_id):
        username = f"demo-{session_id[:8]}"
        store = app.state.store
        store.save_group("demo", "Demo Support")
        store.save_widget(
            "demo", title="Demo Chat", greeting="Halo! Silakan mulai demo chat.",
            group_id="demo", select_group=False, allowed_groups=[],
            categories=["Pertanyaan umum", "Informasi produk"], category_required=False,
            welcome_message=_WELCOME_MESSAGE,
            embed_origins=[f"https://{self.host}"],
        )
        store.create_agent(username, self._agent_password(session_id), role="admin",
                           groups=["demo"], chat_limit=3)
        for shortcut, text in _SAMPLE_RESPONSES.items():
            store.save_canned_response("demo", shortcut, text)

    async def _make_session(self, session_id, directory, created_at, last_activity):
        app = self._new_chat_app(session_id, directory)
        username = f"demo-{session_id[:8]}"
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        return DemoSession(session_id, directory, app, lifespan, created_at, last_activity, username)

    def _write_metadata(self, session):
        metadata_path = session.directory / "session.json"
        temporary_path = session.directory / "session.json.tmp"
        temporary_path.write_text(json.dumps({
            "id": session.session_id,
            "created_at": session.created_at,
            "last_activity": session.last_activity,
        }), encoding="utf-8")
        os.chmod(temporary_path, 0o600)
        temporary_path.replace(metadata_path)

    def _expired(self, created_at, last_activity, now):
        return (now - last_activity >= self.idle_seconds
                or now - created_at >= self.max_lifetime_seconds)

    def _remove_directory(self, directory, session_id):
        resolved = directory.resolve()
        if (not _SESSION_ID.fullmatch(session_id) or resolved.name != session_id
                or resolved.parent != self.root):
            raise RuntimeError("Path sandbox di luar direktori yang diizinkan.")
        if resolved.exists():
            shutil.rmtree(resolved)

    async def create_session(self, address):
        await self.expire()
        # Satu pelanggan IPv6 biasanya menguasai seluruh /64.
        if ip_address(address).version == 6:
            address = str(ip_network(f"{address}/64", strict=False))
        async with self._lock:
            now = self.clock()
            for previous_address, previous_attempts in tuple(self._attempts.items()):
                recent = [timestamp for timestamp in previous_attempts if now - timestamp < 3600]
                if recent:
                    self._attempts[previous_address] = recent
                else:
                    del self._attempts[previous_address]
            attempts = self._attempts.get(address, [])
            if len(attempts) >= self.starts_per_hour:
                self._attempts[address] = attempts
                raise DemoLimit("Batas pembuatan demo tercapai. Coba lagi nanti.", 429, "rate_limit", 3600)
            if len(self.sessions) >= self.max_sessions:
                raise DemoLimit("Semua sandbox demo sedang digunakan. Coba lagi beberapa saat.", 503, "full", 60)
            attempts.append(now)
            self._attempts[address] = attempts
            session_id = secrets.token_hex(16)
            while (session_id in self.sessions or (self.root / session_id).exists()):
                session_id = secrets.token_hex(16)
            directory = self.root / session_id
            directory.mkdir(mode=0o700)
            os.chmod(directory, 0o700)
            entered = False
            registered = False
            lifespan = None
            try:
                app = self._new_chat_app(session_id, directory)
                username = f"demo-{session_id[:8]}"
                self._seed_demo(app, session_id)
                lifespan = app.router.lifespan_context(app)
                await lifespan.__aenter__()
                entered = True
                session = DemoSession(session_id, directory, app, lifespan, now, now, username)
                self._write_metadata(session)
                self.sessions[session_id] = session
                registered = True
                return session
            finally:
                if not registered:
                    if entered and lifespan is not None:
                        await lifespan.__aexit__(None, None, None)
                    self._remove_directory(directory, session_id)

    async def find(self, session_id):
        await self.expire()
        async with self._lock:
            session = self.sessions.get(session_id)
            return None if not session or session.ending else session

    async def acquire(self, session_id, *, activity=False):
        await self.expire()
        async with self._lock:
            session = self.sessions.get(session_id)
            if not session or session.ending:
                return None
            now = self.clock()
            if self._expired(session.created_at, session.last_activity, now):
                session.ending = True
                if session.active_requests == 0:
                    self.sessions.pop(session_id)
                    close_now = session
                else:
                    close_now = None
            else:
                close_now = None
                if activity:
                    session.last_activity = now
                    self._write_metadata(session)
                task = asyncio.current_task()
                if task is None:
                    raise RuntimeError("Request demo harus berjalan dalam task asyncio.")
                session.active_requests += 1
                session.active_tasks.add(task)
                return session
        if close_now:
            await self._close_session(close_now, remove=True)
        return None

    async def release(self, session_id):
        close_now = None
        async with self._lock:
            session = self.sessions.get(session_id)
            if not session:
                return
            task = asyncio.current_task()
            if task is not None:
                session.active_tasks.discard(task)
            session.active_requests -= 1
            if session.active_requests < 0:
                raise RuntimeError("Jumlah request sandbox negatif.")
            if session.ending and session.active_requests == 0:
                self.sessions.pop(session_id)
                close_now = session
        if close_now:
            await self._close_session(close_now, remove=True)

    async def touch(self, session_id):
        await self.expire()
        async with self._lock:
            session = self.sessions.get(session_id)
            if not session or session.ending:
                return False
            session.last_activity = self.clock()
            self._write_metadata(session)
            return True

    async def end_session(self, session_id):
        close_now = None
        cancel_tasks = []
        async with self._lock:
            session = self.sessions.get(session_id)
            if not session:
                return False
            session.ending = True
            cancel_tasks = list(session.active_tasks)
            if session.active_requests == 0:
                self.sessions.pop(session_id)
                close_now = session
        for task in cancel_tasks:
            task.cancel()
        if close_now:
            await self._close_session(close_now, remove=True)
        return True

    async def expire(self):
        now = self.clock()
        close_now = []
        cancel_tasks = []
        async with self._lock:
            for session_id, session in tuple(self.sessions.items()):
                if not session.ending and self._expired(session.created_at, session.last_activity, now):
                    session.ending = True
                if session.ending:
                    cancel_tasks.extend(session.active_tasks)
                    if session.active_requests == 0:
                        self.sessions.pop(session_id)
                        close_now.append(session)
        for task in cancel_tasks:
            task.cancel()
        for session in close_now:
            await self._close_session(session, remove=True)

    async def _close_session(self, session, *, remove):
        try:
            await session.lifespan.__aexit__(None, None, None)
        finally:
            if remove:
                self._remove_directory(session.directory, session.session_id)

    async def cleanup_loop(self):
        while True:
            await asyncio.sleep(30)
            await self.expire()

    async def shutdown(self):
        async with self._lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        tasks = {task for session in sessions for task in session.active_tasks}
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        for session in sessions:
            await self._close_session(session, remove=False)


class DemoHostRouter:
    """Satu hostname untuk semua; cookie menentukan sandbox yang melayani aplikasi chat."""

    def __init__(self, app: FastAPI, manager: DemoManager):
        self.app = app
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await PlainTextResponse("Not found", status_code=404)(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        hosts = request.headers.getlist("host")
        if len(hosts) != 1:
            await PlainTextResponse("Invalid host", status_code=400)(scope, receive, send)
            return
        if hosts[0].casefold().rstrip(".") != self.manager.host:
            await PlainTextResponse("Not found", status_code=404)(scope, receive, send)
            return
        try:
            self.manager.verify_proxy(request)
        except DemoRequestError as exc:
            await PlainTextResponse(str(exc), status_code=403)(scope, receive, send)
            return
        path = request.url.path
        writing = request.method not in {"GET", "HEAD"}
        if writing:
            limit = _MAX_IMAGE_REQUEST_BYTES if _IMAGE_UPLOAD_PATH.fullmatch(path) else _MAX_REQUEST_BYTES
            receive = await _limited_body(receive, limit)
            if receive is None:
                await PlainTextResponse(f"Upload demo maksimal {limit // (1024 * 1024)} MB",
                                        status_code=413)(scope, request.receive, send)
                return
        if path in {"/", "/sandbox", "/site"} or path.startswith(("/api/demo/", "/__demo/")):
            await self.app(scope, receive, send)
            return
        session_id = request.cookies.get(_SESSION_COOKIE)
        session = await self.manager.acquire(session_id, activity=writing) if session_id else None
        if not session:
            if request.method == "GET" and (path == "/agent" or path.startswith("/chat/")):
                response = RedirectResponse("/?expired=1", status_code=303)
            else:
                response = PlainTextResponse("Demo expired", status_code=410)
            await response(scope, receive, send)
            return
        try:
            if writing and sum(item.stat().st_size for item in session.directory.iterdir()
                               if item.is_file()) >= _MAX_SANDBOX_BYTES:
                await PlainTextResponse("Penyimpanan sandbox penuh", status_code=507)(scope, receive, send)
                return
            await session.app(scope, receive, send)
        finally:
            await self.manager.release(session_id)


async def _limited_body(receive, limit):
    """Baca body sampai batas, lalu putar ulang untuk aplikasi; None bila terlalu besar."""
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        body += message.get("body", b"")
        if len(body) > limit:
            return None
        if not message.get("more_body"):
            break
    pending = [{"type": "http.request", "body": bytes(body), "more_body": False}]
    if message["type"] != "http.request":
        pending = [message]

    async def replay():
        return pending.pop() if pending else await receive()

    return replay


def _render_page(name, values):
    page = (_PAGES / name).read_text(encoding="utf-8")
    values = {"STYLE": (_PAGES / "style.css").read_text(encoding="utf-8"),
              "COMMON": (_PAGES / "common.js").read_text(encoding="utf-8"), **values}
    for key, value in values.items():
        page = page.replace("{{" + key + "}}", value)
    return page


def _landing_page(site_key=None):
    script = ("<script src=\"https://challenges.cloudflare.com/turnstile/v0/api.js"
              "?render=explicit&onload=renderTurnstile\" async defer></script>")
    return _render_page("landing.html", {
        "SITE_KEY": escape(site_key or ""),
        "TURNSTILE": script if site_key else "",
    })


def create_gateway(manager=None, turnstile=None):
    if manager is None:
        host = os.environ.get("CHAT_DEMO_HOST", "demo.example.test")
        proxy_ips = tuple(value.strip() for value in os.environ.get(
            "CHAT_DEMO_TRUSTED_PROXY_IPS", "172.18.0.2").split(",") if value.strip())
        data_root = Path(os.environ.get("CHAT_DEMO_DATA_DIR", "/app/demo-data/sessions"))
        manager = DemoManager(host, data_root, proxy_ips)
        site_key = os.environ.get("CHAT_DEMO_TURNSTILE_SITE_KEY", "")
        secret_key = os.environ.get("CHAT_DEMO_TURNSTILE_SECRET", "")
        if site_key or secret_key:
            turnstile = Turnstile(site_key, secret_key, manager.host)

    @asynccontextmanager
    async def lifespan(_app):
        await manager.startup()
        async with asyncio.TaskGroup() as tasks:
            cleanup = tasks.create_task(manager.cleanup_loop())
            try:
                yield
            finally:
                cleanup.cancel()
                await manager.shutdown()

    gateway = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    origin = f"https://{manager.host}"
    page_headers = {
        "Cache-Control": "no-store", "Pragma": "no-cache",
        "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow",
    }
    # Semua sandbox berbagi satu origin, jadi data browser sandbox lama harus dibuang.
    reset_headers = {"Cache-Control": "no-store", "Clear-Site-Data": '"storage"'}
    cookie_options = {"path": "/", "secure": True, "httponly": True, "samesite": "lax"}

    @gateway.get("/")
    def landing():
        return HTMLResponse(_landing_page(turnstile.site_key if turnstile else None),
                            headers=page_headers)

    def require_origin(request):
        if request.headers.getlist("origin") != [origin]:
            raise HTTPException(403, "Origin demo tidak valid.")

    async def current_session(request):
        session_id = request.cookies.get(_SESSION_COOKIE)
        return await manager.find(session_id) if session_id else None

    def session_links(session):
        # ID di fragment tidak ikut terkirim ke server atau log saat link dibuka.
        return {
            "sandbox_url": origin + "/sandbox",
            "customer_url": origin + "/chat/demo",
            "agent_url": origin + "/agent",
            "site_url": origin + "/site",
            "invite_url": f"{origin}/#join={session.session_id}",
            "agent_name": session.agent_name,
            "agent_password": manager._agent_password(session.session_id),
        }

    def session_response(session, status_code, *, switched=False):
        response = JSONResponse(
            {**session_links(session), "max_lifetime_seconds": manager.max_lifetime_seconds},
            status_code=status_code,
            headers=reset_headers if switched else {"Cache-Control": "no-store"})
        if switched:
            response.delete_cookie("agent_session", path="/")
        remaining = session.created_at + manager.max_lifetime_seconds - manager.clock()
        response.set_cookie(_SESSION_COOKIE, session.session_id,
                            max_age=max(1, int(remaining)), **cookie_options)
        return response

    @gateway.get("/api/demo/sessions/current")
    async def get_current_demo(request: Request):
        session = await current_session(request)
        if session:
            return session_response(session, 200)
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        if _SESSION_COOKIE in request.cookies:
            response.delete_cookie(_SESSION_COOKIE, **cookie_options)
        return response

    @gateway.post("/api/demo/sessions")
    async def create_demo(request: Request):
        require_origin(request)
        try:
            address = manager.verify_proxy(request)
            session = await current_session(request)
            if session:
                return session_response(session, 200)
            if turnstile and not await turnstile.verify(
                    request.headers.get("cf-turnstile-response", ""), address):
                return JSONResponse({"detail": "Verifikasi anti-bot gagal. Coba lagi.",
                                     "code": "verify_failed"}, status_code=403)
            session = await manager.create_session(address)
        except DemoRequestError as exc:
            raise HTTPException(403, str(exc)) from exc
        except DemoLimit as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            return JSONResponse({"detail": str(exc), "code": exc.code},
                                status_code=exc.status_code, headers=headers)
        return session_response(session, 201, switched=True)

    @gateway.post("/api/demo/sessions/join")
    async def join_demo(request: Request):
        require_origin(request)
        try:
            body = await request.json()
        except ValueError:
            body = None
        session_id = body.get("id") if isinstance(body, dict) else None
        session = await manager.find(session_id) if isinstance(session_id, str) else None
        if not session:
            return JSONResponse({"detail": "Sandbox sudah berakhir.", "code": "gone"}, status_code=410)
        return session_response(
            session, 200, switched=request.cookies.get(_SESSION_COOKIE) != session_id)

    @gateway.get("/sandbox")
    async def sandbox_page(request: Request):
        session = await current_session(request)
        if not session:
            return RedirectResponse("/?expired=1", status_code=303)
        await manager.touch(session.session_id)
        values = {key.upper(): escape(value) for key, value in session_links(session).items()}
        return HTMLResponse(_render_page("session.html", values), headers=page_headers)

    @gateway.get("/site")
    async def example_site(request: Request):
        session = await current_session(request)
        if not session:
            return RedirectResponse("/?expired=1", status_code=303)
        await manager.touch(session.session_id)
        return HTMLResponse(_render_page("site.html", {}), headers=page_headers)

    @gateway.post("/__demo/activity")
    async def demo_activity(request: Request):
        require_origin(request)
        session_id = request.cookies.get(_SESSION_COOKIE)
        if not session_id or not await manager.touch(session_id):
            return PlainTextResponse("Demo expired", status_code=410)
        return Response(status_code=204)

    @gateway.post("/__demo/end")
    async def end_demo(request: Request):
        require_origin(request)
        session_id = request.cookies.get(_SESSION_COOKIE)
        if session_id:
            await manager.end_session(session_id)
        response = Response(status_code=204, headers=reset_headers)
        response.delete_cookie(_SESSION_COOKIE, **cookie_options)
        response.delete_cookie("agent_session", path="/")
        return response

    return DemoHostRouter(gateway, manager)


app = create_gateway()
