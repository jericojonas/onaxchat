"""Add the encrypted reusable AI token registry to an HA database."""

from contextlib import closing
import json
import sqlite3

from sqlalchemy import text

import ai_vault
from database import WRITE_LOCK, quote_identifier
from group_logo_migration import _copy_table_access
from postgres_migration import sqlite_schema


TABLE = "employee_ai_vault"


def _definition():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(ai_vault.SCHEMA)
        return next(item for item in sqlite_schema(db)["tables"] if item["name"] == TABLE)


def _verify(db, relation):
    columns = db.execute(text(
        "SELECT column_name,data_type,is_nullable,column_default FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name=:table ORDER BY ordinal_position"
    ), {"table": TABLE}).fetchall()
    expected = (("id", "text", "NO"), ("kind", "text", "NO"), ("ciphertext", "text", "NO"))
    if tuple(tuple(row[:3]) for row in columns) != expected or any(row[3] is not None for row in columns):
        raise ValueError("Kolom vault AI tidak sesuai kontrak.")
    constraints = {row[0].replace('"', "") for row in db.execute(text(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass(:relation)"
    ), {"relation": relation})}
    expected_constraints = {
        "PRIMARY KEY (id)",
        "CHECK ((kind = ANY (ARRAY['provider'::text, 'token'::text])))",
    }
    if constraints != expected_constraints:
        raise ValueError("Constraint vault AI tidak sesuai kontrak.")


def upgrade_postgres(db):
    db.exec_driver_sql("SET LOCAL lock_timeout='2s'")
    db.exec_driver_sql("SET LOCAL statement_timeout='30s'")
    db.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITE_LOCK})")
    row = db.execute(text("SELECT version,schema_json FROM chat_ha_schema WHERE id=1")).fetchone()
    if row is None or row[0] != 1:
        raise ValueError("Schema HA tidak tersedia atau versinya tidak didukung.")
    try:
        schema = json.loads(row[1])
        tables = schema["tables"]
    except (TypeError, KeyError, json.JSONDecodeError) as error:
        raise ValueError("Metadata schema HA tidak valid.") from error
    if not isinstance(tables, list):
        raise ValueError("Metadata tabel schema HA tidak valid.")
    definition = _definition()
    existing = [item for item in tables if isinstance(item, dict) and item.get("name") == TABLE]
    schema_name = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    relation = f"{schema_name}.{quote_identifier(TABLE)}"
    exists = db.execute(text("SELECT to_regclass(:relation) IS NOT NULL"), {"relation": relation}).scalar_one()
    if exists:
        if existing != [definition]:
            raise ValueError("Tabel vault AI dan metadata schema tidak cocok.")
        _verify(db, relation)
        _copy_table_access(db, source="machine_runtime_control", target=TABLE)
        return False
    if existing:
        raise ValueError("Metadata vault AI ada tetapi tabel tidak ditemukan.")
    db.exec_driver_sql(
        f"CREATE TABLE {relation} (id TEXT PRIMARY KEY, kind TEXT NOT NULL "
        "CHECK(kind IN ('provider','token')), ciphertext TEXT NOT NULL)")
    _verify(db, relation)
    _copy_table_access(db, source="machine_runtime_control", target=TABLE)
    tables.append(definition)
    result = db.execute(text("UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1 AND version=1"),
                        {"schema": json.dumps(schema, ensure_ascii=False)})
    if result.rowcount != 1:
        raise ValueError("Metadata schema HA berubah selama migrasi.")
    return True
