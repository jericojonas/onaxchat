"""Approval-gated encrypted model settings for individual native AI agents."""

import hashlib
import json
import time
import uuid

import ai_roster
import ai_settings
import knowledge_base


SETTINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_agent_settings (
        agent_id TEXT PRIMARY KEY REFERENCES agents(id),
        revision INTEGER NOT NULL,
        ciphertext TEXT NOT NULL
    )
"""
PROPOSALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_agent_proposals (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL REFERENCES agents(id),
        base_revision INTEGER NOT NULL,
        ciphertext TEXT NOT NULL,
        changes TEXT NOT NULL,
        account_json TEXT NOT NULL,
        author_id TEXT NOT NULL REFERENCES agents(id),
        created_at REAL NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        reviewer_id TEXT REFERENCES agents(id),
        reviewed_at REAL,
        published_revision INTEGER
    )
"""


def _proposal_identity(agent_id, proposal_id, changes, account, base_revision, author_id):
    metadata = json.dumps([changes, account, base_revision, author_id], ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(metadata.encode("utf-8")).hexdigest()
    return f"agent:{agent_id}:proposal:{proposal_id}:{digest}"


def _active_identity(agent_id, revision):
    return f"agent:{agent_id}:active:{revision}"


class AgentAISettings:
    def __init__(self, cipher: ai_settings.AISettings):
        self.cipher = cipher

    @staticmethod
    def _account(db, settings, agent_id):
        if agent_id == settings["owner_id"]:
            raise ValueError("Konfigurasi owner menggunakan Setup AI utama.")
        return ai_roster._accounts(db, [agent_id])[0]

    def _active(self, db, family, agent_id):
        row = db.execute("SELECT revision,ciphertext FROM employee_ai_agent_settings WHERE agent_id=?",
                         (agent_id,)).fetchone()
        if row is None:
            return 0, None
        if type(row["revision"]) is not int or row["revision"] < 1:
            raise ValueError("Revisi konfigurasi agen AI tidak valid.")
        return row["revision"], self.cipher._open(
            family, _active_identity(agent_id, row["revision"]), row["ciphertext"])

    def read_admin(self, store, token, agent_id):
        with store.connect() as db:
            db.begin_read()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            account = self._account(db, settings, agent_id)
            revision, active = self._active(db, settings["family"], agent_id)
            proposals = []
            for row in db.execute(
                    "SELECT p.id,p.base_revision,p.ciphertext,p.changes,p.account_json,p.author_id,p.created_at,p.status,"
                    "p.published_revision,p.reviewed_at,a.name AS author_name,r.name AS reviewer_name "
                    "FROM employee_ai_agent_proposals p JOIN agents a ON a.id=p.author_id "
                    "LEFT JOIN agents r ON r.id=p.reviewer_id WHERE p.agent_id=? "
                    "ORDER BY p.created_at DESC,p.id DESC LIMIT 100", (agent_id,)):
                proposal = dict(row)
                changes = proposal.pop("changes")
                account_json = proposal.pop("account_json")
                author_id = proposal.pop("author_id")
                ciphertext = proposal.pop("ciphertext")
                summary = json.loads(changes)
                identity = _proposal_identity(agent_id, proposal["id"], changes, account_json,
                                              proposal["base_revision"], author_id)
                if proposal["status"] == "pending":
                    self.cipher._open(settings["family"], identity, ciphertext)
                elif self.cipher._decrypt(settings["family"], identity, ciphertext) != {"summary": summary}:
                    raise ValueError("Riwayat Setup AI agen tidak valid.")
                proposal["slots"] = summary
                proposals.append(proposal)
            return {"family": settings["family"], "agent": account, "revision": revision,
                    "slots": self.cipher._summary(active, active) if active else [],
                    "is_owner": actor == settings["owner_id"], "proposals": proposals}

    def prepare_proposal(self, store, token, agent_id, slots, base_revision, legacy_keys=None):
        if type(base_revision) is not int or base_revision < 0:
            raise ValueError("Revisi konfigurasi agen AI tidak valid.")
        with store.connect() as db:
            db.begin_read()
            knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            account = self._account(db, settings, agent_id)
            revision, active = self._active(db, settings["family"], agent_id)
            if revision != base_revision:
                raise ai_settings.AISettingsConflict("Konfigurasi agen berubah; muat ulang sebelum mengajukan.")
            result = self.cipher._validate(self.cipher.with_worker_keys(slots, active, legacy_keys), active)
            if result == active:
                raise ValueError("Tidak ada perubahan konfigurasi agen AI.")
            return settings["family"], account, result, self.cipher._summary(result, active)

    def model_catalog_key(self, store, token, agent_id, slot, provider, legacy_keys=None):
        with store.connect() as db:
            db.begin_read()
            knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            self._account(db, settings, agent_id)
            _, active = self._active(db, settings["family"], agent_id)
            if active and 1 <= slot <= len(active) and active[slot - 1]["provider"] == provider:
                if active[slot - 1].get("endpoint"):
                    raise ValueError("Pilih token tersimpan untuk memuat model dari endpoint tambahan.")
                return active[slot - 1]["key"]
            # Listing-only fallback after the account is validated; the worker key is never returned.
            if legacy_keys and legacy_keys.get(provider):
                return legacy_keys[provider]
            raise ValueError("Tidak ada token aktif untuk provider dan slot agen ini; isi token pada slot.")

    def propose(self, store, token, family, account, slots, summary, base_revision):
        with store.connect() as db:
            db.begin_write()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            agent_id = account["id"]
            if settings["family"] != family or self._account(db, settings, agent_id) != account:
                raise ai_settings.AISettingsConflict("Akun atau grup agen berubah; ajukan ulang.")
            revision, active = self._active(db, family, agent_id)
            if revision != base_revision:
                raise ai_settings.AISettingsConflict("Konfigurasi agen berubah; muat ulang sebelum mengajukan.")
            slots = self.cipher._validate(slots, active)
            if slots == active or summary != self.cipher._summary(slots, active):
                raise ai_settings.AISettingsConflict("Konfigurasi usulan berubah; ajukan ulang.")
            identity = str(uuid.uuid4())
            changes = json.dumps(summary, separators=(",", ":"))
            account_json = json.dumps(account, ensure_ascii=False, separators=(",", ":"))
            encrypted = self.cipher._seal(
                family, _proposal_identity(agent_id, identity, changes, account_json, revision, actor), slots)
            db.execute("INSERT INTO employee_ai_agent_proposals "
                       "(id,agent_id,base_revision,ciphertext,changes,account_json,author_id,created_at,status) "
                       "VALUES (?,?,?,?,?,?,?,?,'pending')",
                       (identity, agent_id, revision, encrypted, changes, account_json, actor, time.time()))
            return identity

    def prepare_review(self, store, token, proposal_id):
        with store.connect() as db:
            db.begin_read()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            if actor != settings["owner_id"]:
                raise PermissionError("Hanya owner yang dapat menyetujui atau menolak usulan.")
            row = self._pending(db, proposal_id)
            self._validate_account(db, row)
            revision, _ = self._active(db, settings["family"], row["agent_id"])
            if revision != row["base_revision"]:
                raise ai_settings.AISettingsConflict("Konfigurasi agen berubah; ajukan ulang.")
            identity = _proposal_identity(row["agent_id"], proposal_id, row["changes"], row["account_json"],
                                          row["base_revision"], row["author_id"])
            return settings["family"], self.cipher._open(settings["family"], identity, row["ciphertext"])

    @staticmethod
    def _pending(db, proposal_id):
        row = db.execute(
            "SELECT agent_id,base_revision,ciphertext,changes,account_json,author_id,status "
            "FROM employee_ai_agent_proposals WHERE id=?",
            (proposal_id,)).fetchone()
        if row is None:
            raise LookupError("Usulan tidak ditemukan.")
        if row["status"] != "pending":
            raise ai_settings.AISettingsConflict("Usulan sudah diproses.")
        return row

    @staticmethod
    def _validate_account(db, row):
        if ai_roster._accounts(db, [row["agent_id"]])[0] != json.loads(row["account_json"]):
            raise ai_settings.AISettingsConflict("Akun atau grup agen berubah; ajukan ulang.")

    def review(self, store, token, proposal_id, approve):
        if type(approve) is not bool:
            raise ValueError("Keputusan tidak valid.")
        with store.connect() as db:
            db.begin_write()
            actor = knowledge_base._admin(db, token)
            settings = knowledge_base._settings(db)
            if actor != settings["owner_id"]:
                raise PermissionError("Hanya owner yang dapat menyetujui atau menolak usulan.")
            row = self._pending(db, proposal_id)
            agent_id = row["agent_id"]
            identity = _proposal_identity(agent_id, proposal_id, row["changes"], row["account_json"],
                                          row["base_revision"], row["author_id"])
            slots = self.cipher._open(settings["family"], identity, row["ciphertext"])
            published = None
            if approve:
                self._validate_account(db, row)
                revision, _ = self._active(db, settings["family"], agent_id)
                if revision != row["base_revision"]:
                    raise ai_settings.AISettingsConflict("Konfigurasi agen berubah; ajukan ulang.")
                published = revision + 1
                encrypted = self.cipher._seal(settings["family"], _active_identity(agent_id, published), slots)
                db.execute("INSERT INTO employee_ai_agent_settings(agent_id,revision,ciphertext) VALUES (?,?,?) "
                           "ON CONFLICT(agent_id) DO UPDATE SET revision=excluded.revision,"
                           "ciphertext=excluded.ciphertext", (agent_id, published, encrypted))
            redacted = self.cipher._seal(settings["family"], identity, {"summary": json.loads(row["changes"])})
            result = db.execute(
                "UPDATE employee_ai_agent_proposals SET ciphertext=?,status=?,reviewer_id=?,reviewed_at=?,"
                "published_revision=? WHERE id=? AND status='pending'",
                (redacted, "approved" if approve else "rejected", actor, time.time(), published, proposal_id))
            if result.rowcount != 1:
                raise ai_settings.AISettingsConflict("Usulan sudah diproses.")
            return published

    def read_machine(self, db, user):
        settings = knowledge_base._settings(db)
        if "employee:run" not in user["scopes"]:
            raise PermissionError("Token mesin tidak memiliki izin AI Karyawan.")
        _, roster = ai_roster._active(db, settings["owner_id"])
        if user["id"] not in roster:
            raise PermissionError("Akun mesin bukan agen AI yang disetujui.")
        self._account(db, settings, user["id"])
        revision, slots = self._active(db, settings["family"], user["id"])
        if slots is None:
            raise ValueError("Konfigurasi agen AI belum disetujui.")
        return {"family": settings["family"], "revision": revision, "slots": slots}
