"""Admin-defined panel connections and AI tools (harness), executed by the server for the AI worker.

The worker never receives panel credentials: it sends a tool name and arguments, and the server
checks chat ownership, argument schema, customer consent for write tools, and network targets
before calling the configured panel.
"""

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
import time
import uuid
from urllib.parse import quote, urlsplit

import httpx

import knowledge_base


CONNECTIONS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS harness_connections (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        base_url TEXT NOT NULL,
        auth_type TEXT NOT NULL CHECK(auth_type IN ('none','bearer','header')),
        header_name TEXT NOT NULL DEFAULT '',
        ciphertext TEXT,
        revision INTEGER NOT NULL,
        updated_by TEXT NOT NULL REFERENCES agents(id),
        updated_at REAL NOT NULL
    )
"""
TOOLS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS harness_tools (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL,
        connection_id TEXT NOT NULL REFERENCES harness_connections(id),
        method TEXT NOT NULL CHECK(method IN ('GET','POST','PUT','PATCH','DELETE')),
        path TEXT NOT NULL,
        parameters TEXT NOT NULL,
        access TEXT NOT NULL CHECK(access IN ('read','write')),
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
        revision INTEGER NOT NULL,
        updated_by TEXT NOT NULL REFERENCES agents(id),
        updated_at REAL NOT NULL,
        enabled_by TEXT REFERENCES agents(id),
        enabled_at REAL
    )
"""
RUNS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS harness_runs (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL REFERENCES agents(id),
        request_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        tool_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        access TEXT NOT NULL,
        chat_id TEXT,
        thread_id TEXT,
        consent_event_id TEXT,
        arguments TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','ok','error','uncertain','test')),
        http_status INTEGER,
        result TEXT,
        created_at REAL NOT NULL,
        finished_at REAL,
        UNIQUE(agent_id, request_key)
    )
