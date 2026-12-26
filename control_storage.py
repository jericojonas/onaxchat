"""Database operations for native worker control, using the active chat backend."""

import argparse
from contextlib import closing, contextmanager
import json
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
import sys
import time

import ai_roster
import knowledge_base
from database import SQLiteConnection, connect_postgres
from storage import digest
from worker_state import WORKER_STATE_NAMES, machine_lease_seconds, shared_control_enabled, worker_enabled


BOOTSTRAP_MARKER = "ha_bootstrap_complete.json"


@contextmanager
def connection(path: Path, postgres_config: Path | None, *, write: bool):
    if postgres_config is not None:
        db = connect_postgres(postgres_config)
    else:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw" if write
                             else path.resolve().as_uri() + "?mode=ro",
                             uri=True, timeout=10, factory=SQLiteConnection)
        db.row_factory = sqlite3.Row
    with closing(db), db:
        if write:
            db.begin_write()
        else:
            db.begin_read()
        yield db


def observation(db, name: str) -> dict:
    rows = db.execute(
        "SELECT a.id,a.role,a.accepting,a.ai_identity,p.last_seen,p.expires_at,p.group_id "
        "FROM agents a LEFT JOIN machine_presence_grants p ON p.agent_id=a.id WHERE a.name=?",
        (name,)).fetchall()
    row = rows[0] if rows else None
    if row is None or not (row["role"] == "bot" or row["ai_identity"]):
        raise RuntimeError("Akun identitas AI tidak tersedia; jalankan manage.py set-ai-identity terlebih dahulu")
    result = dict(row)
    result["groups"] = sorted(item["group_id"] for item in rows if item["group_id"] is not None)
    del result["group_id"]
    result["browser_sessions"] = db.execute(
        "SELECT COUNT(*) FROM sessions WHERE agent_id=?", (row["id"],)).fetchone()[0]
    result["active_chats"] = db.execute(
        "SELECT COUNT(*) FROM chats WHERE agent_id=? AND status IN ('active','inactive')",
        (row["id"],)).fetchone()[0]
    result["lease_seconds"] = machine_lease_seconds(db)
    result["shared_control"] = shared_control_enabled(db)
    if result["shared_control"]:
        result["desired_enabled"] = worker_enabled(db, row["id"])
        budget = db.execute("SELECT payload FROM machine_worker_state WHERE agent_id=? AND name=?",
                            (row["id"], "daily_budget.json")).fetchone()
        if budget is None:
            raise RuntimeError("Kuota bersama belum diinisialisasi")
        usage = json.loads(budget[0])
        if (not isinstance(usage, dict) or any(
                not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
                or type(used) is not int or used < 0 for day, used in usage.items())):
            raise ValueError("Kuota bersama tidak valid")
        result["daily_calls_used_utc"] = usage.get(datetime.now(timezone.utc).date().isoformat(), 0)
        result["journal"] = {status: 0 for status in ("pending", "done", "rejected")}
        for status, count in db.execute("SELECT status,COUNT(*) FROM machine_worker_journal "
                                        "WHERE agent_id=? GROUP BY status", (row["id"],)):
            result["journal"][status] = count
    return result


def pause_if_idle(db, name: str) -> None:
    agent = db.execute("SELECT id,role,ai_identity FROM agents WHERE name=?", (name,)).fetchone()
    if not agent or not (agent[1] == "bot" or agent[2]):
        raise RuntimeError("Identitas AI instance tidak tersedia")
    if db.execute("SELECT COUNT(*) FROM chats WHERE agent_id=? AND status IN ('active','inactive')",
                  (agent[0],)).fetchone()[0]:
        raise RuntimeError("AI masih memiliki chat aktif; alihkan/selesaikan chat sebelum Off/restart")
    db.execute("UPDATE agents SET accepting=0 WHERE id=?", (agent[0],))


def set_enabled(db, name: str, enabled: bool) -> None:
    if not shared_control_enabled(db):
        raise RuntimeError("Kontrol bersama belum diaktifkan")
    agent = db.execute("SELECT id FROM agents WHERE name=? AND (role='bot' OR ai_identity=1)", (name,)).fetchone()
    if agent is None:
        raise RuntimeError("Identitas AI instance tidak tersedia")
    worker_enabled(db, agent[0])
    if not enabled:
        pause_if_idle(db, name)
    db.execute("UPDATE machine_runtime_control SET desired_enabled=? WHERE agent_id=?",
               (enabled, agent[0]))


