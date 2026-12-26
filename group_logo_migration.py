"""Add the group-logo table to an existing PostgreSQL HA database."""

from contextlib import closing
import json
import sqlite3

from sqlalchemy import text

from database import WRITE_LOCK, quote_identifier
from postgres_migration import sqlite_schema
from storage import GROUP_LOGO_TABLE_SQLITE


TABLE = "chat_group_logos"
PRIVILEGES = {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"}


def _schema_definition() -> dict:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE chat_groups (id TEXT PRIMARY KEY, "
            "name TEXT NOT NULL UNIQUE COLLATE NOCASE)")
        db.execute(GROUP_LOGO_TABLE_SQLITE)
        return next(item for item in sqlite_schema(db)["tables"] if item["name"] == TABLE)


def _table_access(db, table: str) -> tuple[str, tuple[tuple[str, str, bool], ...]]:
    rows = db.execute(text(
        "SELECT pg_get_userbyid(c.relowner), "
        "CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END, "
        "x.privilege_type,x.is_grantable "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "LEFT JOIN LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) x ON TRUE "
        "WHERE n.nspname=current_schema() AND c.relname=:table"),
        {"table": table}).fetchall()
    if not rows:
        raise ValueError(f"Tabel {table} tidak ditemukan pada schema aktif.")
    owner = rows[0][0]
    grants = tuple(sorted((row[1], row[2], bool(row[3])) for row in rows if row[1] is not None))
    return owner, grants


def _copy_table_access(db, *, source: str = "chat_groups", target: str = TABLE) -> None:
    schema = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    source_owner, grants = _table_access(db, source)
    target_owner, target_grants = _table_access(db, target)
    table = f"{schema}.{quote_identifier(target)}"
    for role in {entry[0] for entry in target_grants}:
        grantee = "PUBLIC" if role == "PUBLIC" else quote_identifier(role)
        db.exec_driver_sql(f"REVOKE ALL ON TABLE {table} FROM {grantee}")
    if target_owner != source_owner:
        db.exec_driver_sql(f"ALTER TABLE {table} OWNER TO {quote_identifier(source_owner)}")
    for role, privilege, grantable in grants:
        if privilege not in PRIVILEGES:
            raise ValueError(f"Hak tabel sumber tidak dikenal: {privilege}")
        grantee = "PUBLIC" if role == "PUBLIC" else quote_identifier(role)
        suffix = " WITH GRANT OPTION" if grantable else ""
        db.exec_driver_sql(f"GRANT {privilege} ON TABLE {table} TO {grantee}{suffix}")
    if _table_access(db, target) != (source_owner, grants):
        raise ValueError(f"Hak akses tabel {target} tidak sama dengan tabel {source}.")


def _verify_table(db) -> None:
    columns = db.execute(text(
        "SELECT column_name,data_type,is_nullable,column_default "
        "FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name=:table ORDER BY ordinal_position"),
        {"table": TABLE}).fetchall()
    expected = (("group_id", "text"), ("mime", "text"), ("data", "bytea"), ("version", "integer"))
    if (tuple((row[0], row[1]) for row in columns) != expected
            or any(row[2] != "NO" for row in columns[:3])
            or columns[3][2] != "NO"
            or columns[3][3] is None
            or "".join(char for char in columns[3][3] if char.isdigit()) != "1"):
        raise ValueError("Schema tabel logo tidak sesuai kontrak.")
    constraints = {row[0] for row in db.execute(text(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid=to_regclass(:relation)"),
        {"relation": f'{quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())}.'
                     f'{quote_identifier(TABLE)}'}).fetchall()}
    if not any(value == "PRIMARY KEY (group_id)" for value in constraints):
        raise ValueError("Primary key tabel logo tidak sesuai kontrak.")
    normalized_constraints = {value.replace('"', "") for value in constraints}
    if not any(value.startswith("FOREIGN KEY (group_id) REFERENCES ")
               and "chat_groups(id) ON DELETE CASCADE" in value for value in normalized_constraints):
        raise ValueError("Foreign key tabel logo tidak sesuai kontrak.")


def upgrade_postgres(db) -> bool:
    """Apply the additive migration inside the caller's migration-owner transaction."""
    db.exec_driver_sql("SET LOCAL lock_timeout='2s'")
    db.exec_driver_sql("SET LOCAL statement_timeout='30s'")
    db.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITE_LOCK})")
    row = db.execute(text(
        "SELECT version,schema_json FROM chat_ha_schema WHERE id=1")).fetchone()
    if row is None or row[0] != 1:
        raise ValueError("Schema HA tidak tersedia atau versinya tidak didukung.")
    try:
        schema = json.loads(row[1])
        tables = schema["tables"]
    except (TypeError, KeyError, json.JSONDecodeError) as error:
        raise ValueError("Metadata schema HA tidak valid.") from error
    if not isinstance(tables, list):
        raise ValueError("Metadata tabel schema HA tidak valid.")
    definitions = [item for item in tables if isinstance(item, dict) and item.get("name") == TABLE]
    relation_exists = db.exec_driver_sql(
        f"SELECT to_regclass('{quote_identifier(db.exec_driver_sql('SELECT current_schema()').scalar_one())}."
        f"{quote_identifier(TABLE)}') IS NOT NULL").scalar_one()
    expected = _schema_definition()
    if relation_exists:
        if definitions != [expected]:
            raise ValueError("Tabel logo sudah ada tetapi metadata schema tidak cocok.")
        _verify_table(db)
        _copy_table_access(db)
        return False
    if definitions:
        raise ValueError("Metadata tabel logo ada tetapi tabel PostgreSQL tidak ditemukan.")
    if db.exec_driver_sql("SELECT to_regclass('chat_groups')").scalar_one() is None:
        raise ValueError("Tabel grup belum tersedia.")
    schema_name = quote_identifier(db.exec_driver_sql("SELECT current_schema()").scalar_one())
    db.exec_driver_sql(
        f"LOCK TABLE {schema_name}.{quote_identifier('chat_groups')} IN SHARE ROW EXCLUSIVE MODE")
    db.exec_driver_sql(
        f"CREATE TABLE {schema_name}.{quote_identifier(TABLE)} ("
        "group_id TEXT PRIMARY KEY REFERENCES "
        f"{schema_name}.{quote_identifier('chat_groups')}(id) ON DELETE CASCADE, "
        "mime TEXT NOT NULL, data BYTEA NOT NULL, version INTEGER NOT NULL DEFAULT 1)")
    _verify_table(db)
    _copy_table_access(db)
    tables.append(expected)
    result = db.execute(text(
        "UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1 AND version=1"),
        {"schema": json.dumps(schema, ensure_ascii=False)})
    if result.rowcount != 1:
        raise ValueError("Metadata schema HA berubah selama migrasi.")
    return True