"""
SCHEMAS = (CONNECTIONS_SCHEMA, TOOLS_SCHEMA, RUNS_SCHEMA)
TABLES = ("harness_connections", "harness_tools", "harness_runs")

TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{1,47}\Z")
PROPERTY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,47}\Z")
HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}\Z")
PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
RESERVED_NAMES = {"selesai", "kabar_pelanggan", "minta_persetujuan"}
FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "cookie", "x-requested-with"}
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
TYPES = {"string", "integer", "number", "boolean"}
MAX_PROPERTIES = 20
MAX_RESPONSE_BYTES = 64 * 1024
MAX_RESULT_CHARS = 16000
REQUEST_TIMEOUT = 15


class HarnessConflict(ValueError):
    pass


class HarnessDenied(PermissionError):
    pass


def ensure_schema(db, *, postgres: bool) -> None:
    if postgres:
        for table in TABLES:
            if not db.execute("SELECT to_regclass(?) IS NOT NULL", (table,)).fetchone()[0]:
                raise ValueError("Tabel harness belum tersedia pada database PostgreSQL.")
        return
    for schema in SCHEMAS:
        db.execute(schema)


def _text(value, label, maximum, *, minimum=1):
    if (not isinstance(value, str) or not minimum <= len(value) <= maximum or value != value.strip()
            or any(ord(char) < 32 and char not in "\n\t" or ord(char) == 127 for char in value)):
        raise ValueError(f"{label} harus berisi {minimum}–{maximum} karakter tanpa karakter kontrol.")
    return value


def _private_hosts():
    return {item.strip().casefold() for item in os.environ.get("CHAT_HARNESS_PRIVATE_HOSTS", "").split(",")
            if item.strip()}


def _allowlisted(hostname, port):
    allowed = _private_hosts()
    return hostname.casefold() in allowed or f"{hostname.casefold()}:{port}" in allowed


def normalize_base_url(value):
    _text(value, "Base URL", 500)
    try:
        parsed = urlsplit(value)
        hostname, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError("Base URL tidak valid.") from None
    if (parsed.scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or "\\" in value):
        raise ValueError("Base URL harus http(s)://host[:port][/path] tanpa kredensial, query, atau fragment.")
    port = port or (443 if parsed.scheme == "https" else 80)
    allowed = _allowlisted(hostname, port)
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if not allowed:
        if parsed.scheme != "https":
            raise ValueError("Panel non-HTTPS hanya untuk host yang diizinkan operator (CHAT_HARNESS_PRIVATE_HOSTS).")
        if hostname.casefold() == "localhost" or (literal is not None and not literal.is_global):
            raise ValueError("Alamat privat/loopback harus diizinkan operator melalui CHAT_HARNESS_PRIVATE_HOSTS.")
    return value.rstrip("/")


async def _check_target(url):
    parsed = urlsplit(url)
    hostname = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if _allowlisted(hostname, port):
        return
    if parsed.scheme != "https":
        raise HarnessDenied("Panel non-HTTPS tidak diizinkan operator.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        raise HarnessDenied("Host panel tidak dapat di-resolve.") from None
    addresses = {ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos}
    if not addresses or any(not address.is_global for address in addresses):
        raise HarnessDenied("Host panel mengarah ke alamat privat yang belum diizinkan operator.")


def normalize_parameters(value):
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else {}
        except ValueError:
            raise ValueError("Parameter harus berupa JSON Schema yang valid.") from None
    if value == {}:
        value = {"type": "object", "properties": {}}
    if (not isinstance(value, dict) or value.get("type") != "object"
            or set(value) - {"type", "properties", "required", "additionalProperties"}
            or value.get("additionalProperties", False) is not False):
        raise ValueError("Parameter harus objek {type: object, properties, required} tanpa properti tambahan.")
    properties = value.get("properties", {})
    if not isinstance(properties, dict) or len(properties) > MAX_PROPERTIES:
        raise ValueError(f"Parameter maksimal {MAX_PROPERTIES} properti.")
    normalized = {}
    for name, item in properties.items():
        if not isinstance(name, str) or not PROPERTY_NAME.fullmatch(name):
            raise ValueError(f"Nama parameter {name!r} tidak valid.")
        if (not isinstance(item, dict) or item.get("type") not in TYPES
                or set(item) - {"type", "description", "enum"}):
            raise ValueError(f"Parameter {name}: tipe harus string, integer, number, atau boolean.")
        entry = {"type": item["type"]}
        if "description" in item:
            entry["description"] = _text(item["description"], f"Deskripsi parameter {name}", 500)
        if "enum" in item:
            enum = item["enum"]
            if (item["type"] != "string" or not isinstance(enum, list) or not 1 <= len(enum) <= 50
                    or any(not isinstance(choice, str) or not 1 <= len(choice) <= 200 for choice in enum)
                    or len(set(enum)) != len(enum)):
                raise ValueError(f"Parameter {name}: enum harus daftar string unik.")
            entry["enum"] = list(enum)
        normalized[name] = entry
    required = value.get("required", [])
    if (not isinstance(required, list) or any(not isinstance(name, str) or name not in normalized for name in required)
            or len(set(required)) != len(required)):
        raise ValueError("Daftar required harus merujuk parameter yang ada.")
    return {"type": "object", "properties": normalized, "required": list(required), "additionalProperties": False}


def validate_arguments(parameters, arguments):
    if not isinstance(arguments, dict):
        raise ValueError("Argumen tool harus berupa objek.")
    properties = parameters["properties"]
    unknown = set(arguments) - set(properties)
    if unknown:
        raise ValueError(f"Argumen tidak dikenal: {', '.join(sorted(unknown))}.")
    missing = [name for name in parameters["required"] if name not in arguments]
    if missing:
        raise ValueError(f"Argumen wajib belum diisi: {', '.join(missing)}.")
    for name, value in arguments.items():
        kind = properties[name]["type"]
        valid = (kind == "string" and isinstance(value, str) and len(value) <= 2000
                 or kind == "boolean" and isinstance(value, bool)
                 or kind == "integer" and type(value) is int
                 or kind == "number" and type(value) in (int, float) and value == value)
        if not valid:
            raise ValueError(f"Argumen {name} harus bertipe {kind}.")
        if "enum" in properties[name] and value not in properties[name]["enum"]:
            raise ValueError(f"Argumen {name} tidak termasuk pilihan yang diizinkan.")
    return dict(arguments)


def _validate_path(path, parameters):
    _text(path, "Path", 500)
    if not path.startswith("/") or "://" in path or "?" in path or "#" in path or "\\" in path:
        raise ValueError("Path harus diawali '/' tanpa query, fragment, atau URL lengkap.")
    for name in PLACEHOLDER.findall(path):
        if name not in parameters["properties"] or name not in parameters["required"]:
            raise ValueError(f"Placeholder {{{name}}} harus berupa parameter wajib.")
    if "{" in PLACEHOLDER.sub("", path) or "}" in PLACEHOLDER.sub("", path):
        raise ValueError("Kurung kurawal pada path tidak valid.")
    return path


def _tool_definition(body):
    if not isinstance(body, dict) or set(body) - {"name", "description", "connection_id", "method", "path",
                                                  "parameters", "access", "revision"}:
        raise ValueError("Format tool tidak valid.")
    name = body.get("name")
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name) or name in RESERVED_NAMES:
        raise ValueError("Nama tool harus huruf kecil/angka/garis bawah (2–48), diawali huruf, dan bukan nama sistem.")
    description = _text(body.get("description"), "Deskripsi tool", 2000, minimum=10)
    method = body.get("method")
    if method not in METHODS:
        raise ValueError("Method HTTP tidak valid.")
    access = body.get("access")
    if access not in ("read", "write"):
        raise ValueError("Jenis akses harus read atau write.")
    if access == "read" and method != "GET":
        raise ValueError("Tool baca hanya boleh memakai GET; gunakan akses write untuk method lain.")
    parameters = normalize_parameters(body.get("parameters", {}))
    path = _validate_path(body.get("path"), parameters)
    return name, description, method, path, parameters, access


def _secret(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096 or value != value.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Kredensial harus 1–4096 karakter tanpa karakter kontrol.")
    return value


def _redact(text, secret):
    return text.replace(secret, "[kredensial]") if secret else text


def _truncate(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= MAX_RESULT_CHARS:
        return value
    return {"terpotong": True, "isi": text[:MAX_RESULT_CHARS]}


class Harness:
    def __init__(self, cipher, *, postgres: bool = False):
        self.cipher = cipher
        self.postgres = postgres

    # ----- helpers -----
    @staticmethod
    def _family(db):
        return knowledge_base._settings(db)

    def _open_secret(self, family, row):
        if row["auth_type"] == "none" or row["ciphertext"] is None:
            return ""
        value = self.cipher._decrypt(family, f"harness-connection:{row['id']}", row["ciphertext"])
        if not isinstance(value, dict) or set(value) != {"secret"}:
            raise ValueError("Kredensial koneksi tidak valid.")
        return _secret(value["secret"])

    @staticmethod
    def _connection_view(row, secret):
        return {"id": row["id"], "name": row["name"], "base_url": row["base_url"],
                "auth_type": row["auth_type"], "header_name": row["header_name"],
                "secret_configured": bool(secret),
                "secret_suffix": secret[-4:] if len(secret) > 8 else None,
                "revision": row["revision"], "updated_at": row["updated_at"]}

    @staticmethod
    def _tool_view(row):
        return {key: row[key] for key in ("id", "name", "description", "connection_id", "method", "path",
                                          "access", "revision", "updated_at", "enabled_at")} | {
            "parameters": json.loads(row["parameters"]), "enabled": bool(row["enabled"]),
            "updated_by_name": row["updated_by_name"], "enabled_by_name": row["enabled_by_name"]}

    # ----- admin -----
    def view_admin(self, store, actor_id):
        with store.connect() as db:
            db.begin_read()
            settings = self._family(db)
            connections = [self._connection_view(row, self._open_secret(settings["family"], row))
                           for row in db.execute("SELECT * FROM harness_connections ORDER BY name")]
            tools = [self._tool_view(row) for row in db.execute(
                "SELECT t.*,u.name AS updated_by_name,e.name AS enabled_by_name FROM harness_tools t "
                "JOIN agents u ON u.id=t.updated_by LEFT JOIN agents e ON e.id=t.enabled_by ORDER BY t.name")]
            runs = [dict(row) | {"arguments": json.loads(row["arguments"]),
                                 "result": json.loads(row["result"]) if row["result"] else None}
                    for row in db.execute(
                        "SELECT r.id,r.tool_name,r.access,r.chat_id,r.status,r.http_status,r.arguments,r.result,"
                        "r.created_at,r.finished_at,r.consent_event_id,a.name AS agent_name FROM harness_runs r "
                        "JOIN agents a ON a.id=r.agent_id ORDER BY r.created_at DESC LIMIT 50")]
            return {"connections": connections, "tools": tools, "runs": runs,
                    "is_owner": actor_id == settings["owner_id"],
                    "private_hosts_configured": bool(_private_hosts())}

    def save_connection(self, store, actor_id, connection_id, body):
        if not isinstance(body, dict) or set(body) - {"name", "base_url", "auth_type", "header_name", "secret",
                                                      "revision"}:
            raise ValueError("Format koneksi tidak valid.")
        name = _text(body.get("name"), "Nama koneksi", 80)
        base_url = normalize_base_url(body.get("base_url"))
        auth_type = body.get("auth_type")
        if auth_type not in ("none", "bearer", "header"):
            raise ValueError("Jenis autentikasi tidak valid.")
        header_name = body.get("header_name") or ""
        if auth_type == "header":
            if not HEADER_NAME.fullmatch(header_name) or header_name.casefold() in FORBIDDEN_HEADERS \
                    or header_name.casefold() == "authorization":
                raise ValueError("Nama header kredensial tidak valid.")
        elif header_name:
            raise ValueError("Nama header hanya untuk autentikasi header.")
        secret = body.get("secret", "")
        with store.connect() as db:
            db.begin_write()
            settings = self._family(db)
            existing = None
            if connection_id is not None:
                existing = db.execute("SELECT * FROM harness_connections WHERE id=?", (connection_id,)).fetchone()
                if existing is None:
                    raise LookupError("Koneksi tidak ditemukan.")
                if body.get("revision") != existing["revision"]:
                    raise HarnessConflict("Koneksi sudah diubah admin lain; muat ulang.")
            if db.execute("SELECT 1 FROM harness_connections WHERE lower(name)=lower(?) AND id!=?",
                          (name, connection_id or "")).fetchone():
                raise ValueError("Nama koneksi sudah dipakai.")
            identity = connection_id or str(uuid.uuid4())
            if auth_type == "none":
                ciphertext = None
            elif secret:
                ciphertext = self.cipher._seal(settings["family"], f"harness-connection:{identity}",
                                               {"secret": _secret(secret)})
            elif existing is not None and existing["auth_type"] != "none" and existing["ciphertext"]:
                ciphertext = existing["ciphertext"]
            else:
                raise ValueError("Kredensial wajib diisi untuk jenis autentikasi ini.")
            timestamp = time.time()
            if existing is None:
                db.execute("INSERT INTO harness_connections VALUES (?,?,?,?,?,?,?,?,?)",
                           (identity, name, base_url, auth_type, header_name, ciphertext, 1, actor_id, timestamp))
            else:
                changed_target = (existing["base_url"] != base_url or existing["auth_type"] != auth_type
                                  or existing["header_name"] != header_name or ciphertext != existing["ciphertext"])
                db.execute("UPDATE harness_connections SET name=?,base_url=?,auth_type=?,header_name=?,ciphertext=?,"
                           "revision=revision+1,updated_by=?,updated_at=? WHERE id=?",
                           (name, base_url, auth_type, header_name, ciphertext, actor_id, timestamp, identity))
                if changed_target:
                    # A tool approved for one target must be re-approved before it reaches a new target.
                    db.execute("UPDATE harness_tools SET enabled=0,enabled_by=NULL,enabled_at=NULL "
                               "WHERE connection_id=?", (identity,))
            return identity

    def delete_connection(self, store, actor_id, connection_id):
        with store.connect() as db:
            db.begin_write()
            self._family(db)
            if db.execute("SELECT 1 FROM harness_tools WHERE connection_id=?", (connection_id,)).fetchone():
                raise HarnessConflict("Hapus atau pindahkan tool yang memakai koneksi ini terlebih dahulu.")
            if db.execute("DELETE FROM harness_connections WHERE id=?", (connection_id,)).rowcount != 1:
                raise LookupError("Koneksi tidak ditemukan.")

    def save_tool(self, store, actor_id, tool_id, body):
        name, description, method, path, parameters, access = _tool_definition(body)
        with store.connect() as db:
            db.begin_write()
            self._family(db)
            if not db.execute("SELECT 1 FROM harness_connections WHERE id=?", (body.get("connection_id"),)).fetchone():
                raise ValueError("Koneksi panel tidak ditemukan.")
            if db.execute("SELECT 1 FROM harness_tools WHERE name=? AND id!=?", (name, tool_id or "")).fetchone():
                raise ValueError("Nama tool sudah dipakai.")
            timestamp = time.time()
            values = (name, description, body["connection_id"], method, path,
                      json.dumps(parameters, ensure_ascii=False, separators=(",", ":")), access)
            if tool_id is None:
                identity = str(uuid.uuid4())
                db.execute("INSERT INTO harness_tools VALUES (?,?,?,?,?,?,?,?,0,1,?,?,NULL,NULL)",
                           (identity, *values, actor_id, timestamp))
                return identity
            existing = db.execute("SELECT revision FROM harness_tools WHERE id=?", (tool_id,)).fetchone()
            if existing is None:
                raise LookupError("Tool tidak ditemukan.")
            if body.get("revision") != existing["revision"]:
                raise HarnessConflict("Tool sudah diubah admin lain; muat ulang.")
            # Every edit disables the tool until the owner reviews and enables it again.
            db.execute("UPDATE harness_tools SET name=?,description=?,connection_id=?,method=?,path=?,parameters=?,"
                       "access=?,enabled=0,revision=revision+1,updated_by=?,updated_at=?,enabled_by=NULL,"
                       "enabled_at=NULL WHERE id=?", (*values, actor_id, timestamp, tool_id))
            return tool_id

    def _read_tool_snapshot(self, db, connection_id, connection_revision, revisions):
        connection = db.execute("SELECT revision FROM harness_connections WHERE id=?", (connection_id,)).fetchone()
        if connection is None:
            raise LookupError("Koneksi tidak ditemukan.")
        if type(connection_revision) is not int or connection["revision"] != connection_revision:
            raise HarnessConflict("Koneksi berubah; muat ulang sebelum melanjutkan.")
        rows = list(db.execute("SELECT id,name,revision FROM harness_tools WHERE connection_id=? AND access='read'",
                               (connection_id,)))
        current = {row["name"]: row["revision"] for row in rows}
        if (not isinstance(revisions, dict) or any(type(value) is not int for value in revisions.values())
                or revisions != current):
            raise HarnessConflict("Daftar tool berubah; muat ulang sebelum melanjutkan.")
        return {row["name"]: row for row in rows}

    def submit_read_tools(self, store, actor_id, connection_id, body):
        if not isinstance(body, dict) or set(body) != {"tools", "connection_revision", "revisions"}:
            raise ValueError("Format daftar tool tidak valid.")
        items = body["tools"]
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise ValueError("Daftar harus berisi 1–50 tool baca.")
        definitions = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {"name", "description", "method", "path", "parameters"}:
                raise ValueError("Setiap tool hanya boleh berisi name, description, method, path, dan parameters.")
            definitions.append(_tool_definition({**item, "access": "read"}))
        names = [item[0] for item in definitions]
        if len(set(names)) != len(names):
            raise ValueError("Nama tool dalam daftar harus unik.")
        with store.connect() as db:
            db.begin_write()
            self._family(db)
            existing = self._read_tool_snapshot(db, connection_id, body["connection_revision"], body["revisions"])
            for name in names:
                if name not in existing and db.execute("SELECT 1 FROM harness_tools WHERE name=?", (name,)).fetchone():
                    raise HarnessConflict(f"Nama tool {name} sudah dipakai tool lain.")
            timestamp = time.time()
            for name, description, method, path, parameters, access in definitions:
                values = (name, description, connection_id, method, path,
                          json.dumps(parameters, ensure_ascii=False, separators=(",", ":")), access)
                if name in existing:
                    db.execute("UPDATE harness_tools SET name=?,description=?,connection_id=?,method=?,path=?,"
                               "parameters=?,access=?,enabled=0,revision=revision+1,updated_by=?,updated_at=?,"
                               "enabled_by=NULL,enabled_at=NULL WHERE id=?",
                               (*values, actor_id, timestamp, existing[name]["id"]))
                else:
                    db.execute("INSERT INTO harness_tools VALUES (?,?,?,?,?,?,?,?,0,1,?,?,NULL,NULL)",
                               (str(uuid.uuid4()), *values, actor_id, timestamp))
        return {"saved": len(definitions)}

    def set_read_tools_enabled(self, store, actor_id, connection_id, body):
        if not isinstance(body, dict) or set(body) != {"enabled", "connection_revision", "revisions"} \
                or type(body["enabled"]) is not bool:
            raise ValueError("Format persetujuan daftar tool tidak valid.")
        with store.connect() as db:
            db.begin_write()
            settings = self._family(db)
            if actor_id != settings["owner_id"]:
                raise HarnessDenied("Hanya owner yang dapat mengaktifkan atau menonaktifkan tool AI.")
            rows = self._read_tool_snapshot(db, connection_id, body["connection_revision"], body["revisions"])
            if not rows:
                raise ValueError("Tidak ada tool baca yang dapat diatur.")
            for row in rows.values():
                db.execute("UPDATE harness_tools SET enabled=?,enabled_by=?,enabled_at=? WHERE id=?",
                           (int(body["enabled"]), actor_id if body["enabled"] else None,
                            time.time() if body["enabled"] else None, row["id"]))
        return {"updated": len(rows)}

    def delete_tool(self, store, actor_id, tool_id):
        with store.connect() as db:
            db.begin_write()
            self._family(db)
            if db.execute("DELETE FROM harness_tools WHERE id=?", (tool_id,)).rowcount != 1:
                raise LookupError("Tool tidak ditemukan.")

    def set_enabled(self, store, actor_id, tool_id, enabled, revision):
        with store.connect() as db:
            db.begin_write()
            settings = self._family(db)
            if actor_id != settings["owner_id"]:
                raise HarnessDenied("Hanya owner yang dapat mengaktifkan atau menonaktifkan tool AI.")
            row = db.execute("SELECT revision FROM harness_tools WHERE id=?", (tool_id,)).fetchone()
            if row is None:
                raise LookupError("Tool tidak ditemukan.")
            if row["revision"] != revision:
                raise HarnessConflict("Tool berubah sejak ditinjau; muat ulang sebelum mengaktifkan.")
            db.execute("UPDATE harness_tools SET enabled=?,enabled_by=?,enabled_at=? WHERE id=?",
                       (int(enabled), actor_id if enabled else None, time.time() if enabled else None, tool_id))

    # ----- execution -----
    def _plan(self, db, tool, *, family):
        connection = db.execute("SELECT * FROM harness_connections WHERE id=?", (tool["connection_id"],)).fetchone()
        if connection is None:
            raise ValueError("Koneksi tool tidak tersedia.")
        return {"connection": dict(connection), "secret": self._open_secret(family, connection),
                "tool": {key: tool[key] for key in ("id", "name", "method", "path", "access")}
                | {"parameters": json.loads(tool["parameters"])}}

    def machine_tools(self, db):
        self._family(db)
        return [{"name": row["name"], "description": row["description"], "access": row["access"],
                 "parameters": json.loads(row["parameters"]), "revision": row["revision"]}
                for row in db.execute("SELECT * FROM harness_tools WHERE enabled=1 ORDER BY name")]

    def prepare_connection_test(self, store, connection_id):
        with store.connect() as db:
            db.begin_read()
            settings = self._family(db)
            connection = db.execute("SELECT * FROM harness_connections WHERE id=?", (connection_id,)).fetchone()
            if connection is None:
                raise LookupError("Koneksi tidak ditemukan.")
            return {"connection": dict(connection), "secret": self._open_secret(settings["family"], connection),
                    "tool": {"id": "", "name": "uji_koneksi", "method": "GET", "path": "", "access": "read",
                             "parameters": {"type": "object", "properties": {}, "required": []}},
                    "arguments": {}, "context": {"X-LCID-Test": "1"}}

    def prepare_test(self, store, actor_id, tool_id, arguments):
        with store.connect() as db:
            db.begin_read()
            settings = self._family(db)
            tool = db.execute("SELECT * FROM harness_tools WHERE id=?", (tool_id,)).fetchone()
            if tool is None:
                raise LookupError("Tool tidak ditemukan.")
            if tool["access"] != "read":
                raise HarnessDenied("Uji langsung hanya untuk tool baca agar tidak mengubah data panel.")
            plan = self._plan(db, tool, family=settings["family"])
        plan["arguments"] = validate_arguments(plan["tool"]["parameters"], arguments)
        plan["context"] = {"X-LCID-Test": "1"}
        return plan

    def prepare_run(self, db, user, chat, name, arguments, consent, request_key):
        """Validate and reserve one tool run inside the caller's write transaction."""
        settings = self._family(db)
        fingerprint = hashlib.sha256(json.dumps(
            [name, chat["id"], chat["current_thread_id"], arguments, consent], sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        previous = db.execute("SELECT * FROM harness_runs WHERE agent_id=? AND request_key=?",
                              (user["id"], request_key)).fetchone()
        if previous is not None:
            if previous["fingerprint"] != fingerprint:
                raise HarnessConflict("Idempotency-Key sudah dipakai untuk permintaan tool berbeda.")
            if previous["status"] in ("pending", "uncertain"):
                return {"replay": {"status": "uncertain", "pesan": "Hasil eksekusi sebelumnya belum pasti; "
                                   "jangan mengklaim berhasil dan minta bantuan agen."}}
            return {"replay": json.loads(previous["result"])}
        tool = db.execute("SELECT * FROM harness_tools WHERE name=? AND enabled=1", (name,)).fetchone()
        if tool is None:
            raise LookupError("Tool tidak tersedia atau belum diaktifkan owner.")
        parameters = json.loads(tool["parameters"])
        arguments = validate_arguments(parameters, arguments)
        consent_event = None
        if tool["access"] == "write":
            consent_event = self._check_consent(db, user, chat, tool, consent)
        plan = self._plan(db, tool, family=settings["family"])
        run_id = str(uuid.uuid4())
        db.execute("INSERT INTO harness_runs (id,agent_id,request_key,fingerprint,tool_id,tool_name,access,chat_id,"
                   "thread_id,consent_event_id,arguments,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (run_id, user["id"], request_key, fingerprint, tool["id"], tool["name"], tool["access"],
                    chat["id"], chat["current_thread_id"], consent_event,
                    json.dumps(arguments, ensure_ascii=False, separators=(",", ":")), "pending", time.time()))
        plan.update(run_id=run_id, arguments=arguments, context={
            "X-LCID-Chat-Id": chat["id"], "X-LCID-Thread-Id": chat["current_thread_id"],
            "X-LCID-Group-Id": chat["brand"], "Idempotency-Key": request_key})
        return plan

    @staticmethod
    def _check_consent(db, user, chat, tool, consent):
        if not isinstance(consent, dict) or set(consent) - {"customer_event_id", "question_event_id"} \
                or not isinstance(consent.get("customer_event_id"), str):
            raise HarnessDenied("Tool tulis memerlukan bukti persetujuan pelanggan (customer_event_id).")
        answer = db.execute(
            "SELECT id,rowid AS sequence FROM events WHERE id=? AND thread_id=? AND private=0 "
            "AND sender_role='customer' AND kind='message'",
            (consent["customer_event_id"], chat["current_thread_id"])).fetchone()
        if answer is None:
            raise HarnessDenied("Bukti persetujuan harus pesan pelanggan pada kunjungan aktif.")
        question_id = consent.get("question_event_id")
        if question_id:
            question = db.execute(
                "SELECT e.rowid AS sequence FROM events e JOIN requests r ON r.event_id=e.id AND r.principal=? "
                "WHERE e.id=? AND e.thread_id=? AND e.private=0 AND e.kind='message' AND e.author_id=?",
                ("machine:" + user["id"], question_id, chat["current_thread_id"], user["id"])).fetchone()
            if question is None or question["sequence"] >= answer["sequence"]:
                raise HarnessDenied("Pertanyaan konfirmasi harus pesan AI sebelum jawaban pelanggan.")
        reused = db.execute(
            "SELECT 1 FROM harness_runs WHERE tool_id=? AND consent_event_id=? AND status IN ('pending','ok','uncertain')",
            (tool["id"], answer["id"])).fetchone()
        if reused:
            raise HarnessDenied("Persetujuan ini sudah dipakai untuk tindakan yang sama; minta persetujuan baru.")
        return answer["id"]

    @staticmethod
    def finish_run(db, run_id, status, http_status, result):
        db.execute("UPDATE harness_runs SET status=?,http_status=?,result=?,finished_at=? WHERE id=? AND status='pending'",
                   (status, http_status, json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                    time.time(), run_id))

    @staticmethod
    def record_test(db, actor_id, plan, status, http_status, result):
        db.execute("INSERT INTO harness_runs (id,agent_id,request_key,fingerprint,tool_id,tool_name,access,arguments,"
                   "status,http_status,result,created_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()), actor_id, str(uuid.uuid4()), "test", plan["tool"]["id"], plan["tool"]["name"],
                    plan["tool"]["access"], json.dumps(plan["arguments"], ensure_ascii=False), "test", http_status,
                    json.dumps({"status": status, **result}, ensure_ascii=False), time.time(), time.time()))


