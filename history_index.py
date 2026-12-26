"""Derived inbox metadata; original chats, threads and messages remain authoritative."""

import json
import sqlite3
from contextlib import closing

from database import WRITE_LOCK, ascii_lower, quote_identifier

TABLES = (
    "CREATE TABLE IF NOT EXISTS inbox_clock (id INTEGER PRIMARY KEY CHECK(id=1), generation BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS inbox_counts (brand TEXT NOT NULL, agent_id TEXT NOT NULL, "
    "status TEXT NOT NULL, amount BIGINT NOT NULL, PRIMARY KEY(brand,agent_id,status))",
)

INDEXES = (
    "CREATE INDEX IF NOT EXISTS inbox_closed_order ON chats(inbox_started_at,id) WHERE status='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_closed_group ON chats(brand,inbox_started_at,id) WHERE status='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_closed_owner ON chats(agent_id,inbox_started_at,id) WHERE status='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_closed_dates ON chats(inbox_started_day) WHERE status='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_open_order ON chats(updated_at,id) WHERE status!='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_open_group ON chats(brand,updated_at,id) WHERE status!='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_open_owner ON chats(agent_id,updated_at,id) WHERE status!='closed'",
    "CREATE INDEX IF NOT EXISTS inbox_preview ON events(thread_id) "
    "WHERE private=0 AND kind!='filled_form'",
    "CREATE INDEX IF NOT EXISTS inbox_unread ON events(thread_id) "
    "WHERE private=0 AND sender_role='customer' AND kind IN ('message','file')",
)

CHAT_FIELDS = "brand,agent_id,status,current_thread_id,created_at,updated_at,customer_name,login_id,category"
RELATED = {
    "events": ("INSERT", "UPDATE", "DELETE"),
    "thread_tags": ("INSERT", "UPDATE", "DELETE"),
    "chat_reads": ("INSERT", "UPDATE", "DELETE"),
    "agent_groups": ("INSERT", "UPDATE", "DELETE"),
    "agents": ("UPDATE OF name,display_name,role,suspended",),
    "chat_groups": ("UPDATE OF name",),
}
TICK = "UPDATE inbox_clock SET generation=generation+1 WHERE id=1;"


def sqlite_triggers() -> dict[str, str]:
    result = {}

    def trigger(name, event, table, body, condition=""):
        result[name] = (
            f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON {table} "
            f"{condition} BEGIN {body} END")

    def remove(prefix):
        return (
            f"UPDATE inbox_counts SET amount=amount-1 WHERE brand={prefix}.brand "
            f"AND agent_id=COALESCE({prefix}.agent_id,'') AND status={prefix}.status;"
            "DELETE FROM inbox_counts WHERE amount=0;")

    def add(prefix):
        return (
            f"INSERT INTO inbox_counts VALUES ({prefix}.brand,COALESCE({prefix}.agent_id,''),{prefix}.status,1) "
            "ON CONFLICT(brand,agent_id,status) DO UPDATE SET amount=amount+1;")

    started = "COALESCE((SELECT created_at FROM threads WHERE id=NEW.current_thread_id),NEW.created_at)"
    update = f"UPDATE chats SET inbox_started_at={started},inbox_started_day=julianday({started}) WHERE id=NEW.id;"
    trigger("history_chats_insert", "INSERT", "chats", update + add("NEW") + TICK)
    trigger("history_chats_update", f"UPDATE OF {CHAT_FIELDS}", "chats", update + TICK)
    trigger("history_chats_delete", "DELETE", "chats", remove("OLD") + TICK)
    trigger("history_counts_update", "UPDATE OF brand,agent_id,status", "chats", remove("OLD") + add("NEW"),
            "WHEN OLD.brand IS NOT NEW.brand OR OLD.agent_id IS NOT NEW.agent_id OR OLD.status IS NOT NEW.status")
    for event in ("INSERT", "UPDATE", "DELETE"):
        prefix = "OLD" if event == "DELETE" else "NEW"
        started = f"COALESCE((SELECT created_at FROM threads WHERE id=chats.current_thread_id),chats.created_at)"
        trigger(f"history_threads_{event.lower()}", event, "threads",
                f"UPDATE chats SET inbox_started_at={started},inbox_started_day=julianday({started}) "
                f"WHERE id={prefix}.chat_id AND current_thread_id={prefix}.id;" + TICK)
    for table, events in RELATED.items():
        for event in events:
            trigger(f"history_{table}_{event.split()[0].lower()}", event, table, TICK)
    return result