def persist_credential(db, name: str, payload: dict, *, enabled: bool | None = None) -> None:
    if (not isinstance(payload, dict) or not isinstance(payload.get("token"), str)
            or not payload["token"].startswith("bcm_")
            or not isinstance(payload.get("groups"), list) or not payload["groups"]
            or any(not isinstance(group, str) for group in payload["groups"])):
        raise ValueError("Kredensial worker tidak valid")
    agent = db.execute("SELECT id FROM agents WHERE name=? AND (role='bot' OR ai_identity=1)", (name,)).fetchone()
    grant = db.execute("SELECT id,agent_id FROM machine_tokens WHERE token_hash=? AND revoked_at IS NULL",
                       (digest(payload["token"]),)).fetchone()
    if agent is None or grant is None or grant[0] != payload.get("id") or grant[1] != agent[0]:
        raise ValueError("Kredensial bukan milik identitas AI yang dipilih")
    groups = {row[0] for row in db.execute("SELECT group_id FROM machine_token_groups WHERE token_id=?",
                                          (grant[0],))}
    if groups != set(payload["groups"]):
        raise ValueError("Grup kredensial berbeda dari grant mesin")
    encoded = json.dumps(payload)
    if enabled is None:
        updated = db.execute("UPDATE machine_runtime_control SET credential_json=? WHERE agent_id=?",
                             (encoded, agent[0])).rowcount
        if updated != 1:
            raise RuntimeError("Kontrol worker belum diinisialisasi")
    else:
        db.execute("INSERT INTO machine_runtime_control VALUES (?,?,?) "
                   "ON CONFLICT(agent_id) DO UPDATE SET desired_enabled=excluded.desired_enabled,"
                   "credential_json=excluded.credential_json", (agent[0], enabled, encoded))


def check_new_worker(db, name: str, *, require_identity: bool) -> str:
    if not shared_control_enabled(db):
        raise RuntimeError("Inisialisasi worker baru memerlukan kontrol bersama")
    agent = db.execute(
        "SELECT id,role,ai_identity,accepting,suspended FROM agents WHERE name=?", (name,)).fetchone()
    if (agent is None or agent["suspended"] or
            require_identity and not (agent["role"] == "bot" or agent["ai_identity"])):
        raise RuntimeError("Identitas AI aktif untuk worker baru tidak tersedia")
    agent_id = agent["id"]
    settings = knowledge_base._settings(db)
    _, roster = ai_roster._active(db, settings["owner_id"])
    if agent_id == settings["owner_id"] or agent_id not in roster:
        raise RuntimeError("Akun tambahan belum disetujui dalam daftar agen AI")
    if not db.execute("SELECT 1 FROM employee_ai_agent_settings WHERE agent_id=?", (agent_id,)).fetchone():
        raise RuntimeError("Konfigurasi AI akun tambahan belum disetujui")
    if agent["accepting"]:
        raise RuntimeError("Akun masih menerima chat; pause sebelum inisialisasi")
    if db.execute("SELECT 1 FROM chats WHERE agent_id=? AND status IN ('active','inactive') LIMIT 1",
                  (agent_id,)).fetchone():
        raise RuntimeError("Akun masih memiliki chat yang belum selesai")
    if db.execute("SELECT 1 FROM sessions WHERE agent_id=? AND expires>? LIMIT 1",
                  (agent_id, time.time())).fetchone():
        raise RuntimeError("Akun masih memiliki sesi dashboard aktif")
    if db.execute("SELECT 1 FROM machine_runtime_control WHERE agent_id=?", (agent_id,)).fetchone():
        raise RuntimeError("Kontrol worker sudah ada; periksa dan lanjutkan tanpa inisialisasi ulang")
    if (db.execute("SELECT 1 FROM machine_worker_state WHERE agent_id=? LIMIT 1", (agent_id,)).fetchone()
            or db.execute("SELECT 1 FROM machine_worker_journal WHERE agent_id=? LIMIT 1", (agent_id,)).fetchone()
            or db.execute("SELECT 1 FROM machine_presence WHERE agent_id=? LIMIT 1", (agent_id,)).fetchone()):
        raise RuntimeError("State, jurnal, atau presence worker sudah ada; pemulihan manual diperlukan")
    return agent_id


def prepare_new_identity(db, name: str) -> None:
    agent_id = check_new_worker(db, name, require_identity=False)
    if db.execute("SELECT 1 FROM machine_tokens WHERE agent_id=? AND revoked_at IS NULL AND expires_at>? LIMIT 1",
                  (agent_id, time.time())).fetchone():
        raise RuntimeError("Akun masih memiliki token mesin aktif; periksa sebelum mengubah identitas")
    db.execute("UPDATE agents SET ai_identity=1 WHERE id=?", (agent_id,))


