"""Add the Qwen hybrid toggle table to an existing PostgreSQL HA database."""

from contextlib import closing
import json
import sqlite3

from sqlalchemy import text

from employee_hybrid import SCHEMA, TABLE
from database import WRITE_LOCK, quote_identifier
from group_logo_migration import _copy_table_access
from postgres_migration import sqlite_schema


COLUMNS = (
    ("id", "integer", "NO"), ("enabled", "integer", "NO"), ("revision", "integer", "NO"),
    ("updated_at", "double precision", "NO"), ("updated_by", "text", "YES"),
)


def _definition() -> dict:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE agents (id TEXT PRIMARY KEY)")
        db.execute(SCHEMA)
        return next(item for item in sqlite_schema(db)["tables"] if item["name"] == TABLE)


def _verify(db, schema_name: str) -> None:
    columns = db.execute(text(
        "SELECT column_name,data_type,is_nullable,column_default FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name=:table ORDER BY ordinal_position"),
        {"table": TABLE}).fetchall()
    if tuple(tuple(row[:3]) for row in columns) != COLUMNS or any(row[3] is not None for row in columns):
        raise ValueError("Kolom tabel toggle hybrid tidak sesuai kontrak.")
    constraints = [row[0].replace('"', "") for row in db.execute(text(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass(:relation)"),
        {"relation": f"{schema_name}.{quote_identifier(TABLE)}"}).fetchall()]
    if "PRIMARY KEY (id)" not in constraints or "CHECK ((id = 1))" not in constraints:
        raise ValueError("Constraint tabel toggle hybrid tidak sesuai kontrak.")
    if not any(item.startswith("FOREIGN KEY (updated_by) REFERENCES ") and item.endswith("agents(id)")
               for item in constraints):
        raise ValueError("Foreign key tabel toggle hybrid tidak sesuai kontrak.")


def upgrade_postgres(db) -> bool:
    """Apply the additive migration inside the caller's migration-owner transaction."""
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
    expected = _definition()
    definitions = [item for item in tables if isinstance(item, dict) and item.get("name") == TABLE]
    schema_name = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    exists = db.execute(text("SELECT to_regclass(:relation) IS NOT NULL"),
                        {"relation": f"{schema_name}.{quote_identifier(TABLE)}"}).scalar_one()
    if exists:
        if definitions != [expected]:
            raise ValueError("Tabel toggle hybrid sudah ada tetapi metadata schema tidak cocok.")
        _verify(db, schema_name)
        _copy_table_access(db, source="chat_groups", target=TABLE)
        return False
    if definitions:
        raise ValueError("Metadata tabel toggle hybrid ada tetapi tabel PostgreSQL tidak ditemukan.")
    db.exec_driver_sql(f"LOCK TABLE {schema_name}.agents IN SHARE ROW EXCLUSIVE MODE")
    db.exec_driver_sql(
        f"CREATE TABLE {schema_name}.{quote_identifier(TABLE)} (id INTEGER PRIMARY KEY CHECK (id = 1), "
        "enabled INTEGER NOT NULL, revision INTEGER NOT NULL, "
        f"updated_at DOUBLE PRECISION NOT NULL, updated_by TEXT REFERENCES {schema_name}.agents(id))")
    _verify(db, schema_name)
    _copy_table_access(db, source="chat_groups", target=TABLE)
    tables.append(expected)
    result = db.execute(text("UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1 AND version=1"),
                        {"schema": json.dumps(schema, ensure_ascii=False)})
    if result.rowcount != 1:
        raise ValueError("Metadata schema HA berubah selama migrasi.")
    return True
