"""Toggle hybrid Qwen AI Karyawan LiveChat per keluarga, dibaca bot CS melalui kunci terpisah."""

import time

from database import PostgresConnection


TABLE = "employee_hybrid"
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS employee_hybrid ("
    "id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL, revision INTEGER NOT NULL, "
    "updated_at REAL NOT NULL, updated_by TEXT REFERENCES agents(id))"
)


def available(db) -> bool:
    if isinstance(db, PostgresConnection):
        return bool(db.execute("SELECT to_regclass('employee_hybrid') IS NOT NULL").fetchone()[0])
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='employee_hybrid'").fetchone() is not None


def settings(db) -> dict:
    row = db.execute("SELECT enabled,revision FROM employee_hybrid WHERE id=1").fetchone() if available(db) else None
    if row is None:
        return {"enabled": False, "revision": 0}
    if row["enabled"] not in (0, 1) or type(row["revision"]) is not int or row["revision"] < 1:
        raise ValueError("Status toggle hybrid tersimpan tidak valid.")
    return {"enabled": bool(row["enabled"]), "revision": row["revision"]}


def save(db, enabled: bool, base_revision: int, agent_id: str) -> dict:
    if type(enabled) is not bool or type(base_revision) is not int:
        raise ValueError("Format toggle hybrid tidak valid.")
    if not available(db):
        raise LookupError("Tabel toggle hybrid belum dimigrasikan pada database ini.")
    current = settings(db)
    if current["revision"] != base_revision:
        raise RuntimeError("Toggle hybrid sudah diubah admin lain; muat ulang halaman.")
    if current["enabled"] == enabled:
        return current
    db.execute(
        "INSERT INTO employee_hybrid (id,enabled,revision,updated_at,updated_by) VALUES (1,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,revision=excluded.revision,"
        "updated_at=excluded.updated_at,updated_by=excluded.updated_by",
        (int(enabled), base_revision + 1, time.time(), agent_id))
    return {"enabled": enabled, "revision": base_revision + 1}