def initialize_new_worker(db, name: str, payload: dict) -> None:
    agent_id = check_new_worker(db, name, require_identity=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("token"), str):
        raise ValueError("Kredensial worker tidak valid")
    grant = db.execute(
        "SELECT id FROM machine_tokens WHERE token_hash=? AND agent_id=? AND revoked_at IS NULL "
        "AND expires_at>? AND scope='chats:read'", (digest(payload["token"]), agent_id, time.time())).fetchone()
    if grant is None:
        raise ValueError("Kredensial worker tidak aktif atau bukan milik akun")
    scopes = {row[0] for row in db.execute("SELECT scope FROM machine_token_scopes WHERE token_id=?", (grant[0],))}
    if not {"employee:run", "presence:write", "messages:send", "chats:handoff"} <= scopes:
        raise ValueError("Scope kredensial worker belum lengkap")
    if db.execute(
            "SELECT 1 FROM machine_token_groups g WHERE g.token_id=? AND NOT EXISTS "
            "(SELECT 1 FROM agent_groups a WHERE a.agent_id=? AND a.brand=g.group_id) LIMIT 1",
            (grant[0], agent_id)).fetchone():
        raise ValueError("Grup kredensial tidak lagi menjadi anggota akun")
    if db.execute("SELECT 1 FROM machine_tokens WHERE agent_id=? AND id<>? AND revoked_at IS NULL "
                  "AND expires_at>? LIMIT 1", (agent_id, grant[0], time.time())).fetchone():
        raise RuntimeError("Akun memiliki token mesin aktif lain; periksa sebelum inisialisasi")
    persist_credential(db, name, payload, enabled=False)


def credential(db, name: str) -> dict:
    row = db.execute("SELECT c.credential_json FROM machine_runtime_control c JOIN agents a ON a.id=c.agent_id "
                     "WHERE a.name=?", (name,)).fetchone()
    if row is None:
        raise RuntimeError("Kredensial bersama belum diinisialisasi")
    value = json.loads(row[0])
    persist_credential(db, name, value)
    value["expires_at"] = db.execute("SELECT expires_at FROM machine_tokens WHERE id=?",
                                     (value["id"],)).fetchone()[0]
    return value


def bootstrap_status(db, name: str) -> dict:
    if not shared_control_enabled(db):
        raise RuntimeError("Bootstrap memerlukan kontrol bersama")
    agent = db.execute("SELECT id,role,ai_identity,suspended FROM agents WHERE name=?", (name,)).fetchone()
    if agent is None:
        raise RuntimeError("Identitas AI worker tidak tersedia")
    row = db.execute("SELECT desired_enabled,credential_json FROM machine_runtime_control WHERE agent_id=?",
                     (agent["id"],)).fetchone()
    if row is None:
        return {"enabled": False, "complete": False}
    if agent["suspended"] or not (agent["role"] == "bot" or agent["ai_identity"]):
        raise RuntimeError("Identitas AI worker tidak tersedia")
    if row["desired_enabled"] not in (0, 1):
        raise ValueError("Desired On/Off worker tidak valid")
    value = json.loads(row["credential_json"])
    groups = value.get("groups") if isinstance(value, dict) else None
    if (not isinstance(groups, list) or not groups or any(not isinstance(group, str) or not group for group in groups)
            or len(groups) != len(set(groups))):
        raise ValueError("Grup kredensial worker tidak valid")
    marker = db.execute("SELECT groups_json,payload,revision FROM machine_worker_state "
                        "WHERE agent_id=? AND name=?", (agent["id"], BOOTSTRAP_MARKER)).fetchone()
    if marker is not None and (json.loads(marker["groups_json"]) != sorted(groups)
                               or json.loads(marker["payload"]) != {"version": 1}
                               or marker["revision"] != 1):
        raise ValueError("Penanda bootstrap worker tidak cocok dengan kredensial")
    return {"enabled": bool(row["desired_enabled"]), "complete": marker is not None}


