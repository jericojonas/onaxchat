"""Archived (deleted) groups: hidden from routing and lists while chat history keeps its group."""

import time

from database import PostgresConnection


TABLE = "chat_group_archive"
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS chat_group_archive ("
    "group_id TEXT PRIMARY KEY REFERENCES chat_groups(id), "
    "archived_at REAL NOT NULL, archived_by TEXT REFERENCES agents(id))"
)
OPEN_STATUSES = ("queued", "active", "inactive")


def _exists(db, table: str) -> bool:
    if isinstance(db, PostgresConnection):
        return bool(db.execute("SELECT to_regclass(?) IS NOT NULL", (table,)).fetchone()[0])
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def available(db) -> bool:
    return _exists(db, TABLE)


def active_clause(db, column: str) -> str:
    """SQL condition that is true for groups which have not been archived."""
    if not available(db):
        return "1=1"
    return f"NOT EXISTS (SELECT 1 FROM {TABLE} archived WHERE archived.group_id={column})"


def is_active(db, group_id: str) -> bool:
    return db.execute(
        f"SELECT 1 FROM chat_groups g WHERE g.id=? AND {active_clause(db, 'g.id')}", (group_id,)
    ).fetchone() is not None


def protected_agents(db) -> set[str]:
    """Accounts whose group grants belong to AI workers and must not change from Team."""
    now = time.time()
    protected = {row[0] for row in db.execute(
        "SELECT id FROM agents WHERE role='bot' OR ai_identity=1 UNION "
        "SELECT agent_id FROM machine_presence UNION "
        "SELECT agent_id FROM machine_tokens WHERE revoked_at IS NULL AND expires_at>?", (now,))}
    if _exists(db, "employee_ai_roster"):
        import json
        row = db.execute("SELECT agents_json FROM employee_ai_roster WHERE id=1").fetchone()
        if row is not None:
            protected.update(value for value in json.loads(row[0]) if isinstance(value, str))
    return protected


def blockers(db, group_id: str) -> list[str]:
    """Reasons why archiving would break open chats, form choices or AI workers.

    Like LiveChat, a widget whose default group is deleted simply stops opening chats.
    """
    reasons = []
    only_choice = [row[0] for row in db.execute(
        "SELECT w.title FROM widgets w WHERE w.select_group=1 AND w.group_id<>? "
        "AND EXISTS (SELECT 1 FROM widget_groups c WHERE c.widget_id=w.id AND c.group_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM widget_groups c WHERE c.widget_id=w.id AND c.group_id<>?) "
        "ORDER BY w.title", (group_id, group_id, group_id))]
    if only_choice:
        reasons.append("grup adalah satu-satunya pilihan pada form widget " + ", ".join(only_choice))
    widget_chats = db.execute(
        f"SELECT COUNT(*) FROM chats c JOIN widgets w ON w.id=c.widget_id WHERE w.group_id=? AND c.brand<>? "
        f"AND c.status IN ({','.join('?' * len(OPEN_STATUSES))})",
        (group_id, group_id, *OPEN_STATUSES)).fetchone()[0]
    if widget_chats:
        reasons.append(f"masih ada {widget_chats} chat terbuka dari widget grup ini")
    open_chats = db.execute(
        f"SELECT COUNT(*) FROM chats WHERE brand=? AND status IN ({','.join('?' * len(OPEN_STATUSES))})",
        (group_id, *OPEN_STATUSES)).fetchone()[0]
    if open_chats:
        reasons.append(f"masih ada {open_chats} chat yang belum ditutup")
    members = {row[0] for row in db.execute("SELECT agent_id FROM agent_groups WHERE brand=?", (group_id,))}
    if members & protected_agents(db) or db.execute(
            "SELECT 1 FROM machine_token_groups g JOIN machine_tokens t ON t.id=g.token_id "
            "WHERE g.group_id=? AND t.revoked_at IS NULL AND t.expires_at>? LIMIT 1",
            (group_id, time.time())).fetchone():
        reasons.append("grup masih dipakai agen AI")
    return reasons