def build_request(plan):
    tool, connection, arguments = plan["tool"], plan["connection"], dict(plan["arguments"])
    path = tool["path"]
    for name in PLACEHOLDER.findall(path):
        path = path.replace("{" + name + "}", quote(str(arguments.pop(name)), safe=""))
    url = connection["base_url"] + path
    headers = {"Accept": "application/json", "User-Agent": "ChatPlatform-Harness/1", **plan.get("context", {})}
    if connection["auth_type"] == "bearer":
        headers["Authorization"] = "Bearer " + plan["secret"]
    elif connection["auth_type"] == "header":
        headers[connection["header_name"]] = plan["secret"]
    request = {"method": tool["method"], "url": url, "headers": headers}
    if tool["method"] in ("GET", "DELETE"):
        request["params"] = {key: json.dumps(value) if isinstance(value, bool) else str(value)
                             for key, value in arguments.items()}
    else:
        request["json"] = arguments
    return request


async def execute(plan, *, transport=None):
    """Call the panel; returns (run status, HTTP status, result for the model). Never raises for HTTP errors."""
    request = build_request(plan)
    secret = plan["secret"]
    try:
        if transport is None:
            await _check_target(request["url"])
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, trust_env=False, follow_redirects=False,
                                     transport=transport) as client:
            async with client.stream(**request) as response:
                body = b""
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        break
    except HarnessDenied as error:
        return "error", None, {"ok": False, "error": str(error)}
    except httpx.TimeoutException:
        return ("uncertain" if plan["tool"]["access"] == "write" else "error"), None, {
            "ok": False, "error": "Panel tidak merespons tepat waktu; hasil belum pasti."}
    except httpx.HTTPError as error:
        # The request may have reached a write endpoint before the connection failed.
        uncertain = plan["tool"]["access"] == "write" and not isinstance(error, httpx.ConnectError)
        return ("uncertain" if uncertain else "error"), None, {
            "ok": False, "error": f"Koneksi panel gagal ({type(error).__name__})."}
    text = _redact(body[:MAX_RESPONSE_BYTES].decode("utf-8", "replace"), secret)
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = text[:4000]
    if 300 <= response.status_code < 400:
        return "error", response.status_code, {"ok": False, "status": response.status_code,
                                               "error": "Panel mengalihkan permintaan; redirect tidak diikuti."}
    ok = 200 <= response.status_code < 300
    result = {"ok": ok, "status": response.status_code, "data": _truncate(data)}
    if len(body) > MAX_RESPONSE_BYTES:
        result["terpotong"] = True
    return ("ok" if ok else "error"), response.status_code, result