def finish_bootstrap(db, name: str, *, knowledge_document: bool) -> None:
    status = bootstrap_status(db, name)
    if status["complete"]:
        return
    if not status["enabled"]:
        raise RuntimeError("Worker belum diizinkan menjalankan bootstrap")
    agent = db.execute("SELECT id,accepting FROM agents WHERE name=?", (name,)).fetchone()
    agent_id = agent["id"]
    settings = knowledge_base._settings(db)
    _, roster = ai_roster._active(db, settings["owner_id"])
    if agent_id == settings["owner_id"] or agent_id not in roster:
        raise RuntimeError("Akun tambahan belum disetujui dalam daftar agen AI")
    if not db.execute("SELECT 1 FROM employee_ai_agent_settings WHERE agent_id=?", (agent_id,)).fetchone():
        raise RuntimeError("Konfigurasi AI akun tambahan belum disetujui")
    if agent["accepting"] or db.execute(
            "SELECT 1 FROM chats WHERE agent_id=? AND status IN ('active','inactive') LIMIT 1",
            (agent_id,)).fetchone():
        raise RuntimeError("Worker bootstrap masih menerima atau memiliki chat")
    presence = db.execute("SELECT last_seen FROM machine_presence WHERE agent_id=?", (agent_id,)).fetchone()
    if presence is None or presence["last_seen"] != 0:
        raise RuntimeError("Lease bootstrap belum dilepas")
    if db.execute("SELECT 1 FROM machine_worker_journal WHERE agent_id=? LIMIT 1", (agent_id,)).fetchone():
        raise RuntimeError("Jurnal worker baru tidak kosong; periksa sebelum aktivasi")
    value = credential(db, name)
    if value["expires_at"] <= time.time():
        raise RuntimeError("Kredensial bootstrap sudah kedaluwarsa")
    groups = sorted(value["groups"])
    required = WORKER_STATE_NAMES if knowledge_document else WORKER_STATE_NAMES - {"knowledge_document.json"}
    for state_name in required:
        state = db.execute("SELECT groups_json,payload,revision FROM machine_worker_state "
                           "WHERE agent_id=? AND name=?", (agent_id, state_name)).fetchone()
        if (state is None or json.loads(state["groups_json"]) != groups or type(state["revision"]) is not int
                or state["revision"] < 1 or not isinstance(json.loads(state["payload"]), dict)):
            raise RuntimeError(f"State bootstrap {state_name} belum lengkap atau tidak cocok")
        if state_name == "daily_budget.json":
            usage = json.loads(state["payload"])
            if any(not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
                   or type(used) is not int or used < 0 for day, used in usage.items()):
                raise ValueError("Kuota bootstrap tidak valid")
    db.execute("INSERT INTO machine_worker_state VALUES (?,?,?,?,1)",
               (agent_id, BOOTSTRAP_MARKER, json.dumps(groups, separators=(",", ":")), '{"version":1}'))


def report_status(db) -> dict:
    rows = {row[0]: (json.loads(row[1]), row[2]) for row in db.execute(
        "SELECT name,payload,updated_at FROM native_reporting.report_state "
        "WHERE name IN ('native_sheet_state.json','archive_state.json')")}
    if "native_sheet_state.json" not in rows:
        raise RuntimeError("Checkpoint Sheet bersama belum diinisialisasi")
    if any(not isinstance(value[0], dict) for value in rows.values()):
        raise ValueError("Checkpoint laporan bersama tidak valid")
    return {"last_sync_at": rows["native_sheet_state.json"][1],
            "archive": rows["archive_state.json"][0] if "archive_state.json" in rows else {}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("observation", "pause", "on", "off", "credential", "prepare-identity",
                                            "persist-credential", "initialize", "initialize-new",
                                            "bootstrap-status", "bootstrap-finish", "report"))
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--postgres-config", type=Path)
    parser.add_argument("--name", required=True)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--enabled", choices=("on", "off"))
    parser.add_argument("--knowledge-document", action="store_true")
    args = parser.parse_args()
    with connection(args.database, args.postgres_config,
                    write=args.command not in {"observation", "bootstrap-status", "report"}) as db:
        if args.command == "observation":
            print(json.dumps(observation(db, args.name)))
        elif args.command == "pause":
            pause_if_idle(db, args.name)
        elif args.command == "prepare-identity":
            prepare_new_identity(db, args.name)
        elif args.command in {"on", "off"}:
            if args.command == "off" and not shared_control_enabled(db):
                pause_if_idle(db, args.name)
            else:
                set_enabled(db, args.name, args.command == "on")
        elif args.command == "credential":
            print(json.dumps(credential(db, args.name)))
        elif args.command == "bootstrap-status":
            print(json.dumps(bootstrap_status(db, args.name)))
        elif args.command == "bootstrap-finish":
            finish_bootstrap(db, args.name, knowledge_document=args.knowledge_document)
        elif args.command == "report":
            if args.postgres_config is None:
                raise ValueError("Laporan bersama memerlukan PostgreSQL")
            print(json.dumps(report_status(db)))
        else:
            if args.input is None or (args.command == "initialize" and args.enabled is None):
                parser.error("Kredensial privat dan desired On/Off wajib saat inisialisasi")
            payload = json.loads(sys.stdin.read() if str(args.input) == "-" else args.input.read_text())
            if args.command == "initialize-new":
                if args.enabled is not None:
                    parser.error("Worker baru selalu diinisialisasi Off")
                initialize_new_worker(db, args.name, payload)
            else:
                persist_credential(db, args.name, payload,
                                   enabled=args.enabled == "on" if args.command == "initialize" else None)


if __name__ == "__main__":
    main()
