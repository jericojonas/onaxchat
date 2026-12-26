"""Approval-gated supplementary knowledge for one native AI instance."""

import hashlib
import json
import logging
import time
import uuid
from pathlib import Path

from storage import digest


KNOWLEDGE_SETTINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_knowledge_settings (
        id INTEGER PRIMARY KEY CHECK(id=1),
        family TEXT NOT NULL CHECK(family IN ('workspace_b','workspace_a')),
        owner_id TEXT NOT NULL REFERENCES agents(id),
        revision INTEGER NOT NULL DEFAULT 0,
        content TEXT NOT NULL DEFAULT ''
    )
"""

KNOWLEDGE_PROPOSALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_knowledge_proposals (
        id TEXT PRIMARY KEY,
        base_revision INTEGER NOT NULL,
        content TEXT NOT NULL,
        author_id TEXT NOT NULL REFERENCES agents(id),
        created_at REAL NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        reviewer_id TEXT REFERENCES agents(id),
        reviewed_at REAL,
        published_revision INTEGER
    )
"""

DOCUMENT_SETTINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_knowledge_document (
        id INTEGER PRIMARY KEY CHECK(id=1),
        revision INTEGER NOT NULL,
        content TEXT NOT NULL
    )
"""

DOCUMENT_PROPOSALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_knowledge_document_proposals (
        id TEXT PRIMARY KEY,
        base_revision INTEGER NOT NULL,
        content TEXT NOT NULL,
        author_id TEXT NOT NULL REFERENCES agents(id),
        created_at REAL NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        reviewer_id TEXT REFERENCES agents(id),
        reviewed_at REAL,
        published_revision INTEGER
    )
"""

DOCUMENT_BASES_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_knowledge_document_bases (
        proposal_id TEXT PRIMARY KEY REFERENCES employee_knowledge_document_proposals(id),
        content TEXT NOT NULL
    )