def prepare_sqlite(db) -> None:
    existing = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_clock'").fetchone()
    columns = {row["name"] for row in db.execute("PRAGMA table_info(chats)")}
    for name, kind in (("inbox_started_at", "TEXT NOT NULL DEFAULT ''"), ("inbox_started_day", "REAL")):
        if name not in columns:
            db.execute(f"ALTER TABLE chats ADD COLUMN {name} {kind}")
    for statement in TABLES:
        db.execute(statement)
    if db.execute("SELECT generation FROM inbox_clock WHERE id=1").fetchone() is None:
        if existing:
            raise ValueError("Metadata indeks histori SQLite tidak lengkap; periksa database sebelum melanjutkan.")
        started = "COALESCE((SELECT created_at FROM threads WHERE id=chats.current_thread_id),created_at)"
        db.execute(f"UPDATE chats SET inbox_started_at={started},inbox_started_day=julianday({started})")
        db.execute("INSERT INTO inbox_counts SELECT brand,COALESCE(agent_id,''),status,COUNT(*) "
                   "FROM chats GROUP BY brand,COALESCE(agent_id,''),status")
        db.execute("INSERT INTO inbox_clock VALUES (1,0)")
    for statement in INDEXES:
        db.execute(statement)
    for statement in sqlite_triggers().values():
        db.execute(statement)


def install_postgres(db) -> None:
    """Install equivalent triggers after import/backfill, using the migration owner's connection."""
    db.exec_driver_sql("""
        CREATE OR REPLACE FUNCTION history_tick() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE inbox_clock SET generation=generation+1 WHERE id=1;
            RETURN NULL;
        END $$;
        CREATE OR REPLACE FUNCTION history_chat() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='DELETE' OR (TG_OP='UPDATE' AND
               (OLD.brand,OLD.agent_id,OLD.status) IS DISTINCT FROM (NEW.brand,NEW.agent_id,NEW.status)) THEN
                UPDATE inbox_counts SET amount=amount-1
                WHERE brand=OLD.brand AND agent_id=COALESCE(OLD.agent_id,'') AND status=OLD.status;
                DELETE FROM inbox_counts WHERE amount=0;
            END IF;
            IF TG_OP='INSERT' OR (TG_OP='UPDATE' AND
               (OLD.brand,OLD.agent_id,OLD.status) IS DISTINCT FROM (NEW.brand,NEW.agent_id,NEW.status)) THEN
                INSERT INTO inbox_counts VALUES(NEW.brand,COALESCE(NEW.agent_id,''),NEW.status,1)
                ON CONFLICT(brand,agent_id,status) DO UPDATE SET amount=inbox_counts.amount+1;
            END IF;
            UPDATE inbox_clock SET generation=generation+1 WHERE id=1;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF;
            NEW.inbox_started_at=COALESCE((SELECT created_at FROM threads WHERE id=NEW.current_thread_id),NEW.created_at);
            NEW.inbox_started_day=julianday(NEW.inbox_started_at);
            RETURN NEW;
        END $$;
        CREATE OR REPLACE FUNCTION history_thread() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        DECLARE identifier TEXT;
        BEGIN
            IF TG_OP='DELETE' THEN identifier=OLD.id; ELSE identifier=NEW.id; END IF;
            UPDATE chats SET
                inbox_started_at=COALESCE((SELECT created_at FROM threads WHERE id=identifier),chats.created_at),
                inbox_started_day=julianday(COALESCE((SELECT created_at FROM threads WHERE id=identifier),chats.created_at))
            WHERE current_thread_id=identifier;
            UPDATE inbox_clock SET generation=generation+1 WHERE id=1;
            RETURN NULL;
        END $$;
    """)
    db.exec_driver_sql(
        f"CREATE TRIGGER history_chats BEFORE INSERT OR DELETE OR UPDATE OF {CHAT_FIELDS} ON chats "
        "FOR EACH ROW EXECUTE FUNCTION history_chat()")
    db.exec_driver_sql(
        "CREATE TRIGGER history_threads AFTER INSERT OR UPDATE OR DELETE ON threads "
        "FOR EACH ROW EXECUTE FUNCTION history_thread()")
    for table, events in RELATED.items():
        for event in events:
            name = f"history_{table}_{event.split()[0].lower()}"
            db.exec_driver_sql(
                f"CREATE TRIGGER {name} AFTER {event} ON {table} FOR EACH ROW EXECUTE FUNCTION history_tick()")
    for statement in INDEXES:
        if " ON events(thread_id)" in statement:
            statement = statement.replace(" ON events(thread_id)", " ON events(thread_id,rowid)")
        db.exec_driver_sql(statement)
    db.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
    for name, table, expression in (
        ("inbox_search_chats", "chats", "lower(customer_name || ' ' || login_id || ' ' || id || ' ' || category)"),
        ("inbox_search_events", "events", "lower(content)"),
        ("inbox_search_tags", "thread_tags", "tag"),
    ):
        db.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin (({expression}) public.gin_trgm_ops)")


