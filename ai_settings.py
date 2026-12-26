"""Approval-gated, encrypted native AI provider configuration."""

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import stat
import time
import uuid
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import knowledge_base
import ai_vault


SETTINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_settings (
        id INTEGER PRIMARY KEY CHECK(id=1),
        revision INTEGER NOT NULL,
        ciphertext TEXT NOT NULL
    )
"""
PROPOSALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_proposals (
        id TEXT PRIMARY KEY,
        base_revision INTEGER NOT NULL,
        ciphertext TEXT NOT NULL,
        changes TEXT NOT NULL,
        author_id TEXT NOT NULL REFERENCES agents(id),
        created_at REAL NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        reviewer_id TEXT REFERENCES agents(id),
        reviewed_at REAL,
        published_revision INTEGER
    )
"""
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z")


def _proposal_identity(identity, changes):
    return f"proposal:{identity}:{hashlib.sha256(changes.encode('utf-8')).hexdigest()}"


class AISettingsConflict(ValueError):
    pass


def _read_private(path: Path, limit: int) -> bytes:
    if not path.is_absolute():
        raise ValueError("Path kunci Setup AI harus absolut.")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        private_systemd_credential = False
        if (info.st_uid == 0 and info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o440
                and path.parent.parent == Path("/run/credentials")
                and os.environ.get("CREDENTIALS_DIRECTORY") == str(path.parent)):
            directory = path.parent.lstat()
            private_systemd_credential = (
                stat.S_ISDIR(directory.st_mode) and directory.st_uid == 0 and directory.st_gid == 0
                and stat.S_IMODE(directory.st_mode) == 0o550
            )
        if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o077 and not private_systemd_credential):
            raise ValueError("Kunci Setup AI harus berupa file privat.")
        key = stream.read(limit + 1)
    if len(key) > limit:
        raise ValueError("File kunci terlalu besar.")
    return key


def load_key(path: Path) -> bytes:
    key = _read_private(path, 32)
    if len(key) != 32:
        raise ValueError("Kunci enkripsi Setup AI harus 32 byte.")
    return key


def load_provider_key(path: Path) -> str:
    try:
        key = _read_private(path, 1024).decode("ascii").strip()
    except UnicodeDecodeError:
        raise ValueError("Token provider tidak valid.") from None
    if not key or any(ord(char) < 33 or ord(char) > 126 for char in key):
        raise ValueError("Token provider tidak valid.")
    return key


