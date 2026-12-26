"""Coordinated canonical Chat/Thread ID migration; callers own the transaction."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import UUID

from chat_ids import prepare_schema
from database import quote_identifier


CHAT_COLUMNS = {"chat_id", "source_chat_id"}
THREAD_COLUMNS = {"thread_id", "source_thread_id", "current_thread_id"}
IDENTITY_FIELDS = CHAT_COLUMNS | THREAD_COLUMNS | {"chat", "thread", "Chat ID", "Thread ID"}
WIB = timezone(timedelta(hours=7))


def prepare_postgres_schema(db):
    from postgres_migration import sqlite_schema

    prepare_schema(db)
    with closing(sqlite3.connect(":memory:")) as origin:
        prepare_schema(origin)
        additions = sqlite_schema(origin)["tables"]
    row = db.execute("SELECT schema_json FROM chat_ha_schema WHERE id=1").fetchone()
    if row is None:
        raise ValueError("Metadata ekspor PostgreSQL tidak tersedia")
    metadata = json.loads(row[0])
    existing = {table["name"]: table for table in metadata["tables"]}
    for table in additions:
        if table["name"] in existing:
            if existing[table["name"]] != table:
                raise ValueError("Metadata kontrak ID berbeda dari schema yang didukung")
        else:
            metadata["tables"].append(table)
    db.execute("UPDATE chat_ha_schema SET schema_json=? WHERE id=1", (json.dumps(metadata),))


def migrate_database(db, since):
    db.execute("SET LOCAL search_path TO native_reporting")
    row = db.execute("SELECT payload FROM report_state WHERE name='native_sheet_ids.json'").fetchone()
    if row is None:
        raise ValueError("Peta ID yang sudah tampil di Sheet tidak tersedia")
    aliases = json.loads(row[0])
    db.execute("SET LOCAL search_path TO public")
    result = migrate_app(db, aliases, since)
    for namespace in ("native_history", "native_reporting"):
        db.execute(f"SET LOCAL search_path TO {namespace}")
        migrate_history(db, aliases)
    migrate_reporting_state(db, aliases)
    db.execute("SET LOCAL search_path TO public")
    db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return result


def _update_column(db, table, column, mapping):
    if not mapping:
        return 0
    table, column = quote_identifier(table), quote_identifier(column)
    cases = " ".join("WHEN ? THEN ?" for _ in mapping)
    placeholders = ",".join("?" for _ in mapping)
    parameters = [item for pair in mapping.items() for item in pair] + list(mapping)
    return db.execute(
        f"UPDATE {table} SET {column}=CASE {column} {cases} ELSE {column} END "
        f"WHERE {column} IN ({placeholders})", parameters).rowcount


def _columns(db):
    if isinstance(db, sqlite3.Connection):
        return [(row[0], column[1]) for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
                for column in db.execute(f"PRAGMA table_info({quote_identifier(row[0])})")]
    return [(row[0], row[1]) for row in db.execute(
        "SELECT table_name,column_name FROM information_schema.columns WHERE table_schema=current_schema() "
        "AND table_name IN (SELECT tablename FROM pg_tables WHERE schemaname=current_schema())")]


def _defer_references(db):
    if isinstance(db, sqlite3.Connection):
        db.execute("PRAGMA defer_foreign_keys=ON")
        return
    references = db.execute(
        "SELECT c.relname,f.conname FROM pg_constraint f "
        "JOIN pg_class c ON c.oid=f.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_class target ON target.oid=f.confrelid "
        "WHERE f.contype='f' AND NOT f.condeferrable AND n.nspname=current_schema() "
        "AND target.relname IN ('chats','threads')").fetchall()
    for table, constraint in references:
        db.execute(f"ALTER TABLE {quote_identifier(table)} ALTER CONSTRAINT {quote_identifier(constraint)} "
                   "DEFERRABLE INITIALLY IMMEDIATE")
    db.execute("SET CONSTRAINTS ALL DEFERRED")


def rewrite_state(value, mapping, *, identity=False):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            parts = key.split(":")
            new_key = ":".join(mapping.get(part, part) for part in parts)
            if new_key in result:
                raise ValueError("Tabrakan kunci state saat migrasi identitas")
            result[new_key] = rewrite_state(item, mapping, identity=key in IDENTITY_FIELDS)
        return result
    if isinstance(value, list):
        return [rewrite_state(item, mapping, identity=identity) for item in value]
    return mapping.get(value, value) if identity and isinstance(value, str) else value


def migrate_app(db, aliases, since):
    prepare_schema(db)
    datetime.strptime(since, "%Y-%m-%d")
    maps = {kind: aliases[kind + "s"] for kind in ("chat", "thread")}
    if aliases["since"] != since:
        raise ValueError("Tanggal peta Sheet tidak cocok dengan cakupan migrasi")
    for kind, prefix in (("chat", "C"), ("thread", "T")):
        mapping = maps[kind]
        if len(set(mapping.values())) != len(mapping):
            raise ValueError("Peta ID tujuan duplikat")
        for old, new in mapping.items():
            UUID(old)
            if not re.fullmatch(prefix + r"[A-Z0-9]{9}", new):
                raise ValueError("Format ID tujuan tidak valid")
    policy = db.execute("SELECT short_ids,since FROM chat_id_policy WHERE id=1").fetchone()
    if policy[0]:
        existing = {(row[0], row[1]): row[2] for row in db.execute(
            "SELECT kind,legacy_id,canonical_id FROM chat_identifier_aliases")}
        if policy[1] != since or any(existing.get((kind, old)) != new
                                    for kind, mapping in maps.items() for old, new in mapping.items()):
            raise ValueError("Migrasi aktif memakai peta/tanggal berbeda")
        for kind, table in (("chat", "chats"), ("thread", "threads")):
            for old, new in maps[kind].items():
                if (not db.execute(f"SELECT 1 FROM {table} WHERE id=?", (new,)).fetchone()
                        or db.execute(f"SELECT 1 FROM {table} WHERE id=?", (old,)).fetchone()):
                    raise ValueError("Data canonical tidak cocok dengan peta migrasi aktif")
        return {"chats": 0, "threads": 0}
    if db.execute("SELECT COUNT(*) FROM chats WHERE status!='closed'").fetchone()[0]:
        raise ValueError("Tunggu semua chat ditutup secara normal sebelum migrasi")
    if db.execute("SELECT COUNT(*) FROM machine_worker_journal WHERE status='pending'").fetchone()[0]:
        raise ValueError("Jurnal pending harus direkonsiliasi sebelum migrasi")
    start = datetime.fromisoformat(since).replace(tzinfo=WIB).astimezone(timezone.utc).isoformat()
    today = db.execute("SELECT id,chat_id FROM threads WHERE julianday(created_at)>=julianday(?)", (start,)).fetchall()
    if {row[0] for row in today} != set(maps["thread"]) or {row[1] for row in today} != set(maps["chat"]):
        raise ValueError("Peta Sheet tidak mencakup tepat seluruh thread Today; sinkronkan ulang dahulu")
    for kind, table in (("chat", "chats"), ("thread", "threads")):
        for old, new in maps[kind].items():
            if db.execute(f"SELECT 1 FROM {table} WHERE id=?", (new,)).fetchone():
                raise ValueError("ID tujuan sudah dipakai percakapan lain")
            db.execute("INSERT INTO chat_identifier_aliases VALUES (?,?,?)", (kind, old, new))
    _defer_references(db)
    columns = _columns(db)
    for kind, parent, names in (("chat", "chats", CHAT_COLUMNS), ("thread", "threads", THREAD_COLUMNS)):
        _update_column(db, parent, "id", maps[kind])
        for table, column in columns:
            if column in names:
                _update_column(db, table, column, maps[kind])
    mapping = {**maps["chat"], **maps["thread"]}
    for row in db.execute("SELECT agent_id,name,payload FROM machine_worker_state").fetchall():
        original = json.loads(row["payload"])
        updated = rewrite_state(original, mapping)
        if updated != original:
            db.execute("UPDATE machine_worker_state SET payload=?,revision=revision+1 WHERE agent_id=? AND name=?",
                       (json.dumps(updated, ensure_ascii=False), row["agent_id"], row["name"]))
    db.execute("UPDATE chat_id_policy SET short_ids=1,since=? WHERE id=1", (since,))
    return {"chats": len(maps["chat"]), "threads": len(maps["thread"])}


def migrate_history(db, aliases):
    chat_map, thread_map = aliases["chats"], aliases["threads"]
    _update_column(db, "chat_events", "chat", chat_map)
    _update_column(db, "chat_events", "thread", thread_map)
    _update_column(db, "chat_watch", "chat", chat_map)
    _update_column(db, "chat_watch", "thread", thread_map)
    mapping = {**chat_map, **thread_map}
    changed_days = set()
    for row in db.execute("SELECT rid,day,data FROM requests WHERE day>=?", (aliases["since"],)).fetchall():
        original = json.loads(row["data"])
        updated = rewrite_state(original, mapping)
        if updated != original:
            db.execute("UPDATE requests SET data=? WHERE rid=?",
                       (json.dumps(updated, ensure_ascii=False), row["rid"]))
            changed_days.add(row["day"])
    for day in changed_days:
        db.execute("UPDATE days SET version=version+1 WHERE day=?", (day,))


def migrate_reporting_state(db, aliases):
    mapping = {**aliases["chats"], **aliases["threads"]}
    for name in ("sheet_checkpoint.json", "native_sheet_state.json"):
        row = db.execute("SELECT payload FROM report_state WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"Checkpoint wajib tidak ditemukan: {name}")
        state = rewrite_state(json.loads(row[0]), mapping)
        if name == "native_sheet_state.json":
            state["canonical_ids_since"] = aliases["since"]
        db.execute("UPDATE report_state SET payload=? WHERE name=?", (json.dumps(state), name))
