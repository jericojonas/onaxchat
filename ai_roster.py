"""Approval-gated desired roster for native employee workers."""

import json
import time
import uuid

import knowledge_base


ROSTER_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_roster (
        id INTEGER PRIMARY KEY CHECK(id=1),
        revision INTEGER NOT NULL,
        agents_json TEXT NOT NULL
    )
"""
PROPOSALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS employee_ai_roster_proposals (
        id TEXT PRIMARY KEY,
        base_revision INTEGER NOT NULL,
        agents_json TEXT NOT NULL,
        author_id TEXT NOT NULL REFERENCES agents(id),
        created_at REAL NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        reviewer_id TEXT REFERENCES agents(id),
        reviewed_at REAL,
        published_revision INTEGER
    )
"""


class RosterConflict(ValueError):
    pass


def _accounts(db, ids):
    if not isinstance(ids, list) or len(ids) > 3:
        raise ValueError("Pilih paling banyak tiga agen AI.")
    if any(not isinstance(value, str) for value in ids) or len(set(ids)) != len(ids):
        raise ValueError("Daftar agen AI tidak valid atau mengandung duplikat.")
    result = []
    for agent_id in ids:
        try:
            if str(uuid.UUID(agent_id)) != agent_id:
                raise ValueError
        except ValueError:
            raise ValueError("Identitas agen AI tidak valid.") from None
        agent = db.execute("SELECT id,name,role,suspended FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not agent or agent["suspended"] or agent["role"] not in {"agent", "admin", "bot"}:
            raise ValueError("Agen AI tidak ditemukan atau tidak aktif.")
        groups = sorted(row[0] for row in db.execute(
            "SELECT brand FROM agent_groups WHERE agent_id=?", (agent_id,)))
        if not groups:
            raise ValueError("Agen AI harus memiliki akses setidaknya satu grup.")
        result.append({"id": agent_id, "name": agent["name"], "role": agent["role"], "groups": groups})
    return result


def _active(db, owner_id):
    row = db.execute("SELECT revision,agents_json FROM employee_ai_roster WHERE id=1").fetchone()
    if row is None:
        return 0, [owner_id]
    agents = json.loads(row["agents_json"])
    if (type(row["revision"]) is not int or row["revision"] < 1 or not isinstance(agents, list)
            or len(agents) > 3 or any(not isinstance(value, str) for value in agents)
            or len(set(agents)) != len(agents)):
        raise ValueError("Daftar agen AI tersimpan tidak valid.")
    return row["revision"], agents


def read_admin(store, token):
    with store.connect() as db:
        db.begin_read()
        actor = knowledge_base._admin(db, token)
        settings = knowledge_base._settings(db)
        revision, active = _active(db, settings["owner_id"])
        proposals = []
        for row in db.execute(
                "SELECT p.id,p.base_revision,p.agents_json,p.created_at,p.status,p.reviewed_at,"
                "p.published_revision,a.name AS author_name,r.name AS reviewer_name "
                "FROM employee_ai_roster_proposals p JOIN agents a ON a.id=p.author_id "
                "LEFT JOIN agents r ON r.id=p.reviewer_id ORDER BY p.created_at DESC,p.id DESC LIMIT 100"):
            proposal = dict(row)
            proposal["agents"] = json.loads(proposal.pop("agents_json"))
            proposals.append(proposal)
        pending = {}
        owner_pending = db.execute("SELECT COUNT(*) FROM employee_ai_proposals WHERE status='pending'").fetchone()[0]
        if owner_pending:
            pending[settings["owner_id"]] = owner_pending
        for row in db.execute("SELECT agent_id,COUNT(*) AS amount FROM employee_ai_agent_proposals "
                              "WHERE status='pending' GROUP BY agent_id"):
            pending[row["agent_id"]] = row["amount"]
        return {"family": settings["family"], "revision": revision, "agent_ids": active,
                "is_owner": actor == settings["owner_id"], "proposals": proposals, "pending_models": pending}


def propose(store, token, ids, base_revision):
    if type(base_revision) is not int or base_revision < 0:
        raise ValueError("Revisi daftar agen tidak valid.")
    with store.connect() as db:
        db.begin_write()
        actor = knowledge_base._admin(db, token)
        settings = knowledge_base._settings(db)
        revision, active = _active(db, settings["owner_id"])
        if revision != base_revision:
            raise RosterConflict("Daftar agen AI berubah; muat ulang sebelum mengajukan.")
        agents = _accounts(db, ids)
        if ids == active:
            raise ValueError("Tidak ada perubahan daftar agen AI.")
        identity = str(uuid.uuid4())
        db.execute(
            "INSERT INTO employee_ai_roster_proposals "
            "(id,base_revision,agents_json,author_id,created_at,status) VALUES (?,?,?,?,?,'pending')",
            (identity, revision, json.dumps(agents, ensure_ascii=False, separators=(",", ":")),
             actor, time.time()))
        return identity


def review(store, token, proposal_id, approve):
    if type(approve) is not bool:
        raise ValueError("Keputusan tidak valid.")
    with store.connect() as db:
        db.begin_write()
        actor = knowledge_base._admin(db, token)
        settings = knowledge_base._settings(db)
        if actor != settings["owner_id"]:
            raise PermissionError("Hanya owner yang dapat menyetujui atau menolak usulan.")
        row = db.execute("SELECT base_revision,agents_json,status FROM employee_ai_roster_proposals WHERE id=?",
                         (proposal_id,)).fetchone()
        if row is None:
            raise LookupError("Usulan tidak ditemukan.")
        if row["status"] != "pending":
            raise RosterConflict("Usulan sudah diproses.")
        revision, previous = _active(db, settings["owner_id"])
        published = None
        if approve:
            if revision != row["base_revision"]:
                raise RosterConflict("Daftar agen AI berubah; ajukan ulang.")
            saved = json.loads(row["agents_json"])
            if not isinstance(saved, list) or any(not isinstance(item, dict) or set(item) != {
                    "id", "name", "role", "groups"} for item in saved):
                raise ValueError("Usulan daftar agen AI tidak valid.")
            ids = [item["id"] for item in saved]
            if _accounts(db, ids) != saved:
                raise RosterConflict("Akun atau grup agen berubah; ajukan ulang.")
            for agent_id in set(previous) ^ set(ids):
                if db.execute("SELECT 1 FROM chats WHERE agent_id=? AND status IN ('active','inactive') LIMIT 1",
                              (agent_id,)).fetchone():
                    raise RosterConflict("Agen memiliki chat yang belum selesai; tunggu sebelum mengubah daftar.")
                if db.execute("SELECT 1 FROM machine_worker_journal WHERE agent_id=? AND status='pending' LIMIT 1",
                              (agent_id,)).fetchone():
                    raise RosterConflict("Agen memiliki jurnal yang belum selesai; pulihkan sebelum mengubah daftar.")
            published = revision + 1
            for agent_id in set(previous) ^ set(ids):
                db.execute("UPDATE agents SET accepting=0 WHERE id=?", (agent_id,))
            db.execute("INSERT INTO employee_ai_roster(id,revision,agents_json) VALUES (1,?,?) "
                       "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,agents_json=excluded.agents_json",
                       (published, json.dumps(ids, separators=(",", ":"))))
        db.execute("UPDATE employee_ai_roster_proposals SET status=?,reviewer_id=?,reviewed_at=?,"
                   "published_revision=? WHERE id=? AND status='pending'",
                   ("approved" if approve else "rejected", actor, time.time(), published, proposal_id))
        return published