def upgrade_postgres(db) -> bool:
    """Atomic additive upgrade; caller supplies a migration-owner transaction."""
    from postgres_migration import sqlite_schema
    from sqlalchemy import text

    db.exec_driver_sql("SET LOCAL lock_timeout='2s'")
    db.exec_driver_sql("SET LOCAL statement_timeout='30s'")
    db.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITE_LOCK})")
    if db.exec_driver_sql("SELECT to_regclass('inbox_clock')").scalar_one() is not None:
        raise ValueError("Indeks histori sudah terpasang; tidak menjalankan ulang atau menimpa state.")
    metadata = db.exec_driver_sql("SELECT schema_json FROM chat_ha_schema WHERE id=1 AND version=1").scalar_one()
    schema = json.loads(metadata)
    with closing(sqlite3.connect(":memory:")) as sqlite:
        sqlite.row_factory = sqlite3.Row
        sqlite.create_function("ascii_lower", 1, ascii_lower, deterministic=True)
        for definition in schema["tables"]:
            sqlite.execute(definition["sql"])
        for category in ("indexes", "views", "triggers"):
            for statement in schema[category]:
                sqlite.execute(statement)
        prepare_sqlite(sqlite)
        exported = sqlite_schema(sqlite)
    owner = db.exec_driver_sql("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='chats'::regclass").scalar_one()
    grants = db.exec_driver_sql(
        "SELECT CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END,"
        "x.privilege_type,x.is_grantable FROM pg_class c,"
        "LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) x "
        "WHERE c.oid='chats'::regclass").fetchall()
    db.exec_driver_sql(
        "LOCK TABLE chats,threads,events,thread_tags,chat_reads,agent_groups,agents,chat_groups "
        "IN SHARE ROW EXCLUSIVE MODE")
    db.exec_driver_sql("ALTER TABLE chats ADD COLUMN inbox_started_at TEXT NOT NULL DEFAULT ''")
    db.exec_driver_sql("ALTER TABLE chats ADD COLUMN inbox_started_day DOUBLE PRECISION")
    for statement in TABLES:
        db.exec_driver_sql(statement)
    db.exec_driver_sql(
        "UPDATE chats SET inbox_started_at=COALESCE((SELECT created_at FROM threads "
        "WHERE id=chats.current_thread_id),created_at)")
    db.exec_driver_sql("UPDATE chats SET inbox_started_day=julianday(inbox_started_at)")
    db.exec_driver_sql(
        "INSERT INTO inbox_counts SELECT brand,COALESCE(agent_id,''),status,COUNT(*) "
        "FROM chats GROUP BY brand,COALESCE(agent_id,''),status")
    db.exec_driver_sql("INSERT INTO inbox_clock VALUES(1,0)")
    install_postgres(db)
    for table in ("inbox_clock", "inbox_counts"):
        db.exec_driver_sql(f"ALTER TABLE {table} OWNER TO {quote_identifier(owner)}")
        for role, privilege, grantable in grants:
            if privilege not in {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"}:
                raise ValueError("Hak tabel sumber tidak dikenal; migrasi dibatalkan.")
            grantee = "PUBLIC" if role == "PUBLIC" else quote_identifier(role)
            suffix = " WITH GRANT OPTION" if grantable else ""
            db.exec_driver_sql(f"GRANT {privilege} ON {table} TO {grantee}{suffix}")
    db.execute(text("UPDATE chat_ha_schema SET schema_json=:schema WHERE id=1"),
               {"schema": json.dumps(exported, ensure_ascii=False)})
    return True
