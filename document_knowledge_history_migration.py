"""Preserve original document contents for knowledge proposal history."""

from contextlib import closing
import hashlib
import json
import sqlite3

from sqlalchemy import text

from database import WRITE_LOCK, quote_identifier
from document_knowledge_migration import TABLES, _definitions, _verify
from group_logo_migration import _copy_table_access
from knowledge_base import DOCUMENT_BASES_SCHEMA, _validate_document
from postgres_migration import sqlite_schema


TABLE = "employee_knowledge_document_bases"


def _definition():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE employee_knowledge_document_proposals (id TEXT PRIMARY KEY)")
        db.execute(DOCUMENT_BASES_SCHEMA)
        return next(item for item in sqlite_schema(db)["tables"] if item["name"] == TABLE)


def _verify_history(db):
    columns = db.execute(text(
        "SELECT column_name,data_type,is_nullable,column_default FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name=:table ORDER BY ordinal_position"
    ), {"table": TABLE}).fetchall()
    if (tuple(tuple(row[:3]) for row in columns) !=
            (("proposal_id", "text", "NO"), ("content", "text", "NO"))
            or any(row[3] is not None for row in columns)):
        raise ValueError("Kolom tabel versi asal KB tidak sesuai kontrak.")
    schema = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    relation = f"{schema}.{quote_identifier(TABLE)}"
    constraints = db.execute(text(
        "SELECT contype,pg_get_constraintdef(oid),confrelid=to_regclass(:proposals) "
        "FROM pg_constraint WHERE conrelid=to_regclass(:relation)"
    ), {"relation": relation,
        "proposals": f"{schema}.{quote_identifier('employee_knowledge_document_proposals')}"}).fetchall()
    if (len(constraints) != 2 or not any(row[0] == "p" and row[1] == "PRIMARY KEY (proposal_id)"
                                          for row in constraints)
            or not any(row[0] == "f" and row[2] and
                       row[1].startswith("FOREIGN KEY (proposal_id) REFERENCES ")
                       for row in constraints)):
        raise ValueError("Constraint tabel versi asal KB tidak sesuai kontrak.")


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
    old = [item for item in tables if isinstance(item, dict) and item.get("name") in TABLES]
    if sorted(old, key=lambda x: x["name"]) != sorted(_definitions(), key=lambda x: x["name"]):
        raise ValueError("Metadata dokumen KB tidak sesuai kontrak.")
    for name in TABLES:
        _verify(db, name)
    schema_name = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    relation = f"{schema_name}.{quote_identifier(TABLE)}"
    exists = db.execute(text("SELECT to_regclass(:relation) IS NOT NULL"), {"relation": relation}).scalar_one()
    definitions = [item for item in tables if isinstance(item, dict) and item.get("name") == TABLE]
    expected = _definition()
    if exists:
        if definitions != [expected]:
            raise ValueError("Metadata versi asal KB tidak sesuai tabel.")
    else:
        if definitions:
            raise ValueError("Metadata versi asal KB ada tetapi tabel tidak ditemukan.")
        db.exec_driver_sql(
            f"CREATE TABLE {relation} (proposal_id TEXT PRIMARY KEY REFERENCES "
            f"{schema_name}.employee_knowledge_document_proposals(id), content TEXT NOT NULL)")
        tables.append(expected)
        result = db.execute(text("UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1 AND version=1"),
                            {"schema": json.dumps(schema, ensure_ascii=False)})
        if result.rowcount != 1:
            raise ValueError("Metadata schema HA berubah selama migrasi.")
    _verify_history(db)
    _copy_table_access(db, source="employee_knowledge_document_proposals", target=TABLE)
    db.exec_driver_sql(
        "INSERT INTO employee_knowledge_document_bases(proposal_id,content) "
        "SELECT p.id,d.content FROM employee_knowledge_document_proposals p "
        "JOIN employee_knowledge_document d ON d.id=1 AND p.base_revision=d.revision "
        "ON CONFLICT(proposal_id) DO NOTHING")
    db.exec_driver_sql(
        "INSERT INTO employee_knowledge_document_bases(proposal_id,content) "
        "SELECT p.id,previous.content FROM employee_knowledge_document_proposals p "
        "JOIN employee_knowledge_document_proposals previous "
        "ON previous.status='approved' AND previous.published_revision=p.base_revision "
        "WHERE (SELECT COUNT(*) FROM employee_knowledge_document_proposals matched "
        "WHERE matched.status='approved' AND matched.published_revision=p.base_revision)=1 "
        "ON CONFLICT(proposal_id) DO NOTHING")
    return not exists


def backfill_initial(db, family, content, expected_sha256):
    _validate_document(content)
    if hashlib.sha256(content.encode("utf-8")).hexdigest() != expected_sha256:
        raise ValueError("Hash dokumen asal tidak sesuai bukti seed.")
    setting = db.exec_driver_sql("SELECT family FROM employee_knowledge_settings WHERE id=1").fetchone()
    if setting is None or setting[0] != family:
        raise ValueError("Keluarga dokumen asal tidak sesuai database.")
    current = db.exec_driver_sql("SELECT revision,content FROM employee_knowledge_document WHERE id=1").fetchone()
    if current is None or (current[0] == 0 and current[1] != content):
        raise ValueError("Dokumen asal tidak cocok dengan dokumen aktif revisi 0.")
    conflicts = db.execute(text(
        "SELECT COUNT(*) FROM employee_knowledge_document_bases b "
        "JOIN employee_knowledge_document_proposals p ON p.id=b.proposal_id "
        "WHERE p.base_revision=0 AND b.content<>:content"
    ), {"content": content}).scalar_one()
    if conflicts:
        raise ValueError("Snapshot revisi 0 yang tersimpan berbeda; backfill dibatalkan.")
    result = db.execute(text(
        "INSERT INTO employee_knowledge_document_bases(proposal_id,content) "
        "SELECT id,:content FROM employee_knowledge_document_proposals WHERE base_revision=0 "
        "ON CONFLICT(proposal_id) DO NOTHING"
    ), {"content": content})
    return result.rowcount