"""

MAX_CONTENT = 20000
MAX_SOURCE_BYTES = 1024 * 1024
_LOG = logging.getLogger(__name__)


class KnowledgeConflict(ValueError):
    pass


def _settings(db):
    row = db.execute(
        "SELECT family,owner_id,revision,content FROM employee_knowledge_settings WHERE id=1"
    ).fetchone()
    if row is None:
        raise ValueError("Knowledge Base belum dikonfigurasi oleh operator.")
    owner = db.execute(
        "SELECT name,role,suspended FROM agents WHERE id=?", (row["owner_id"],)
    ).fetchone()
    expected_name = {"workspace_b": "ai owner b", "workspace_a": "ai owner a"}.get(row["family"])
    if (not owner or expected_name is None or owner["name"].casefold() != expected_name
            or owner["role"] != "admin" or owner["suspended"]):
        raise ValueError("Akun owner Knowledge Base tidak tersedia atau tidak valid.")
    return row


def _admin(db, token):
    actor = db.execute(
        "SELECT a.id FROM sessions s JOIN agents a ON a.id=s.agent_id "
        "WHERE s.token_hash=? AND s.expires>? AND a.role='admin' AND a.suspended=0",
        (digest(token), time.time()),
    ).fetchone()
    if actor is None:
        raise PermissionError("Hanya admin aktif yang dapat mengelola Knowledge Base.")
    return actor["id"]


def read_admin(store, token):
    with store.connect() as db:
        db.begin_read()
        actor_id = _admin(db, token)
        settings = _settings(db)
        proposals = [dict(row) for row in db.execute(
            "SELECT p.id,p.base_revision,p.content,p.author_id,a.name AS author_name,"
            "p.created_at,p.status,p.reviewer_id,r.name AS reviewer_name,"
            "p.reviewed_at,p.published_revision "
            "FROM employee_knowledge_proposals p JOIN agents a ON a.id=p.author_id "
            "LEFT JOIN agents r ON r.id=p.reviewer_id ORDER BY p.created_at DESC,p.id DESC LIMIT 100"
        )]
        return {"family": settings["family"], "revision": settings["revision"], "content": settings["content"],
                "is_owner": actor_id == settings["owner_id"], "proposals": proposals}


def read_source(store, token, source: Path | None, source_family: str | None):
    with store.connect() as db:
        db.begin_read()
        _admin(db, token)
        settings = _settings(db)
        family = settings["family"]
    return load_source(source, source_family, family)


def load_source(source: Path | None, source_family: str | None, family: str):
    if source is None or source_family != family:
        raise ValueError("Sumber KB utama untuk keluarga ini belum dikonfigurasi.")
    try:
        resolved = source.resolve(strict=True)
        if resolved.name != "knowledge.md" or resolved.parent.name != family:
            raise ValueError("Sumber KB utama tidak cocok dengan keluarga.")
        with resolved.open("rb") as stream:
            raw = stream.read(MAX_SOURCE_BYTES + 1)
        if not raw or len(raw) > MAX_SOURCE_BYTES:
            raise ValueError("Sumber KB utama kosong atau terlalu besar.")
        content = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        _LOG.error("Sumber KB utama %s tidak dapat dibaca: %s", family, type(error).__name__)
        raise ValueError("Sumber KB utama tidak dapat dibaca.") from error
    return {"family": family, "sha256": hashlib.sha256(raw).hexdigest(),
            "content": content}


def propose(store, token, content, base_revision):
    if not isinstance(content, str) or len(content) > MAX_CONTENT:
        raise ValueError("Panduan maksimal 20.000 karakter.")
    return _propose(store, token, content, base_revision, document=False)


def _propose(store, token, content, base_revision, *, document):
    with store.connect() as db:
        db.begin_write()
        actor_id = _admin(db, token)
        settings = _settings(db)
        active = _document(db) if document else settings
        label = "Dokumen" if document else "Panduan"
        if active["revision"] != base_revision:
            raise KnowledgeConflict(f"{label} aktif berubah; muat ulang sebelum mengajukan.")
        if content == active["content"]:
            raise ValueError(f"Tidak ada perubahan dari {label.lower()} aktif.")
        proposal_id = str(uuid.uuid4())
        proposals = "employee_knowledge_document_proposals" if document else "employee_knowledge_proposals"
        db.execute(
            f"INSERT INTO {proposals} "
            "(id,base_revision,content,author_id,created_at,status) VALUES (?,?,?,?,?,'pending')",
            (proposal_id, base_revision, content, actor_id, time.time()),
        )
        if document:
            db.execute("INSERT INTO employee_knowledge_document_bases(proposal_id,content) VALUES (?,?)",
                       (proposal_id, active["content"]))
        return proposal_id


def review(store, token, proposal_id, approve):
    return _review(store, token, proposal_id, approve, document=False)


def _review(store, token, proposal_id, approve, *, document):
    with store.connect() as db:
        db.begin_write()
        actor_id = _admin(db, token)
        settings = _settings(db)
        if actor_id != settings["owner_id"]:
            raise PermissionError("Hanya owner yang dapat menyetujui atau menolak usulan.")
        active = _document(db) if document else settings
        proposals = "employee_knowledge_document_proposals" if document else "employee_knowledge_proposals"
        proposal = db.execute(
            f"SELECT base_revision,content,status FROM {proposals} WHERE id=?",
            (proposal_id,),
        ).fetchone()
        if proposal is None:
            raise LookupError("Usulan tidak ditemukan.")
        if proposal["status"] != "pending":
            raise KnowledgeConflict("Usulan sudah diproses.")
        if approve and proposal["base_revision"] != active["revision"]:
            label = "Dokumen" if document else "Panduan"
            raise KnowledgeConflict(f"{label} aktif berubah; ajukan ulang berdasarkan versi terbaru.")
        if document and proposal["base_revision"] == active["revision"]:
            saved_base = db.execute(
                "SELECT content FROM employee_knowledge_document_bases WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
            if saved_base is not None and saved_base["content"] != active["content"]:
                raise ValueError("Snapshot versi asal KB tidak cocok dengan dokumen aktif.")
            db.execute("INSERT INTO employee_knowledge_document_bases(proposal_id,content) VALUES (?,?) "
                       "ON CONFLICT(proposal_id) DO NOTHING", (proposal_id, active["content"]))
        published = active["revision"] + 1 if approve else None
        if approve:
            active_table = "employee_knowledge_document" if document else "employee_knowledge_settings"
            db.execute(f"UPDATE {active_table} SET content=?,revision=? WHERE id=1",
                       (proposal["content"], published))
        db.execute(
            f"UPDATE {proposals} SET status=?,reviewer_id=?,reviewed_at=?,"
            "published_revision=? WHERE id=? AND status='pending'",
            ("approved" if approve else "rejected", actor_id, time.time(), published, proposal_id),
        )
        return published


def _machine_settings(db, user, *, allow_roster):
    settings = _settings(db)
    if "employee:run" not in user["scopes"]:
        raise PermissionError("Token mesin tidak memiliki izin AI Karyawan.")
    if user["id"] != settings["owner_id"]:
        if not allow_roster:
            raise PermissionError("Token mesin bukan milik owner AI Karyawan.")
        import ai_roster
        _, roster = ai_roster._active(db, settings["owner_id"])
        if user["id"] not in roster:
            raise PermissionError("Akun mesin bukan agen AI yang disetujui.")
        ai_roster._accounts(db, [user["id"]])
    return settings


def read_machine(db, user, *, allow_roster=False):
    settings = _machine_settings(db, user, allow_roster=allow_roster)
    return {"family": settings["family"], "revision": settings["revision"], "content": settings["content"]}


def _document(db):
    row = db.execute("SELECT revision,content FROM employee_knowledge_document WHERE id=1").fetchone()
    if row is None:
        raise ValueError("Dokumen KB utama belum diinisialisasi oleh operator.")
    return row


def _validate_document(content):
    if not isinstance(content, str) or not content or "\x00" in content:
        raise ValueError("Dokumen KB utama kosong atau tidak valid.")
    try:
        size = len(content.encode("utf-8"))
        serialized = len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("Dokumen KB utama mengandung Unicode tidak valid.") from error
    if size > MAX_SOURCE_BYTES or serialized > 2 * MAX_SOURCE_BYTES - 512:
        raise ValueError("Dokumen KB utama terlalu besar.")


def seed_document(store, family: str, content: str):
    _validate_document(content)
    with store.connect() as db:
        db.begin_write()
        settings = _settings(db)
        if settings["family"] != family:
            raise ValueError("Keluarga dokumen tidak sesuai instance.")
        if db.execute("SELECT id FROM employee_knowledge_document WHERE id=1").fetchone():
            raise KnowledgeConflict("Dokumen KB utama sudah diinisialisasi.")
        db.execute("INSERT INTO employee_knowledge_document(id,revision,content) VALUES (1,0,?)", (content,))


def read_document_admin(store, token):
    with store.connect() as db:
        db.begin_read()
        actor_id = _admin(db, token)
        settings = _settings(db)
        document = _document(db)
        worker = db.execute(
            "SELECT payload FROM machine_worker_state WHERE agent_id=? AND name='knowledge_document.json'",
            (settings["owner_id"],),
        ).fetchone()
        worker_revision = None
        if worker:
            try:
                cached = json.loads(worker["payload"])
            except (TypeError, json.JSONDecodeError):
                _LOG.error("Cache dokumen KB worker %s tidak valid.", settings["family"])
            else:
                if (isinstance(cached, dict) and cached.get("family") == settings["family"]
                        and type(cached.get("revision")) is int and cached["revision"] >= 0
                        and isinstance(cached.get("content"), str)
                        and (cached["revision"] != document["revision"]
                             or cached["content"] == document["content"])):
                    worker_revision = cached["revision"]
                else:
                    _LOG.error("Cache dokumen KB worker %s tidak cocok.", settings["family"])
        proposals = [dict(row) for row in db.execute(
            "SELECT p.id,p.base_revision,p.content,p.author_id,a.name AS author_name,"
            "p.created_at,p.status,p.reviewer_id,r.name AS reviewer_name,"
            "p.reviewed_at,p.published_revision,b.content AS base_content "
            "FROM employee_knowledge_document_proposals p JOIN agents a ON a.id=p.author_id "
            "LEFT JOIN agents r ON r.id=p.reviewer_id "
            "LEFT JOIN employee_knowledge_document_bases b ON b.proposal_id=p.id "
            "ORDER BY p.created_at DESC,p.id DESC LIMIT 10"
        )]
        return {"family": settings["family"], "revision": document["revision"],
                "content": document["content"], "is_owner": actor_id == settings["owner_id"],
                "worker_revision": worker_revision,
                "proposals": proposals}


def propose_document(store, token, content, base_revision):
    _validate_document(content)
    return _propose(store, token, content, base_revision, document=True)


def review_document(store, token, proposal_id, approve):
    return _review(store, token, proposal_id, approve, document=True)


def read_document_machine(db, user, *, allow_roster=False):
    settings = _machine_settings(db, user, allow_roster=allow_roster)
    document = _document(db)
    return {"family": settings["family"], "revision": document["revision"], "content": document["content"]}
