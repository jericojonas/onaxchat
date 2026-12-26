"""Encrypted, family-scoped registry for reusable AI provider credentials."""

import os
import uuid
from urllib.parse import urlsplit

import knowledge_base


SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_vault (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK(kind IN ('provider','token')),
        ciphertext TEXT NOT NULL
    )
"""
BUILTINS = (
    {"id": "builtin-gemini", "name": "Gemini"},
    {"id": "builtin-openai", "name": "OpenAI"},
    {"id": "builtin-qwen", "name": "Qwen"},
)
PROTOCOLS = ("gemini", "openai", "qwen")
DEFAULT_ENDPOINTS = {"gemini": "https://generativelanguage.googleapis.com",
                     "openai": "https://api.openai.com", "qwen": ""}


def endpoint_for(protocol, endpoint, *, authorize=True):
    if protocol not in PROTOCOLS or not isinstance(endpoint, str):
        raise ValueError("Protokol atau endpoint tidak valid.")
    if endpoint == DEFAULT_ENDPOINTS[protocol] or endpoint == "":
        return ""
    try:
        parsed = urlsplit(endpoint)
        valid = (parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
                 and parsed.port is not None and 1 <= parsed.port <= 65535
                 and endpoint == f"http://127.0.0.1:{parsed.port}"
                 and not parsed.username and not parsed.password)
    except ValueError:
        valid = False
    allowed = {item.strip() for item in os.environ.get("CHAT_AI_ALLOWED_ORIGINS", "").split(",") if item.strip()}
    if not valid or (authorize and endpoint not in allowed):
        raise ValueError("Endpoint tambahan harus berupa proxy loopback yang diizinkan operator.")
    return endpoint


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 80 or value != value.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Nama harus berisi 1–80 karakter tanpa karakter kontrol.")
    return value


def _key(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 1024 or value != value.strip()
            or any(ord(char) < 33 or ord(char) > 126 for char in value)):
        raise ValueError("Token tidak valid.")
    return value


class Vault:
    def __init__(self, cipher):
        self.cipher = cipher

    def _entries(self, db, family):
        entries = []
        for row in db.execute("SELECT id,kind,ciphertext FROM employee_ai_vault ORDER BY id"):
            identity, kind = row["id"], row["kind"]
            value = self.cipher._decrypt(family, f"vault:{identity}:{kind}", row["ciphertext"])
            if not isinstance(value, dict):
                raise ValueError("Data vault AI tidak valid.")
            if kind == "provider":
                if set(value) != {"name"}:
                    raise ValueError("Data provider AI tidak valid.")
                _name(value["name"])
            elif kind == "token":
                if set(value) != {"name", "provider_id", "protocol", "endpoint", "key"}:
                    raise ValueError("Data token AI tidak valid.")
                _name(value["name"])
                _key(value["key"])
                if (not isinstance(value["provider_id"], str) or value["protocol"] not in PROTOCOLS
                        or not isinstance(value["endpoint"], str)):
                    raise ValueError("Data token AI tidak valid.")
            else:
                raise ValueError("Jenis data vault AI tidak valid.")
            entries.append({"id": identity, "kind": kind, **value})
        return entries

    def _context(self, db, session):
        knowledge_base._admin(db, session)
        return knowledge_base._settings(db)["family"]

    def list_admin(self, store, session):
        with store.connect() as db:
            db.begin_read()
            family = self._context(db, session)
            entries = self._entries(db, family)
            providers = list(BUILTINS) + [
                {"id": item["id"], "name": item["name"]} for item in entries if item["kind"] == "provider"]
            tokens = [{"id": item["id"], "name": item["name"], "provider_id": item["provider_id"],
                       "protocol": item["protocol"], "endpoint": item["endpoint"],
                       "suffix": item["key"][-4:] if len(item["key"]) > 4 else None}
                      for item in entries if item["kind"] == "token"]
            return {"family": family, "providers": providers, "tokens": tokens}

    def add_provider(self, store, session, name):
        name = _name(name)
        with store.connect() as db:
            db.begin_write()
            family = self._context(db, session)
            entries = self._entries(db, family)
            if any(item["name"].casefold() == name.casefold() for item in BUILTINS) or any(
                    item["kind"] == "provider" and item["name"].casefold() == name.casefold() for item in entries):
                raise ValueError("Nama provider sudah ada.")
            return self._insert(db, family, "provider", {"name": name})

    def add_token(self, store, session, *, name, provider_id, protocol, endpoint, key):
        name, key = _name(name), _key(key)
        if protocol not in PROTOCOLS or not isinstance(endpoint, str) or not isinstance(provider_id, str):
            raise ValueError("Provider, protokol, atau endpoint tidak valid.")
        endpoint = endpoint_for(protocol, endpoint)
        if provider_id.startswith("builtin-") and provider_id != f"builtin-{protocol}":
            raise ValueError("Protokol tidak sesuai provider bawaan.")
        with store.connect() as db:
            db.begin_write()
            family = self._context(db, session)
            entries = self._entries(db, family)
            ids = {item["id"] for item in BUILTINS}
            ids.update(item["id"] for item in entries if item["kind"] == "provider")
            if provider_id not in ids:
                raise ValueError("Provider tidak ditemukan.")
            tokens = [item for item in entries if item["kind"] == "token"]
            if any(item["name"].casefold() == name.casefold() for item in tokens):
                raise ValueError("Nama token sudah ada.")
            if any(item["key"] == key and item["protocol"] == protocol and item["endpoint"] == endpoint
                   for item in tokens):
                raise ValueError("Token untuk protokol dan endpoint ini sudah disimpan.")
            return self._insert(db, family, "token", {
                "name": name, "provider_id": provider_id, "protocol": protocol, "endpoint": endpoint, "key": key})

    def _insert(self, db, family, kind, value):
        identity = str(uuid.uuid4())
        encrypted = self.cipher._seal(family, f"vault:{identity}:{kind}", value)
        db.execute("INSERT INTO employee_ai_vault(id,kind,ciphertext) VALUES (?,?,?)",
                   (identity, kind, encrypted))
        return identity

    def resolve(self, store, session, token_id):
        with store.connect() as db:
            db.begin_read()
            family = self._context(db, session)
            matches = [item for item in self._entries(db, family)
                       if item["kind"] == "token" and item["id"] == token_id]
            if len(matches) != 1:
                raise ValueError("Token tersimpan tidak ditemukan.")
            endpoint_for(matches[0]["protocol"], matches[0]["endpoint"])
            return matches[0]

    def annotate(self, db, family, slots, summaries):
        entries = self._entries(db, family)
        tokens = [item for item in entries if item["kind"] == "token"]
        providers = {item["id"]: item["name"] for item in BUILTINS}
        providers.update({item["id"]: item["name"] for item in entries if item["kind"] == "provider"})
        for slot, summary in zip(slots or [], summaries):
            matches = [item for item in tokens if item["protocol"] == slot["provider"]
                       and item["endpoint"] == slot.get("endpoint", "") and item["key"] == slot["key"]]
            if len(matches) > 1:
                raise ValueError("Token vault AI tidak unik.")
            if matches:
                token = matches[0]
                provider_name = providers.get(token["provider_id"])
                if provider_name is None:
                    raise ValueError("Provider token AI tidak ditemukan.")
                summary.update({"token_id": token["id"], "token_name": token["name"],
                                "provider_id": token["provider_id"], "provider_name": provider_name,
                                "token_suffix": token["key"][-4:] if len(token["key"]) > 4 else None})
