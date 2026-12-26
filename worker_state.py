"""Lease-fenced storage for native employee recovery state."""

MACHINE_LEASE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS machine_lease_policy (
        id INTEGER PRIMARY KEY CHECK(id=1),
        seconds INTEGER NOT NULL CHECK(seconds BETWEEN 30 AND 60)
    )
"""

MACHINE_CONTROL_POLICY_SCHEMA = """
    CREATE TABLE IF NOT EXISTS machine_control_policy (
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
    )
"""
MACHINE_CONTROL_SCHEMA = """
    CREATE TABLE IF NOT EXISTS machine_runtime_control (
        agent_id TEXT PRIMARY KEY REFERENCES agents(id),
        desired_enabled INTEGER NOT NULL CHECK(desired_enabled IN (0,1)),
        credential_json TEXT NOT NULL
    )
"""


def shared_control_enabled(db) -> bool:
    row = db.execute("SELECT enabled FROM machine_control_policy WHERE id=1").fetchone()
    if row is None or row[0] not in (0, 1):
        raise ValueError("Kebijakan kontrol worker belum tersedia atau tidak valid")
    return bool(row[0])


def worker_enabled(db, agent_id: str) -> bool:
    if not shared_control_enabled(db):
        return True
    row = db.execute("SELECT desired_enabled FROM machine_runtime_control WHERE agent_id=?", (agent_id,)).fetchone()
    if row is None or row[0] not in (0, 1):
        raise ValueError("Desired On/Off worker belum tersedia atau tidak valid")
    return bool(row[0])


def machine_lease_seconds(db) -> int:
    row = db.execute("SELECT seconds FROM machine_lease_policy WHERE id=1").fetchone()
    if row is None or type(row[0]) is not int or not 30 <= row[0] <= 60:
        raise ValueError("Kebijakan lease worker tidak valid atau belum tersedia")
    return row[0]


WORKER_STATE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS machine_worker_state (
        agent_id TEXT NOT NULL REFERENCES agents(id),
        name TEXT NOT NULL,
        groups_json TEXT NOT NULL,
        payload TEXT NOT NULL,
        revision INTEGER NOT NULL,
        PRIMARY KEY(agent_id, name)
    )
"""

WORKER_JOURNAL_SCHEMA = """
    CREATE TABLE IF NOT EXISTS machine_worker_journal (
        agent_id TEXT NOT NULL REFERENCES agents(id),
        journal_key TEXT NOT NULL,
        groups_json TEXT NOT NULL,
        payload TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','done','rejected')),
        PRIMARY KEY(agent_id, journal_key)
    )
"""

WORKER_JOURNAL_INDEX = """
    CREATE INDEX IF NOT EXISTS machine_worker_journal_pending
    ON machine_worker_journal(agent_id, status, journal_key)
"""

WORKER_STATE_NAMES = frozenset({
    "unlock_state.json", "employee_task_state.json", "balance_check_state.json",
    "reset_state.json", "register_state.json", "employee_bank_change_state.json",
    "employee_progress.json", "status_followup.json", "status_ids.json",
    "status_threads.json", "status_bad_ids.json", "status_facts.json", "status_no_form.json",
    "daily_budget.json", "workspace_a_write_ids.json", "knowledge_document.json",
})