class AISettings:
    def __init__(self, key: bytes):
        if len(key) != 32:
            raise ValueError("Kunci enkripsi Setup AI harus 32 byte.")
        self._cipher = AESGCM(key)

    def _seal(self, family, identity, value):
        nonce = secrets.token_bytes(12)
        plaintext = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        aad = f"employee-ai-v1:{family}:{identity}".encode("ascii")
        return base64.b64encode(nonce + self._cipher.encrypt(nonce, plaintext, aad)).decode("ascii")

    def _decrypt(self, family, identity, ciphertext):
        try:
            data = base64.b64decode(ciphertext, validate=True)
            plaintext = self._cipher.decrypt(data[:12], data[12:],
                f"employee-ai-v1:{family}:{identity}".encode("ascii"))
            return json.loads(plaintext)
        except (ValueError, TypeError, UnicodeDecodeError, InvalidTag, binascii.Error):
            raise ValueError("Konfigurasi AI terenkripsi tidak dapat dibaca.") from None

    def _open(self, family, identity, ciphertext):
        return self._validate(self._decrypt(family, identity, ciphertext), existing=None, authorize_endpoint=False)

    @staticmethod
    def _validate(slots, existing, *, authorize_endpoint=True):
        if not isinstance(slots, list) or not 1 <= len(slots) <= 3:
            raise ValueError("Isi satu hingga tiga slot AI berurutan.")
        result = []
        for index, item in enumerate(slots):
            if not isinstance(item, dict) or set(item) not in (
                    {"provider", "model", "key"}, {"provider", "model", "key", "endpoint"}):
                raise ValueError("Format slot AI tidak valid.")
            provider, model, key = item["provider"], item["model"], item["key"]
            if provider not in ("gemini", "openai", "qwen") or not isinstance(model, str) or not MODEL_NAME.fullmatch(model):
                raise ValueError(f"Provider atau model pada slot {index + 1} tidak valid.")
            endpoint = ai_vault.endpoint_for(provider, item.get("endpoint", ""), authorize=authorize_endpoint)
            if (key == "" and existing is not None and index < len(existing)
                    and existing[index]["provider"] == provider
                    and existing[index].get("endpoint", "") == endpoint):
                key = existing[index]["key"]
            if (not isinstance(key, str) or not 1 <= len(key) <= 1024
                    or key != key.strip() or any(ord(char) < 33 or ord(char) > 126 for char in key)):
                raise ValueError(f"Token pada slot {index + 1} tidak valid atau belum diisi.")
            validated = {"provider": provider, "model": model, "key": key}
            if endpoint:
                validated["endpoint"] = endpoint
            result.append(validated)
        return result

    @staticmethod
    def _summary(slots, existing=None):
        return [{"provider": item["provider"], "model": item["model"], "token_configured": True,
                 **({"endpoint": item["endpoint"]} if item.get("endpoint") else {}),
                 "token_changed": (existing is None or index >= len(existing)
                                   or item["key"] != existing[index]["key"]
                                   or item.get("endpoint", "") != existing[index].get("endpoint", ""))}
                for index, item in enumerate(slots)]

    def _active(self, db, family):
        row = db.execute("SELECT revision,ciphertext FROM employee_ai_settings WHERE id=1").fetchone()
        if row is None:
            return 0, None
        revision = row["revision"]
        return revision, self._open(family, f"active:{revision}", row["ciphertext"])

    def read_admin(self, store, token):
        with store.connect() as db:
            db.begin_read()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            revision, active = self._active(db, settings["family"])
            proposals = [dict(row) for row in db.execute(
                "SELECT p.id,p.base_revision,p.ciphertext,p.changes,p.created_at,p.status,p.published_revision,"
                "a.name AS author_name,r.name AS reviewer_name,p.reviewed_at "
                "FROM employee_ai_proposals p JOIN agents a ON a.id=p.author_id "
                "LEFT JOIN agents r ON r.id=p.reviewer_id ORDER BY p.created_at DESC,p.id DESC LIMIT 100")]
            for proposal in proposals:
                changes = proposal.pop("changes")
                encrypted = proposal.pop("ciphertext")
                identity = _proposal_identity(proposal["id"], changes)
                summary = json.loads(changes)
                if proposal["status"] == "pending":
                    self._open(settings["family"], identity, encrypted)
                elif self._decrypt(settings["family"], identity, encrypted) != {"summary": summary}:
                    raise ValueError("Riwayat Setup AI tidak valid.")
                proposal["slots"] = summary
            return {"family": settings["family"], "revision": revision,
                    "slots": self._summary(active, active) if active else [],
                    "is_owner": actor == settings["owner_id"], "proposals": proposals}

    @staticmethod
    def with_worker_keys(slots, active, legacy_keys):
        """Before any approval, an empty token reuses the key the running worker already uses for that provider."""
        if active is not None or not legacy_keys or not isinstance(slots, list):
            return slots
        return [dict(item, key=legacy_keys[item["provider"]])
                if (isinstance(item, dict) and item.get("key") == "" and not item.get("endpoint")
                    and legacy_keys.get(item.get("provider")))
                else item for item in slots]

    def prepare_proposal(self, store, token, slots, base_revision, legacy_keys=None):
        with store.connect() as db:
            db.begin_read()
            knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            revision, active = self._active(db, settings["family"])
            if revision != base_revision:
                raise AISettingsConflict("Konfigurasi aktif berubah; muat ulang sebelum mengajukan.")
            result = self._validate(self.with_worker_keys(slots, active, legacy_keys), active)
            if result == active:
                raise ValueError("Tidak ada perubahan konfigurasi AI.")
            return settings["family"], result, self._summary(result, active)

    def model_catalog_key(self, store, token, slot, provider, legacy_keys=None):
        with store.connect() as db:
            db.begin_read()
            knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            _, active = self._active(db, settings["family"])
            if active and 1 <= slot <= len(active) and active[slot - 1]["provider"] == provider:
                if active[slot - 1].get("endpoint"):
                    raise ValueError("Pilih token tersimpan untuk memuat model dari endpoint tambahan.")
                return active[slot - 1]["key"]
            # The worker's existing provider key only lists models; it is never stored or returned.
            if legacy_keys and legacy_keys.get(provider):
                return legacy_keys[provider]
            raise ValueError("Tidak ada token aktif untuk provider dan slot ini; isi token pada slot.")

    def propose(self, store, token, family, slots, summary, base_revision):
        with store.connect() as db:
            db.begin_write()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            revision, active = self._active(db, settings["family"])
            if settings["family"] != family or revision != base_revision:
                raise AISettingsConflict("Konfigurasi aktif berubah; muat ulang sebelum mengajukan.")
            slots = self._validate(slots, active)
            if slots == active or summary != self._summary(slots, active):
                raise AISettingsConflict("Konfigurasi usulan berubah; ajukan ulang.")
            identity = str(uuid.uuid4())
            changes = json.dumps(summary, separators=(",", ":"))
            db.execute(
                "INSERT INTO employee_ai_proposals "
                "(id,base_revision,ciphertext,changes,author_id,created_at,status) VALUES (?,?,?,?,?,?,'pending')",
                (identity, base_revision, self._seal(family, _proposal_identity(identity, changes), slots),
                 changes, actor, time.time()))
            return identity

    def prepare_review(self, store, token, proposal_id):
        with store.connect() as db:
            db.begin_read()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            if actor != settings["owner_id"]:
                raise PermissionError("Hanya owner yang dapat menyetujui atau menolak usulan.")
            row = db.execute(
                "SELECT base_revision,ciphertext,changes,status FROM employee_ai_proposals WHERE id=?",
                (proposal_id,)).fetchone()
            if row is None:
                raise LookupError("Usulan tidak ditemukan.")
            if row["status"] != "pending":
                raise AISettingsConflict("Usulan sudah diproses.")
            revision, _ = self._active(db, settings["family"])
            if revision != row["base_revision"]:
                raise AISettingsConflict("Konfigurasi aktif berubah; ajukan ulang.")
            return settings["family"], self._open(
                settings["family"], _proposal_identity(proposal_id, row["changes"]), row["ciphertext"])

    def review(self, store, token, proposal_id, approve):
        with store.connect() as db:
            db.begin_write()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            if actor != settings["owner_id"]:
                raise PermissionError("Hanya owner yang dapat menyetujui atau menolak usulan.")
            row = db.execute(
                "SELECT base_revision,ciphertext,changes,status FROM employee_ai_proposals WHERE id=?",
                (proposal_id,)).fetchone()
            if row is None:
                raise LookupError("Usulan tidak ditemukan.")
            if row["status"] != "pending":
                raise AISettingsConflict("Usulan sudah diproses.")
            revision, _ = self._active(db, settings["family"])
            if approve and revision != row["base_revision"]:
                raise AISettingsConflict("Konfigurasi aktif berubah; ajukan ulang.")
            published = revision + 1 if approve else None
            identity = _proposal_identity(proposal_id, row["changes"])
            slots = self._open(settings["family"], identity, row["ciphertext"])
            if approve:
                sealed = self._seal(settings["family"], f"active:{published}", slots)
                db.execute("INSERT INTO employee_ai_settings(id,revision,ciphertext) VALUES (1,?,?) "
                           "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,ciphertext=excluded.ciphertext",
                           (published, sealed))
            redacted = self._seal(settings["family"], identity, {"summary": json.loads(row["changes"])})
            db.execute("UPDATE employee_ai_proposals SET ciphertext=?,status=?,reviewer_id=?,reviewed_at=?,"
                       "published_revision=? WHERE id=? AND status='pending'",
                       (redacted, "approved" if approve else "rejected", actor, time.time(), published, proposal_id))
            return published

    def read_machine(self, db, user):
        settings = knowledge_base._settings(db)
        if user["id"] != settings["owner_id"] or "employee:run" not in user["scopes"]:
            raise PermissionError("Token mesin bukan milik owner AI Karyawan.")
        revision, slots = self._active(db, settings["family"])
        return {"family": settings["family"], "revision": revision, "slots": slots}
