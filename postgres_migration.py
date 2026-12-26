"""Checked, transactional import of a private SQLite snapshot into an empty PostgreSQL schema."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

from sqlalchemy import BigInteger, Column, Float, Identity, Integer, LargeBinary, MetaData, Text, create_engine, func, select, text
from sqlalchemy.engine import URL

from access_restrictions import ACCESS_SCHEMA
from database import connect_postgres, postgres_config, quote_identifier
from history_index import INDEXES as HISTORY_INDEXES, install_postgres as install_history, sqlite_triggers
from trusted_domains import DOMAIN_SCHEMA
from worker_state import (
    MACHINE_LEASE_SCHEMA, MACHINE_CONTROL_SCHEMA, MACHINE_CONTROL_POLICY_SCHEMA,
    WORKER_JOURNAL_INDEX, WORKER_JOURNAL_SCHEMA, WORKER_STATE_SCHEMA,
)


# Pin source semantics independently of Store, so its future changes cannot silently reuse stale PG triggers.
SQLITE_TRIGGER_SHA256 = "f7d05dad3ec741505361df112a14292e25afd23dba42157d8ea5dec135d26a8a"


def row_digest(values) -> bytes:
    normalized = []
    for value in values:
        if isinstance(value, (bytes, memoryview)):
            normalized.append(["bytes", hashlib.sha256(value).hexdigest()])
        elif isinstance(value, float):
            normalized.append(["float", value.hex()])
        else:
            normalized.append(value)
    return hashlib.sha256(json.dumps(normalized, ensure_ascii=False).encode()).digest()


def rows_digest(rows) -> tuple[int, str]:
    hashes = sorted(row_digest(row) for row in rows)
    return len(hashes), hashlib.sha256(b"".join(hashes)).hexdigest()


def sqlite_schema(db: sqlite3.Connection) -> dict:
    result = {"tables": [], "indexes": [], "views": [], "triggers": []}
    for name, kind, sql in db.execute(
            "SELECT name,type,sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%' ORDER BY rowid"):
        if kind == "table":
            columns = list(db.execute(f"PRAGMA table_info({quote_identifier(name)})"))
            result["tables"].append({
                "name": name, "sql": sql, "columns": [column[1] for column in columns],
                "types": {column[1]: column[2].upper() for column in columns},
            })
        else:
            result[{"index": "indexes", "view": "views", "trigger": "triggers"}[kind]].append(sql)
    return result


def install_functions(db) -> None:
    db.exec_driver_sql("""
        CREATE FUNCTION ascii_lower(value TEXT) RETURNS TEXT
        LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT translate(value,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')
        $$;
        CREATE FUNCTION julianday(value TEXT) RETURNS DOUBLE PRECISION
        LANGUAGE SQL STABLE STRICT PARALLEL SAFE AS $$
            SELECT (round(extract(epoch FROM value::timestamptz)*1000)/86400000+2440587.5)::double precision
        $$;
        CREATE FUNCTION json_each(json_text TEXT) RETURNS TABLE(value TEXT)
        LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT item #>> '{}' FROM json_array_elements(json_text::json) AS item
        $$;
        CREATE FUNCTION instr(value TEXT, needle TEXT) RETURNS INTEGER
        LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT strpos(value,needle)
        $$;
        CREATE FUNCTION chat_ha_signal() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        DECLARE identifier TEXT;
        BEGIN
            IF TG_TABLE_NAME='chats' THEN identifier:=NEW.id;
            ELSIF TG_OP='DELETE' THEN identifier:=OLD.chat_id;
            ELSE identifier:=NEW.chat_id;
            END IF;
            INSERT INTO chat_revisions(chat_id,revision) VALUES(identifier,1)
            ON CONFLICT(chat_id) DO UPDATE SET revision=chat_revisions.revision+1;
            RETURN NULL;
        END $$;
        CREATE FUNCTION chat_ha_routing() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.current_thread_id IS NOT NULL THEN
                INSERT INTO routing_history(chat_id,thread_id,agent_id,status,occurred_at)
                VALUES(NEW.id,NEW.current_thread_id,NEW.agent_id,NEW.status,
                       to_char(statement_timestamp() AT TIME ZONE 'UTC',
                               'YYYY-MM-DD"T"HH24:MI:SS.MS')||'+00:00');
            END IF;
            RETURN NULL;
        END $$;
    """)


def install_triggers(db, schema: dict) -> None:
    supported = set()
    for table, operations in (
        ("events", ("INSERT",)), ("chat_typing", ("INSERT", "UPDATE", "DELETE")),
        ("chat_reads", ("INSERT", "UPDATE")), ("chat_reactions", ("INSERT", "DELETE")),
        ("thread_tags", ("INSERT", "DELETE")), ("whispers", ("INSERT",)),
    ):
        for operation in operations:
            name = f"signal_{table}_{operation.lower()}"
            supported.add(name)
            db.exec_driver_sql(
                f"CREATE TRIGGER {quote_identifier(name)} AFTER {operation} "
                f"ON {quote_identifier(table)} FOR EACH ROW EXECUTE FUNCTION chat_ha_signal()")
    db.exec_driver_sql(
        "CREATE TRIGGER signal_chat_state AFTER UPDATE OF status,agent_id,current_thread_id ON chats "
        "FOR EACH ROW EXECUTE FUNCTION chat_ha_signal()")
    db.exec_driver_sql(
        "CREATE TRIGGER log_routing_change AFTER UPDATE OF status,agent_id ON chats FOR EACH ROW "
        "WHEN (NEW.status IS DISTINCT FROM OLD.status OR NEW.agent_id IS DISTINCT FROM OLD.agent_id) "
        "EXECUTE FUNCTION chat_ha_routing()")
    supported.update(("signal_chat_state", "log_routing_change"))
    with closing(sqlite3.connect(":memory:")) as check:
        for table in schema["tables"]:
            check.execute(table["sql"])
        for statement in schema["triggers"]:
            check.execute(statement)
        definitions = list(check.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name"))
        actual = {row[0] for row in definitions}
    history = sqlite_triggers()
    legacy = [row for row in definitions if row[0] not in history]
    fingerprint = hashlib.sha256(
        json.dumps(legacy, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    expected_history = {name: sql.replace("CREATE TRIGGER IF NOT EXISTS", "CREATE TRIGGER", 1)
                        for name, sql in history.items()}
    if (actual != supported | history.keys() or fingerprint != SQLITE_TRIGGER_SHA256 or
            {name: sql for name, sql in definitions if name in history} != expected_history):
        raise ValueError("SQLite trigger definitions changed; update the PostgreSQL migration before importing.")
    install_history(db)


def import_snapshot(source: Path, connection, *, schema_name: str = "public") -> dict:
    quoted_schema = quote_identifier(schema_name)
    connection.exec_driver_sql(f"SET LOCAL search_path TO {quoted_schema}")
    existing = connection.execute(text(
        "SELECT table_name FROM information_schema.tables WHERE table_schema=:schema"),
        {"schema": schema_name}).fetchall()
    if existing:
        raise ValueError("Migration requires an empty target schema; existing tables will never be overwritten.")
    with closing(sqlite3.connect(source)) as sqlite:
        if sqlite.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed.")
        if sqlite.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("SQLite foreign keys are invalid.")
        schema = sqlite_schema(sqlite)
        source_engine = create_engine(URL.create("sqlite", database=str(source)))
        try:
            metadata = MetaData()
            metadata.reflect(source_engine)
        finally:
            source_engine.dispose()
        history_indexes = {statement.split()[5] for statement in HISTORY_INDEXES}
        for table in metadata.tables.values():
            for index in list(table.indexes):
                if index.name in history_indexes:
                    table.indexes.remove(index)
            for column in table.columns:
                if isinstance(column.type, Integer):
                    column.type = BigInteger()
                elif isinstance(column.type, Float):
                    column.type = Float(53)
                elif isinstance(column.type, LargeBinary):
                    column.type = LargeBinary()
                elif isinstance(column.type, Text):
                    column.type = Text()
            for foreign_key in table.foreign_key_constraints:
                foreign_key.deferrable = True
                foreign_key.initially = "IMMEDIATE"
            if table.name in {"events", "whispers"}:
                table.append_column(Column("rowid", BigInteger(), Identity(), nullable=False, unique=True))
        metadata.create_all(connection)
        connection.exec_driver_sql("SET CONSTRAINTS ALL DEFERRED")
        verified = {}
        for definition in schema["tables"]:
            name = definition["name"]
            columns = [*definition["columns"], *(["rowid"] if name in {"events", "whispers"} else [])]
            selection = ",".join(quote_identifier(column) for column in columns)
            cursor = sqlite.execute(f"SELECT {selection} FROM {quote_identifier(name)}")
            batch_size = 1 if "BLOB" in definition["types"].values() else 128
            while rows := cursor.fetchmany(batch_size):
                connection.execute(metadata.tables[name].insert(), [
                    dict(zip(columns, row)) for row in rows])
            expected = rows_digest(sqlite.execute(f"SELECT {selection} FROM {quote_identifier(name)}"))
            statement = metadata.tables[name].select().with_only_columns(
                *(metadata.tables[name].c[column] for column in columns)).execution_options(
                    stream_results=True, yield_per=batch_size)
            with connection.execute(statement) as rows:
                actual = rows_digest(rows)
            if actual != expected:
                raise ValueError(f"Imported data checksum differs for table {name}; transaction will roll back.")
            verified[name] = {"rows": actual[0], "sha256": actual[1]}
        connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
        for table in metadata.tables.values():
            for column in table.columns:
                if column.identity is not None or (
                        isinstance(column.type, Integer) and len(table.primary_key.columns) == 1
                        and column.primary_key):
                    sequence = connection.execute(text("SELECT pg_get_serial_sequence(:table,:column)"),
                                                  {"table": table.name, "column": column.name}).scalar_one()
                    if sequence is not None:
                        highest = connection.execute(select(func.max(column))).scalar_one() or 0
                        connection.execute(text("SELECT setval(CAST(:sequence AS regclass),:value,:called)"),
                                           {"sequence": sequence, "value": max(highest, 1),
                                            "called": highest > 0})
        install_functions(connection)
        for table in ("agents", "chat_groups"):
            connection.exec_driver_sql(
                f"CREATE UNIQUE INDEX {table}_ascii_name ON {table}(ascii_lower(name))")
        for statement in schema["views"]:
            connection.exec_driver_sql(statement)
        install_triggers(connection, schema)
        connection.exec_driver_sql(
            "CREATE TABLE chat_ha_schema (id INTEGER PRIMARY KEY CHECK(id=1), "
            "version INTEGER NOT NULL, schema_json TEXT NOT NULL)")
        connection.execute(text("INSERT INTO chat_ha_schema VALUES (1,1,:schema)"),
                           {"schema": json.dumps(schema)})
    return verified


def migrate(source: Path, config_path: Path) -> dict:
    config = postgres_config(config_path)
    if config["database"] == "postgres":
        raise ValueError("The maintenance database must not receive production chat tables.")
    selected = connect_postgres(config_path)
    try:
        host = selected.execute("SELECT host(inet_server_addr())").fetchone()[0]
    finally:
        selected.close()
    engine = create_engine(
        URL.create("postgresql+psycopg", username=config["user"], password=config["password"],
                   host=host, port=config["port"], database=config["database"]),
        connect_args={"connect_timeout": config["timeout"]}, hide_parameters=True)
    try:
        with tempfile.TemporaryDirectory(prefix="chat-ha-migrate-") as directory:
            snapshot = Path(directory) / "snapshot.sqlite3"
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live:
                with closing(sqlite3.connect(snapshot)) as target:
                    live.backup(target)
                    target.execute(ACCESS_SCHEMA)
                    target.execute(DOMAIN_SCHEMA)
                    target.execute(MACHINE_LEASE_SCHEMA)
                    target.execute("INSERT INTO machine_lease_policy VALUES (1,60) ON CONFLICT(id) DO NOTHING")
                    target.execute(MACHINE_CONTROL_POLICY_SCHEMA)
                    target.execute("INSERT INTO machine_control_policy VALUES (1,0) ON CONFLICT(id) DO NOTHING")
                    target.execute(MACHINE_CONTROL_SCHEMA)
                    target.execute(WORKER_STATE_SCHEMA)
                    target.execute(WORKER_JOURNAL_SCHEMA)
                    target.execute(WORKER_JOURNAL_INDEX)
                    target.commit()
            snapshot.chmod(0o600)
            with engine.begin() as connection:
                return import_snapshot(snapshot, connection)
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps({"verified_tables": migrate(arguments.source, arguments.config)}))
