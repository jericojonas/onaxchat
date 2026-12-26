"""Add full-document knowledge storage without changing supplementary guidance."""

from contextlib import closing
import json
import sqlite3

from sqlalchemy import text

from database import WRITE_LOCK, quote_identifier
from group_logo_migration import _copy_table_access
from knowledge_base import DOCUMENT_PROPOSALS_SCHEMA, DOCUMENT_SETTINGS_SCHEMA
from postgres_migration import sqlite_schema


TABLES = ("employee_knowledge_document", "employee_knowledge_document_proposals")


def _definitions():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE agents (id TEXT PRIMARY KEY)")
        db.execute(DOCUMENT_SETTINGS_SCHEMA)
        db.execute(DOCUMENT_PROPOSALS_SCHEMA)
        return [item for item in sqlite_schema(db)["tables"] if item["name"] in TABLES]


def _verify(db, table):
    expected = {
        TABLES[0]: (("id", "integer", "NO"), ("revision", "integer", "NO"), ("content", "text", "NO")),
        TABLES[1]: (("id", "text", "NO"), ("base_revision", "integer", "NO"),
                    ("content", "text", "NO"), ("author_id", "text", "NO"),
                    ("created_at", "double precision", "NO"), ("status", "text", "NO"),
                    ("reviewer_id", "text", "YES"), ("reviewed_at", "double precision", "YES"),
                    ("published_revision", "integer", "YES")),
    }
    columns = db.execute(text(
        "SELECT column_name,data_type,is_nullable,column_default FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name=:table ORDER BY ordinal_position"
    ), {"table": table}).fetchall()
    if tuple(tuple(row[:3]) for row in columns) != expected[table] or any(row[3] is not None for row in columns):
        raise ValueError(f"Kolom tabel {table} tidak sesuai kontrak.")
    schema = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    relation = f"{schema}.{quote_identifier(table)}"
    constraints = [row[0].replace('"', "") for row in db.execute(text(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass(:relation)"
    ), {"relation": relation}).fetchall()]
    if "PRIMARY KEY (id)" not in constraints:
        raise ValueError(f"Primary key tabel {table} tidak sesuai kontrak.")
    checks = {item for item in constraints if item.startswith("CHECK ")}
    expected_checks = ({"CHECK ((id = 1))"} if table == TABLES[0] else
                       {"CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text])))"})
    if checks != expected_checks:
        raise ValueError(f"Check constraint tabel {table} tidak sesuai kontrak.")
    if table == TABLES[1]:
        foreign_keys = db.execute(text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass(:relation) "
            "AND contype='f' AND confrelid=to_regclass(:agents)"
        ), {"relation": relation, "agents": f"{schema}.{quote_identifier('agents')}"}).scalars().all()
        for column in ("author_id", "reviewer_id"):
            if not any(item.startswith(f"FOREIGN KEY ({column}) REFERENCES ")
                       and item.endswith("agents(id)") for item in foreign_keys):
                raise ValueError(f"Foreign key {table}.{column} tidak sesuai kontrak.")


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
    expected = _definitions()
    definitions = [item for item in tables if isinstance(item, dict) and item.get("name") in TABLES]
    schema_name = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    exists = [db.execute(text("SELECT to_regclass(:relation) IS NOT NULL"),
                         {"relation": f"{schema_name}.{quote_identifier(name)}"}).scalar_one()
              for name in TABLES]
    if any(exists):
        if not all(exists) or sorted(definitions, key=lambda x: x["name"]) != sorted(expected, key=lambda x: x["name"]):
            raise ValueError("Tabel dokumen KB dan metadata schema tidak cocok.")
        for name in TABLES:
            _verify(db, name)
            _copy_table_access(db, source="machine_runtime_control", target=name)
        return False
    if definitions:
        raise ValueError("Metadata dokumen KB ada tetapi tabel tidak ditemukan.")
    db.exec_driver_sql(f"LOCK TABLE {schema_name}.agents IN SHARE ROW EXCLUSIVE MODE")
    db.exec_driver_sql(
        f"CREATE TABLE {schema_name}.{TABLES[0]} (id INTEGER PRIMARY KEY CHECK(id=1), "
        "revision INTEGER NOT NULL, content TEXT NOT NULL)")
    db.exec_driver_sql(
        f"CREATE TABLE {schema_name}.{TABLES[1]} (id TEXT PRIMARY KEY, "
        "base_revision INTEGER NOT NULL, content TEXT NOT NULL, "
        f"author_id TEXT NOT NULL REFERENCES {schema_name}.agents(id), "
        "created_at DOUBLE PRECISION NOT NULL, "
        "status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')), "
        f"reviewer_id TEXT REFERENCES {schema_name}.agents(id), "
        "reviewed_at DOUBLE PRECISION, published_revision INTEGER)")
    for name in TABLES:
        _verify(db, name)
        _copy_table_access(db, source="machine_runtime_control", target=name)
    tables.extend(expected)
    result = db.execute(text(
        "UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1 AND version=1"
    ), {"schema": json.dumps(schema, ensure_ascii=False)})
    if result.rowcount != 1:
        raise ValueError("Metadata schema HA berubah selama migrasi.")
    return True
