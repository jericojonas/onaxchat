import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from widget_forms import embed_origins as normalize_embed_origins, form_fields as normalize_form_fields
from database import INTEGRITY_ERRORS, SQLiteConnection, ascii_lower, connect_postgres
from chat_ids import prepare_schema
from chat_timeouts import SCHEMA as CHAT_TIMEOUTS_SCHEMA
from employee_hybrid import SCHEMA as EMPLOYEE_HYBRID_SCHEMA
import group_archive
from general_scope import GENERAL, prepare_schema as prepare_general
from history_index import prepare_sqlite as prepare_history
from tags import prepare_schema as prepare_tags
from worker_state import (
    MACHINE_LEASE_SCHEMA, MACHINE_CONTROL_SCHEMA, MACHINE_CONTROL_POLICY_SCHEMA,
    WORKER_JOURNAL_INDEX, WORKER_JOURNAL_SCHEMA, WORKER_STATE_SCHEMA, shared_control_enabled, worker_enabled,
)


LEGACY_GROUP_IDS = {"group-a", "group-b", "group-c"}
HEARTBEAT_WRITE_SECONDS = 10
DEFAULT_CATEGORIES = ("Pertanyaan umum", "Bantuan produk/layanan", "Dukungan teknis", "Lainnya")
DEFAULT_GROUPS = (
    ("group-a", "Group A"), ("group-b", "Group B"),
    ("group-c", "Group C"), ("general", "General"), ("cs", "CS"),
)
GROUP_LOGO_TABLE_SQLITE = (
    "CREATE TABLE IF NOT EXISTS chat_group_logos ("
    "group_id TEXT PRIMARY KEY REFERENCES chat_groups(id) ON DELETE CASCADE, "
    "mime TEXT NOT NULL, data BLOB NOT NULL, version INTEGER NOT NULL DEFAULT 1)"
)


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()


def photo_mime(data):
    if not isinstance(data, bytes) or len(data) > 5 * 1024 * 1024:
        raise ValueError("Foto tidak valid atau lebih dari 5 MB.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Foto harus PNG, JPEG, atau WebP.")


class LoginLimited(ValueError):
    pass


class Store:
    def __init__(self, path, *, postgres_config: Path | None = None, knowledge_enabled: bool = False,
                 knowledge_document_enabled: bool = False, ai_settings_enabled: bool = False,
                 multi_ai_enabled: bool = False, ai_vault_enabled: bool = False, bounded_writes: bool = False):
        self.path = Path(path)
        self.postgres_config = Path(postgres_config) if postgres_config is not None else None
        self.bounded_writes = bounded_writes
        self.knowledge_enabled = knowledge_enabled
        self.knowledge_document_enabled = knowledge_document_enabled
        if self.postgres_config is not None:
            with self.connect() as db:
                version = db.execute("SELECT version FROM chat_ha_schema WHERE id=1").fetchone()
                if version is None or version[0] != 1:
                    raise ValueError("Database PostgreSQL belum melewati migrasi dan verifikasi schema versi 1.")
                if db.execute("SELECT short_ids FROM chat_id_policy WHERE id=1").fetchone() is None:
                    raise ValueError("Database PostgreSQL belum disiapkan untuk kontrak Chat/Thread ID.")
                db.execute("SELECT tag FROM tag_catalog LIMIT 0")
                db.execute("SELECT remind FROM tag_policy LIMIT 0")
                db.execute("SELECT tag FROM general_tag_catalog LIMIT 0")
                db.execute("SELECT remind FROM general_tag_policy LIMIT 0")
                db.execute("SELECT shortcut FROM general_canned_responses LIMIT 0")
                if db.execute("SELECT generation FROM inbox_clock WHERE id=1").fetchone() is None:
                    raise ValueError("Database PostgreSQL belum disiapkan untuk indeks histori.")
                db.execute("SELECT inbox_started_at,inbox_started_day FROM chats LIMIT 0")
                db.execute("SELECT amount FROM inbox_counts LIMIT 0")
                if self.knowledge_enabled:
                    db.execute("SELECT family,owner_id,revision,content FROM employee_knowledge_settings LIMIT 0")
                    db.execute("SELECT id,status FROM employee_knowledge_proposals LIMIT 0")
                if self.knowledge_document_enabled:
                    db.execute("SELECT revision,content FROM employee_knowledge_document LIMIT 0")
                    db.execute("SELECT id,status FROM employee_knowledge_document_proposals LIMIT 0")
                    db.execute("SELECT proposal_id,content FROM employee_knowledge_document_bases LIMIT 0")
                if ai_settings_enabled:
                    db.execute("SELECT revision,ciphertext FROM employee_ai_settings LIMIT 0")
                    db.execute("SELECT id,status,ciphertext,changes FROM employee_ai_proposals LIMIT 0")
                if ai_vault_enabled:
                    db.execute("SELECT id,kind,ciphertext FROM employee_ai_vault LIMIT 0")
                if multi_ai_enabled:
                    db.execute("SELECT revision,agents_json FROM employee_ai_roster LIMIT 0")
                    db.execute("SELECT id,status,agents_json FROM employee_ai_roster_proposals LIMIT 0")
                    db.execute("SELECT agent_id,revision,ciphertext FROM employee_ai_agent_settings LIMIT 0")
                    db.execute("SELECT id,agent_id,status,ciphertext,changes,account_json "
                               "FROM employee_ai_agent_proposals LIMIT 0")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE NOT NULL,
                    salt BLOB NOT NULL, password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'agent', accepting INTEGER NOT NULL DEFAULT 0,
                    chat_limit INTEGER NOT NULL DEFAULT 20,
                    last_assigned_at REAL NOT NULL DEFAULT 0,
                    security_version INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(id),
                    expires REAL NOT NULL, last_seen REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY, customer_token_hash TEXT NOT NULL,
                    brand TEXT NOT NULL, customer_name TEXT NOT NULL, login_id TEXT NOT NULL,
                    category TEXT NOT NULL, status TEXT NOT NULL, agent_id TEXT REFERENCES agents(id),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS customers (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    sequence INTEGER NOT NULL, created_at TEXT NOT NULL, closed_at TEXT,
                    customer_name TEXT NOT NULL, login_id TEXT NOT NULL, category TEXT NOT NULL,
                    agent_id TEXT REFERENCES agents(id), legacy INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(chat_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS thread_starts (
                    source_chat_id TEXT NOT NULL REFERENCES chats(id), request_id TEXT NOT NULL,
                    source_thread_id TEXT NOT NULL REFERENCES threads(id),
                    fingerprint TEXT NOT NULL, chat_id TEXT NOT NULL REFERENCES chats(id),
                    thread_id TEXT NOT NULL REFERENCES threads(id),
                    PRIMARY KEY(source_chat_id, request_id), UNIQUE(source_chat_id, source_thread_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    author TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL,
                    private INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS files (
                    event_id TEXT PRIMARY KEY REFERENCES events(id),
                    mime TEXT NOT NULL, data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_visits (
                    chat_id TEXT PRIMARY KEY REFERENCES chats(id),
                    ip TEXT NOT NULL, ip_scope TEXT NOT NULL, user_agent TEXT,
                    page_url TEXT, referrer TEXT,
                    first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_chat ON events(chat_id, created_at);
                CREATE TABLE IF NOT EXISTS login_attempts (
                    address TEXT NOT NULL, name TEXT NOT NULL, attempted_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS requests (
                    chat_id TEXT NOT NULL REFERENCES chats(id), principal TEXT NOT NULL,
                    request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    event_id TEXT NOT NULL REFERENCES events(id),
                    PRIMARY KEY (chat_id, principal, request_id)
                );
            """)
            db.begin_write()
            db.execute(MACHINE_LEASE_SCHEMA)
            db.execute("INSERT INTO machine_lease_policy(id,seconds) VALUES (1,60) ON CONFLICT(id) DO NOTHING")
            db.execute(MACHINE_CONTROL_POLICY_SCHEMA)
            db.execute("INSERT INTO machine_control_policy(id,enabled) VALUES (1,0) ON CONFLICT(id) DO NOTHING")
            db.execute(MACHINE_CONTROL_SCHEMA)
            db.execute(WORKER_STATE_SCHEMA)
            db.execute(WORKER_JOURNAL_SCHEMA)
            db.execute(WORKER_JOURNAL_INDEX)
            db.execute("CREATE TABLE IF NOT EXISTS chat_groups (id TEXT PRIMARY KEY, "
                       "name TEXT NOT NULL UNIQUE COLLATE NOCASE)")
            db.execute(GROUP_LOGO_TABLE_SQLITE)
            if self.knowledge_enabled:
                from knowledge_base import KNOWLEDGE_PROPOSALS_SCHEMA, KNOWLEDGE_SETTINGS_SCHEMA
                db.execute(KNOWLEDGE_SETTINGS_SCHEMA)
                db.execute(KNOWLEDGE_PROPOSALS_SCHEMA)
            if self.knowledge_document_enabled:
                from knowledge_base import DOCUMENT_BASES_SCHEMA, DOCUMENT_PROPOSALS_SCHEMA, DOCUMENT_SETTINGS_SCHEMA
                db.execute(DOCUMENT_SETTINGS_SCHEMA)
                db.execute(DOCUMENT_PROPOSALS_SCHEMA)
                db.execute(DOCUMENT_BASES_SCHEMA)
            if ai_settings_enabled:
                from ai_settings import PROPOSALS_SCHEMA, SETTINGS_SCHEMA
                db.execute(SETTINGS_SCHEMA)
                db.execute(PROPOSALS_SCHEMA)
            if ai_vault_enabled:
                from ai_vault import SCHEMA
                db.execute(SCHEMA)
            if multi_ai_enabled:
                from ai_agent_settings import PROPOSALS_SCHEMA as AGENT_PROPOSALS, SETTINGS_SCHEMA as AGENT_SETTINGS
                from ai_roster import PROPOSALS_SCHEMA as ROSTER_PROPOSALS, ROSTER_SCHEMA
                for schema in (ROSTER_SCHEMA, ROSTER_PROPOSALS, AGENT_SETTINGS, AGENT_PROPOSALS):
                    db.execute(schema)
            db.execute(
                "CREATE TABLE IF NOT EXISTS machine_tokens ("
                "id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, "
                "agent_id TEXT NOT NULL REFERENCES agents(id), label TEXT NOT NULL, "
                "scope TEXT NOT NULL CHECK(scope='chats:read'), created_at REAL NOT NULL, "
                "expires_at REAL NOT NULL, revoked_at REAL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS machine_token_groups ("
                "token_id TEXT NOT NULL REFERENCES machine_tokens(id) ON DELETE CASCADE, "
                "group_id TEXT NOT NULL REFERENCES chat_groups(id), PRIMARY KEY(token_id,group_id))"
            )
            old_scopes = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='machine_token_scopes'").fetchone()
            if old_scopes and "employee:run" not in old_scopes["sql"]:
                db.execute("DROP VIEW IF EXISTS machine_presence_grants")
                db.execute("ALTER TABLE machine_token_scopes RENAME TO machine_token_scopes_old")
            db.execute(
                "CREATE TABLE IF NOT EXISTS machine_token_scopes ("
                "token_id TEXT NOT NULL REFERENCES machine_tokens(id) ON DELETE CASCADE, "
                "scope TEXT NOT NULL CHECK(scope IN ('messages:send','chats:handoff','presence:write','employee:run')), "
                "PRIMARY KEY(token_id,scope))"
            )
            if old_scopes and "employee:run" not in old_scopes["sql"]:
                db.execute("INSERT INTO machine_token_scopes SELECT * FROM machine_token_scopes_old")
                db.execute("DROP TABLE machine_token_scopes_old")
            db.execute(
                "CREATE TABLE IF NOT EXISTS machine_presence ("
                "agent_id TEXT PRIMARY KEY REFERENCES agents(id), "
                "token_id TEXT NOT NULL REFERENCES machine_tokens(id), worker_id TEXT NOT NULL, "
                "last_seen REAL NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS machine_turns ("
                "thread_id TEXT PRIMARY KEY REFERENCES threads(id), "
                "agent_id TEXT NOT NULL REFERENCES agents(id), "
                "source_event_id TEXT NOT NULL REFERENCES events(id), "
                "next_review_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS widgets (id TEXT PRIMARY KEY, title TEXT NOT NULL, "
                "greeting TEXT NOT NULL, group_id TEXT NOT NULL REFERENCES chat_groups(id), "
                "select_group INTEGER NOT NULL, categories TEXT NOT NULL, category_required INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS widget_groups (widget_id TEXT NOT NULL REFERENCES widgets(id), "
                "group_id TEXT NOT NULL REFERENCES chat_groups(id), PRIMARY KEY (widget_id, group_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS canned_responses ("
                "group_id TEXT NOT NULL REFERENCES chat_groups(id), shortcut TEXT NOT NULL, "
                "text TEXT NOT NULL, PRIMARY KEY (group_id, shortcut))"
            )
            for statement in (
                """CREATE TABLE IF NOT EXISTS chat_typing (
                    thread_id TEXT NOT NULL REFERENCES threads(id), actor_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL REFERENCES chats(id), role TEXT NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY(thread_id, actor_id)
                )""",
                """CREATE TABLE IF NOT EXISTS chat_reads (
                    thread_id TEXT NOT NULL REFERENCES threads(id), actor_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL REFERENCES chats(id), role TEXT NOT NULL,
                    event_id TEXT NOT NULL REFERENCES events(id), PRIMARY KEY(thread_id, actor_id)
                )""",
                """CREATE TABLE IF NOT EXISTS chat_reactions (
                    event_id TEXT NOT NULL REFERENCES events(id), actor_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL REFERENCES chats(id), emoji TEXT NOT NULL,
                    PRIMARY KEY(event_id, actor_id, emoji)
                )""",
                """CREATE TABLE IF NOT EXISTS chat_revisions (
                    chat_id TEXT PRIMARY KEY REFERENCES chats(id), revision INTEGER NOT NULL DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS widget_options (
                    widget_id TEXT PRIMARY KEY REFERENCES widgets(id), form_fields TEXT NOT NULL DEFAULT '[]',
                    embed_origins TEXT NOT NULL DEFAULT '[]'
                )""",
                """CREATE TABLE IF NOT EXISTS thread_tags (
                    thread_id TEXT NOT NULL REFERENCES threads(id), chat_id TEXT NOT NULL REFERENCES chats(id),
                    tag TEXT NOT NULL, PRIMARY KEY(thread_id,tag)
                )""",
                """CREATE TABLE IF NOT EXISTS whispers (
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    thread_id TEXT NOT NULL REFERENCES threads(id), sender_id TEXT NOT NULL REFERENCES agents(id),
                    recipient_id TEXT NOT NULL REFERENCES agents(id), text TEXT NOT NULL, created_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS private_canned (
                    agent_id TEXT NOT NULL REFERENCES agents(id), group_id TEXT NOT NULL REFERENCES chat_groups(id),
                    shortcut TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(agent_id,group_id,shortcut)
                )""",
                """CREATE TABLE IF NOT EXISTS website_visitors (
                    id TEXT PRIMARY KEY, widget_id TEXT NOT NULL REFERENCES widgets(id),
                    token_hash TEXT NOT NULL, ip TEXT NOT NULL, user_agent TEXT, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
                    chat_id TEXT REFERENCES chats(id), invitation TEXT, invited_by TEXT REFERENCES agents(id),
                    invited_at REAL
                )""",
                """CREATE TABLE IF NOT EXISTS website_pages (
                    id INTEGER PRIMARY KEY, visitor_id TEXT NOT NULL REFERENCES website_visitors(id) ON DELETE CASCADE,
                    url TEXT NOT NULL, visited_at REAL NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS website_pages_visitor ON website_pages(visitor_id,id)",
                "CREATE INDEX IF NOT EXISTS website_visitors_recent ON website_visitors(last_seen)",
                """CREATE TABLE IF NOT EXISTS routing_history (
                    id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    thread_id TEXT NOT NULL REFERENCES threads(id), agent_id TEXT REFERENCES agents(id),
                    status TEXT NOT NULL, occurred_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS agent_status_history (
                    id INTEGER PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(id),
                    online INTEGER NOT NULL, accepting INTEGER NOT NULL, occurred_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS thread_report_context (
                    thread_id TEXT PRIMARY KEY REFERENCES threads(id), widget_id TEXT,
                    group_id TEXT NOT NULL, available INTEGER NOT NULL, form_definition TEXT NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS agent_status_history_agent ON agent_status_history(agent_id,id)",
                CHAT_TIMEOUTS_SCHEMA,
                EMPLOYEE_HYBRID_SCHEMA,
                group_archive.SCHEMA,
            ):
                db.execute(statement)
            status_columns = {row["name"] for row in db.execute("PRAGMA table_info(agent_status_history)")}
            widget_columns = {row["name"] for row in db.execute("PRAGMA table_info(widget_options)")}
            if "welcome_message" not in widget_columns:
                db.execute("ALTER TABLE widget_options ADD COLUMN welcome_message TEXT NOT NULL DEFAULT ''")
            for column in ("group_ids", "ready_groups", "observed_until"):
                if column not in status_columns:
                    db.execute(f"ALTER TABLE agent_status_history ADD COLUMN {column} TEXT")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(chat_typing)")}
            if "text" not in columns:
                db.execute("ALTER TABLE chat_typing ADD COLUMN text TEXT NOT NULL DEFAULT ''")
            for table, operations in (
                ("events", ("INSERT",)),
                ("chat_typing", ("INSERT", "UPDATE", "DELETE")),
                ("chat_reads", ("INSERT", "UPDATE")),
                ("chat_reactions", ("INSERT", "DELETE")),
                ("thread_tags", ("INSERT", "DELETE")),
                ("whispers", ("INSERT",)),
            ):
                for operation in operations:
                    row = "OLD" if operation == "DELETE" else "NEW"
                    db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS signal_{table}_{operation.lower()} "
                        f"AFTER {operation} ON {table} BEGIN "
                        f"INSERT INTO chat_revisions VALUES ({row}.chat_id,1) "
                        "ON CONFLICT(chat_id) DO UPDATE SET revision=revision+1; END"
                    )
            if db.execute("SELECT 1 FROM widgets LIMIT 1").fetchone() is None:
                db.executemany("INSERT OR IGNORE INTO chat_groups VALUES (?, ?)", DEFAULT_GROUPS)
                for group_id, name in DEFAULT_GROUPS:
                    if group_id == "cs":
                        continue
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO widgets VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (group_id, name.removesuffix(" Group"), "Selamat datang. Ada yang bisa kami bantu?",
                         group_id, group_id == "general", json.dumps(DEFAULT_CATEGORIES), group_id != "general"),
                    )
                    if group_id == "general" and inserted.rowcount:
                        db.execute("INSERT INTO widget_groups VALUES ('general', 'cs')")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
            if "last_seen" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN last_seen REAL NOT NULL DEFAULT 0")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(events)")}
            if "sender_role" not in columns:
                db.execute("ALTER TABLE events ADD COLUMN sender_role TEXT NOT NULL DEFAULT 'legacy'")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(agents)")}
            legacy_agents = "role" not in columns
            for name, definition in (
                ("role", "TEXT NOT NULL DEFAULT 'agent'"),
                ("accepting", "INTEGER NOT NULL DEFAULT 0"),
                ("chat_limit", "INTEGER NOT NULL DEFAULT 20"),
                ("last_assigned_at", "REAL NOT NULL DEFAULT 0"),
                ("security_version", "INTEGER NOT NULL DEFAULT 0"),
                ("ai_identity", "INTEGER NOT NULL DEFAULT 0"),
                ("display_name", "TEXT NOT NULL DEFAULT ''"),
                ("photo_version", "INTEGER NOT NULL DEFAULT 0"),
                ("suspended", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE agents ADD COLUMN {name} {definition}")
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_groups (
                    agent_id TEXT NOT NULL REFERENCES agents(id), brand TEXT NOT NULL,
                    PRIMARY KEY (agent_id, brand)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_photos (
                    agent_id TEXT PRIMARY KEY REFERENCES agents(id),
                    mime TEXT NOT NULL, data BLOB NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_roster_sources (
                    source_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL UNIQUE REFERENCES agents(id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS response_timeouts (
                    chat_id TEXT NOT NULL REFERENCES chats(id),
                    agent_id TEXT NOT NULL REFERENCES agents(id),
                    retry_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, agent_id)
                )
            """)
            if "retry_at" not in {row["name"] for row in db.execute("PRAGMA table_info(response_timeouts)")}:
                db.execute("ALTER TABLE response_timeouts ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
            db.execute("""
                CREATE TABLE IF NOT EXISTS handoff_waits (
                    thread_id TEXT PRIMARY KEY REFERENCES threads(id),
                    agent_id TEXT NOT NULL REFERENCES agents(id),
                    event_id TEXT NOT NULL REFERENCES events(id)
                )
            """)
            if legacy_agents:
                for brand in sorted(LEGACY_GROUP_IDS):
                    db.execute("INSERT INTO agent_groups SELECT id, ? FROM agents", (brand,))
            columns = {row["name"] for row in db.execute("PRAGMA table_info(chats)")}
            if "routing_humans_only" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN routing_humans_only INTEGER NOT NULL DEFAULT 0")
            if "widget_id" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN widget_id TEXT REFERENCES widgets(id)")
            if "last_message_at" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN last_message_at REAL NOT NULL DEFAULT 0")
                db.execute("""
                    UPDATE chats SET last_message_at=CAST(strftime('%s', COALESCE(
                        (SELECT MAX(created_at) FROM events WHERE chat_id=chats.id
                         AND kind IN ('message', 'file') AND private=0), created_at
                    )) AS REAL)
                """)
            if "assigned_at" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN assigned_at REAL")
            if "first_response_at" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN first_response_at REAL")
                # Legacy events have no sender role; do not time out an already handled chat.
                db.execute("UPDATE chats SET assigned_at=?, first_response_at=? WHERE agent_id IS NOT NULL",
                           (time.time(), time.time()))
            for name, definition in (
                ("customer_id", "TEXT REFERENCES customers(id)"),
                ("current_thread_id", "TEXT REFERENCES threads(id)"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE chats ADD COLUMN {name} {definition}")
            for chat in db.execute("SELECT * FROM chats WHERE current_thread_id IS NULL").fetchall():
                customer_id, thread_id = str(uuid.uuid4()), str(uuid.uuid4())
                scope = f"widget:{chat['widget_id']}" if chat["widget_id"] else f"group:{chat['brand']}"
                db.execute("INSERT INTO customers VALUES (?,?,?,?)",
                           (customer_id, scope, chat["customer_token_hash"], chat["created_at"]))
                db.execute(
                    "INSERT INTO threads (id,chat_id,sequence,created_at,closed_at,customer_name,login_id,"
                    "category,agent_id,legacy) VALUES (?,?,1,?,?,?,?,?,?,1)",
                    (thread_id, chat["id"], chat["created_at"],
                     chat["updated_at"] if chat["status"] == "closed" else None,
                     chat["customer_name"], chat["login_id"], chat["category"], chat["agent_id"]),
                )
                db.execute("UPDATE chats SET customer_id=?,current_thread_id=? WHERE id=?",
                           (customer_id, thread_id, chat["id"]))
            event_columns = {row["name"] for row in db.execute("PRAGMA table_info(events)")}
            if "thread_id" not in event_columns:
                db.execute("ALTER TABLE events ADD COLUMN thread_id TEXT REFERENCES threads(id)")
                db.execute("UPDATE events SET thread_id=(SELECT current_thread_id FROM chats WHERE id=chat_id)")
            if "author_id" not in event_columns:
                db.execute("ALTER TABLE events ADD COLUMN author_id TEXT")
                db.execute("UPDATE events SET author_id=(SELECT customer_id FROM chats WHERE id=chat_id) "
                           "WHERE sender_role='customer'")
            if "thread_id" not in {row["name"] for row in db.execute("PRAGMA table_info(requests)")}:
                db.execute(
                    "CREATE TABLE requests_threaded (chat_id TEXT NOT NULL REFERENCES chats(id), "
                    "thread_id TEXT NOT NULL REFERENCES threads(id), principal TEXT NOT NULL, "
                    "request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, event_id TEXT NOT NULL REFERENCES events(id), "
                    "PRIMARY KEY(chat_id,thread_id,principal,request_id))"
                )
                db.execute("INSERT INTO requests_threaded SELECT r.chat_id,e.thread_id,r.principal,"
                           "r.request_id,r.fingerprint,r.event_id FROM requests r JOIN events e ON e.id=r.event_id")
                db.execute("DROP TABLE requests")
                db.execute("ALTER TABLE requests_threaded RENAME TO requests")
            if "thread_id" not in {row["name"] for row in db.execute("PRAGMA table_info(chat_visits)")}:
                db.execute(
                    "CREATE TABLE visits_threaded (chat_id TEXT NOT NULL REFERENCES chats(id), "
                    "thread_id TEXT PRIMARY KEY REFERENCES threads(id), ip TEXT NOT NULL, ip_scope TEXT NOT NULL, "
                    "user_agent TEXT, page_url TEXT, referrer TEXT, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL)"
                )
                db.execute("INSERT INTO visits_threaded SELECT v.chat_id,c.current_thread_id,v.ip,v.ip_scope,"
                           "v.user_agent,v.page_url,v.referrer,v.first_seen_at,v.last_seen_at "
                           "FROM chat_visits v JOIN chats c ON c.id=v.chat_id")
                db.execute("DROP TABLE chat_visits")
                db.execute("ALTER TABLE visits_threaded RENAME TO chat_visits")
            if "ip_source" not in {row["name"] for row in db.execute("PRAGMA table_info(chat_visits)")}:
                db.execute("ALTER TABLE chat_visits ADD COLUMN ip_source TEXT NOT NULL DEFAULT 'connection'")
            db.execute("CREATE INDEX IF NOT EXISTS events_thread ON events(thread_id, created_at)")
            db.execute("CREATE INDEX IF NOT EXISTS chats_routing ON chats(status, created_at)")
            grants_view = (
                "SELECT p.*,t.expires_at,g.group_id FROM machine_presence p "
                "JOIN machine_tokens t ON t.id=p.token_id AND t.agent_id=p.agent_id "
                "JOIN agents a ON a.id=p.agent_id JOIN machine_token_groups g ON g.token_id=t.id "
                "WHERE t.revoked_at IS NULL AND (a.role='bot' OR a.ai_identity=1) "
                "AND EXISTS (SELECT 1 FROM machine_token_scopes s WHERE s.token_id=t.id AND s.scope='presence:write') "
                "AND NOT EXISTS (SELECT 1 FROM machine_token_groups x WHERE x.token_id=t.id "
                "AND NOT EXISTS (SELECT 1 FROM agent_groups ag WHERE ag.agent_id=a.id AND ag.brand=x.group_id))"
            )
            existing_view = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='view' AND name='machine_presence_grants'").fetchone()
            if existing_view and existing_view["sql"] != f"CREATE VIEW machine_presence_grants AS {grants_view}":
                # Definisi lama (mis. hanya a.role='bot') tidak diganti oleh IF NOT EXISTS; perlu dibuat ulang eksplisit.
                db.execute("DROP VIEW machine_presence_grants")
                existing_view = None
            if not existing_view:
                db.execute(f"CREATE VIEW machine_presence_grants AS {grants_view}")
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS signal_chat_state
                AFTER UPDATE OF status,agent_id,current_thread_id ON chats
                BEGIN INSERT INTO chat_revisions VALUES (NEW.id,1)
                ON CONFLICT(chat_id) DO UPDATE SET revision=revision+1; END
            """)
            db.execute(
                "CREATE TRIGGER IF NOT EXISTS log_routing_change AFTER UPDATE OF status,agent_id ON chats "
                "WHEN NEW.status!=OLD.status OR NEW.agent_id IS NOT OLD.agent_id BEGIN "
                "INSERT INTO routing_history(chat_id,thread_id,agent_id,status,occurred_at) "
                "SELECT NEW.id,NEW.current_thread_id,NEW.agent_id,NEW.status,"
                "strftime('%Y-%m-%dT%H:%M:%f+00:00','now') WHERE NEW.current_thread_id IS NOT NULL; END"
            )
            prepare_schema(db)
            prepare_general(db)
            prepare_tags(db)
            prepare_history(db)
        mode = 0o600
        if (hasattr(os, "listxattr") and
                "system.posix_acl_access" in os.listxattr(self.path)):
            # Keep the explicitly granted Sheet reader; chmod 0600 masks its ACL.
            mode |= self.path.stat().st_mode & 0o040
        os.chmod(self.path, mode)

    @contextmanager
    def connect(self):
        if self.postgres_config is not None:
            db = (connect_postgres(self.postgres_config, bounded_writes=True) if self.bounded_writes
                  else connect_postgres(self.postgres_config))
        else:
            db = sqlite3.connect(self.path, timeout=10, factory=SQLiteConnection)
            db.row_factory = sqlite3.Row
            db.create_function("ascii_lower", 1, ascii_lower, deterministic=True)
            db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def validate_policy(role, groups, chat_limit):
        if role not in {"agent", "admin", "bot"}:
            raise ValueError("Role tidak dikenal.")
        if not 1 <= chat_limit <= 100:
            raise ValueError("Kapasitas chat harus 1-100.")
        if role != "admin" and not groups:
            raise ValueError("Agen harus ditugaskan ke minimal satu grup.")

    @staticmethod
    def validate_groups(db, groups):
        known = {row["id"] for row in db.execute(
            f"SELECT id FROM chat_groups g WHERE {group_archive.active_clause(db, 'g.id')}")}
        if not set(groups) <= known:
            raise ValueError("Grup tidak ditemukan; buat grup terlebih dahulu.")

    def groups(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT g.id,g.name,COALESCE(l.version,0) AS logo_version,"
                "CASE WHEN l.group_id IS NULL THEN 0 ELSE 1 END AS has_custom_logo "
                "FROM chat_groups g LEFT JOIN chat_group_logos l ON l.group_id=g.id "
                f"WHERE {group_archive.active_clause(db, 'g.id')} "
                "ORDER BY ascii_lower(g.name),g.id")]

    def group_logo(self, group_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT mime,data,version FROM chat_group_logos WHERE group_id=?", (group_id,)).fetchone()
            return {**dict(row), "data": bytes(row["data"])} if row else None

    def save_group_logo(self, group_id, data):
        mime = photo_mime(data)
        with self.connect() as db:
            db.begin_write()
            if not group_archive.is_active(db, group_id):
                raise ValueError("Grup tidak ditemukan.")
            db.execute(
                "INSERT INTO chat_group_logos(group_id,mime,data) VALUES (?,?,?) "
                "ON CONFLICT(group_id) DO UPDATE SET mime=excluded.mime,data=excluded.data,"
                "version=chat_group_logos.version+1",
                (group_id, mime, data))

    def remove_group_logo(self, group_id):
        with self.connect() as db:
            db.begin_write()
            if not group_archive.is_active(db, group_id):
                raise ValueError("Grup tidak ditemukan.")
            db.execute("DELETE FROM chat_group_logos WHERE group_id=?", (group_id,))

    def canned_responses(self, group_id=None, *, include_general=False):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM (SELECT group_id,shortcut,text FROM canned_responses UNION ALL "
                f"SELECT '{GENERAL}' AS group_id,shortcut,text FROM general_canned_responses) items "
                "WHERE CAST(? AS TEXT) IS NULL OR group_id=? OR (group_id=? AND ?=1) "
                "ORDER BY CASE WHEN group_id=? THEN 1 ELSE 0 END,group_id,shortcut",
                (group_id, group_id, GENERAL, int(include_general), GENERAL))]

    def save_canned_response(self, group_id, shortcut, text):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", shortcut):
            raise ValueError("Shortcut harus 1-64 huruf kecil, angka, tanda - atau _, tanpa #.")
        text = text.strip()
        if not 1 <= len(text) <= 4000:
            raise ValueError("Isi template harus 1-4000 karakter.")
        with self.connect() as db:
            db.begin_write()
            if group_id == GENERAL:
                db.execute("INSERT INTO general_canned_responses VALUES (?,?) ON CONFLICT(shortcut) "
                           "DO UPDATE SET text=excluded.text", (shortcut, text))
                return
            self.validate_groups(db, [group_id])
            db.execute("INSERT INTO canned_responses VALUES (?,?,?) "
                       "ON CONFLICT(group_id,shortcut) DO UPDATE SET text=excluded.text",
                       (group_id, shortcut, text))

    def save_group(self, group_id, name):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", group_id):
            raise ValueError("ID grup harus 1-64 huruf kecil, angka, tanda - atau _.")
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise ValueError("Nama grup harus 1-80 karakter.")
        try:
            with self.connect() as db:
                db.begin_write()
                if db.execute("SELECT 1 FROM chat_groups WHERE id=?", (group_id,)).fetchone() and \
                        not group_archive.is_active(db, group_id):
                    raise ValueError("ID grup dipakai grup yang sudah dihapus; gunakan ID lain.")
                db.execute("INSERT INTO chat_groups VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET name=excluded.name",
                           (group_id, name))
        except INTEGRITY_ERRORS as exc:
            raise ValueError("Nama grup sudah digunakan.") from exc

    @staticmethod
    def _apply_group_members(db, group_id, members):
        """Set human memberships of one group; AI accounts keep their grants untouched."""
        if len(set(members)) != len(members):
            raise ValueError("Daftar anggota mengandung duplikat.")
        protected = group_archive.protected_agents(db)
        humans = {row["id"]: row for row in db.execute(
            "SELECT id,name,role,suspended FROM agents WHERE role IN ('agent','admin')") if row["id"] not in protected}
        current = {row[0] for row in db.execute("SELECT agent_id FROM agent_groups WHERE brand=?", (group_id,))}
        # Existing AI grants may be echoed back unchanged; they are never added or removed here.
        if any(member not in humans and member not in current & protected for member in members):
            raise ValueError("Anggota harus akun agen manusia yang terdaftar; akun AI diatur lewat pengaturan AI.")
        members = [member for member in members if member in humans]
        removed = (current - set(members)) & humans.keys()
        busy = [humans[agent_id]["name"] for agent_id in sorted(removed) if db.execute(
            "SELECT 1 FROM chats WHERE brand=? AND agent_id=? AND status IN ('active','inactive') LIMIT 1",
            (group_id, agent_id)).fetchone()]
        if busy:
            raise ValueError("Selesaikan atau transfer chat grup ini sebelum mengeluarkan: " + ", ".join(busy) + ".")
        for agent_id in sorted(removed):
            db.execute("DELETE FROM agent_groups WHERE agent_id=? AND brand=?", (agent_id, group_id))
        db.executemany("INSERT INTO agent_groups VALUES (?, ?)",
                       [(agent_id, group_id) for agent_id in sorted(set(members) - current)])
        Store._stop_accepting_without_groups(db, removed)

    @staticmethod
    def _stop_accepting_without_groups(db, agent_ids):
        for agent_id in sorted(agent_ids):
            if not db.execute("SELECT 1 FROM agent_groups WHERE agent_id=?", (agent_id,)).fetchone():
                db.execute("UPDATE agents SET accepting=0 WHERE id=? AND role<>'admin'", (agent_id,))

    def create_group(self, name, members):
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise ValueError("Nama grup harus 1-80 karakter.")
        if not members:
            raise ValueError("Pilih minimal satu anggota grup.")
        base = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:56] or "grup"
        try:
            with self.connect() as db:
                db.begin_write()
                taken = {row[0] for row in db.execute("SELECT id FROM chat_groups")}
                group_id = base if base not in taken and base != GENERAL else next(
                    f"{base}-{index}" for index in range(2, 10000) if f"{base}-{index}" not in taken)
                db.execute("INSERT INTO chat_groups VALUES (?, ?)", (group_id, name))
                self._apply_group_members(db, group_id, members)
        except INTEGRITY_ERRORS as exc:
            raise ValueError("Nama grup sudah digunakan.") from exc
        return group_id

    def update_group(self, group_id, name, members):
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise ValueError("Nama grup harus 1-80 karakter.")
        try:
            with self.connect() as db:
                db.begin_write()
                if not group_archive.is_active(db, group_id):
                    raise LookupError("Grup tidak ditemukan.")
                db.execute("UPDATE chat_groups SET name=? WHERE id=?", (name, group_id))
                self._apply_group_members(db, group_id, members)
        except INTEGRITY_ERRORS as exc:
            raise ValueError("Nama grup sudah digunakan.") from exc

    def archive_group(self, group_id, actor_id):
        with self.connect() as db:
            db.begin_write()
            if not group_archive.available(db):
                raise RuntimeError("Penghapusan grup belum diaktifkan pada database ini.")
            if not group_archive.is_active(db, group_id):
                raise LookupError("Grup tidak ditemukan.")
            reasons = group_archive.blockers(db, group_id)
            if reasons:
                raise ValueError("Grup belum dapat dihapus: " + "; ".join(reasons) + ".")
            members = {row[0] for row in db.execute("SELECT agent_id FROM agent_groups WHERE brand=?", (group_id,))}
            db.execute(f"INSERT INTO {group_archive.TABLE} VALUES (?,?,?)", (group_id, time.time(), actor_id))
            db.execute("DELETE FROM agent_groups WHERE brand=?", (group_id,))
            db.execute("DELETE FROM widget_groups WHERE group_id=?", (group_id,))
            db.execute("DELETE FROM canned_responses WHERE group_id=?", (group_id,))
            db.execute("DELETE FROM private_canned WHERE group_id=?", (group_id,))
            db.execute("UPDATE tag_catalog SET deleted=1 WHERE group_id=?", (group_id,))
            db.execute("DELETE FROM tag_policy WHERE group_id=?", (group_id,))
            self._stop_accepting_without_groups(db, members)

    def widget(self, widget_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT w.*, g.name AS group_name FROM widgets w JOIN chat_groups g ON g.id=w.group_id "
                f"WHERE w.id=? AND {group_archive.active_clause(db, 'w.group_id')}", (widget_id,),
            ).fetchone()
            if not row:
                return None
            groups = [dict(group) for group in db.execute(
                "SELECT g.id, g.name FROM widget_groups wg JOIN chat_groups g ON g.id=wg.group_id "
                "WHERE wg.widget_id=? ORDER BY ascii_lower(g.name), g.id", (widget_id,),
            )]
            extra = db.execute("SELECT * FROM widget_options WHERE widget_id=?", (widget_id,)).fetchone()
            return {**dict(row), "categories": json.loads(row["categories"]),
                    "form_fields": json.loads(extra["form_fields"]) if extra else [],
                    "embed_origins": json.loads(extra["embed_origins"]) if extra else [],
                    "welcome_message": extra["welcome_message"] if extra else "",
                    "select_group": bool(row["select_group"]), "category_required": bool(row["category_required"]),
                    "groups": groups, "allowed_groups": [group["id"] for group in groups]}

    def widgets(self):
        with self.connect() as db:
            ids = [row["id"] for row in db.execute(
                f"SELECT id FROM widgets w WHERE {group_archive.active_clause(db, 'w.group_id')} ORDER BY title, id")]
        return [widget for widget in map(self.widget, ids) if widget]

    def save_widget(self, widget_id, *, title, greeting, group_id, select_group,
                    allowed_groups, categories, category_required, form_fields=None, embed_origins=None,
                    welcome_message=None):
        extra_fields = normalize_form_fields(form_fields) if form_fields is not None else None
        extra_origins = normalize_embed_origins(embed_origins) if embed_origins is not None else None
        if welcome_message is not None:
            if not isinstance(welcome_message, str) or len(welcome_message.strip()) > 1000:
                raise ValueError("Welcome message harus berupa teks maksimal 1000 karakter.")
            welcome_message = welcome_message.strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", widget_id):
            raise ValueError("ID widget harus 1-64 huruf kecil, angka, tanda - atau _.")
        title, greeting = title.strip(), greeting.strip()
        categories = [value.strip() for value in categories]
        if not 1 <= len(title) <= 80 or not 1 <= len(greeting) <= 1000:
            raise ValueError("Judul dan teks pembuka wajib diisi (maksimal 80/1000 karakter).")
        if (len(categories) > 20 or len(set(categories)) != len(categories) or
                any(not 1 <= len(value) <= 80 for value in categories) or
                (category_required and not categories)):
            raise ValueError("Pilihan keperluan harus unik, 1-80 karakter, maksimal 20; wajib memiliki pilihan jika required.")
        if len(allowed_groups) > 100 or len(set(allowed_groups)) != len(allowed_groups):
            raise ValueError("Daftar grup tujuan harus unik, maksimal 100.")
        if select_group and not allowed_groups:
            raise ValueError("Mode pilihan grup memerlukan minimal satu grup tujuan.")
        if not select_group and allowed_groups:
            raise ValueError("Widget langsung tidak memakai daftar pilihan grup.")
        with self.connect() as db:
            db.begin_write()
            self.validate_groups(db, [group_id, *allowed_groups])
            db.execute(
                "INSERT INTO widgets VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "title=excluded.title, greeting=excluded.greeting, group_id=excluded.group_id, "
                "select_group=excluded.select_group, categories=excluded.categories, category_required=excluded.category_required",
                (widget_id, title, greeting, group_id, select_group, json.dumps(categories), category_required),
            )
            db.execute("DELETE FROM widget_groups WHERE widget_id=?", (widget_id,))
            db.executemany("INSERT INTO widget_groups VALUES (?, ?)",
                           [(widget_id, group) for group in allowed_groups])
            if extra_fields is not None or extra_origins is not None or welcome_message is not None:
                db.execute("INSERT INTO widget_options(widget_id) VALUES (?) ON CONFLICT DO NOTHING", (widget_id,))
                if extra_fields is not None:
                    db.execute("UPDATE widget_options SET form_fields=? WHERE widget_id=?",
                               (json.dumps(extra_fields), widget_id))
                if extra_origins is not None:
                    db.execute("UPDATE widget_options SET embed_origins=? WHERE widget_id=?",
                               (json.dumps(extra_origins), widget_id))
                if welcome_message is not None:
                    db.execute("UPDATE widget_options SET welcome_message=? WHERE widget_id=?",
                               (welcome_message, widget_id))

    def create_agent(self, name, password, *, role="agent", groups=(), chat_limit=20, actor_token=None):
        name = name.strip()
        if not 1 <= len(name) <= 80 or not 12 <= len(password) <= 256:
            raise ValueError("Nama wajib diisi; password harus 12-256 karakter.")
        self.validate_policy(role, groups, chat_limit)
        salt = secrets.token_bytes(16)
        try:
            with self.connect() as db:
                db.begin_write()
                if actor_token is not None:
                    self.admin_actor(db, actor_token)
                self.validate_groups(db, groups)
                agent_id = str(uuid.uuid4())
                db.execute("INSERT INTO agents (id, name, salt, password_hash, role, chat_limit) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (agent_id, name, salt, password_hash(password, salt), role, chat_limit))
                db.executemany("INSERT INTO agent_groups VALUES (?, ?)",
                               [(agent_id, brand) for brand in sorted(set(groups))])
        except INTEGRITY_ERRORS as exc:
            raise ValueError("Nama agen sudah digunakan.") from exc

    def import_roster(self, entries):
        if not entries:
            raise ValueError("Daftar agen kosong.")
        if len({item["source_id"] for item in entries}) != len(entries):
            raise ValueError("Identitas sumber duplikat.")
        prepared = []
        for item in entries:
            name, source_id, groups = item["name"].strip(), item["source_id"], item["groups"]
            if not 1 <= len(name) <= 80 or not re.fullmatch(r"[a-f0-9]{64}", source_id):
                raise ValueError("Nama atau identitas sumber tidak valid.")
            if not isinstance(groups, list) or len(set(groups)) != len(groups):
                raise ValueError("Grup harus berupa daftar unik.")
            self.validate_policy("agent", groups, 20)
            data = item["photo"]
            mime = photo_mime(data)
            salt = secrets.token_bytes(16)
            prepared.append((item, name, source_id, groups, mime, salt,
                             password_hash(secrets.token_urlsafe(32), salt)))
        with self.connect() as db:
            db.begin_write()
            for item, name, source_id, groups, mime, salt, hashed in prepared:
                self.validate_groups(db, groups)
                mapped = db.execute("SELECT agent_id FROM agent_roster_sources WHERE source_id=?",
                                    (source_id,)).fetchone()
                existing_id = item.get("existing_id")
                if mapped:
                    agent_id = mapped["agent_id"]
                    if existing_id and existing_id != agent_id:
                        raise ValueError("Identitas sumber sudah terkait dengan akun lain.")
                elif existing_id:
                    agent = db.execute("SELECT name,role FROM agents WHERE id=?", (existing_id,)).fetchone()
                    if not agent or agent["name"] != name or agent["role"] == "bot":
                        raise ValueError("Akun yang dicocokkan tidak sesuai.")
                    agent_id = existing_id
                    db.execute("INSERT INTO agent_roster_sources VALUES (?,?)", (source_id, agent_id))
                else:
                    if db.execute("SELECT 1 FROM agents WHERE ascii_lower(name)=ascii_lower(?)", (name,)).fetchone():
                        raise ValueError("Nama sudah digunakan; pencocokan eksplisit diperlukan.")
                    agent_id = str(uuid.uuid4())
                    db.execute("INSERT INTO agents (id,name,salt,password_hash,role,chat_limit) "
                               "VALUES (?,?,?,?, 'agent',20)", (agent_id, name, salt, hashed))
                    db.executemany("INSERT INTO agent_groups VALUES (?,?)",
                                   [(agent_id, group) for group in groups])
                    db.execute("INSERT INTO agent_roster_sources VALUES (?,?)", (source_id, agent_id))
                db.execute("INSERT INTO agent_photos VALUES (?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                           "mime=excluded.mime,data=excluded.data", (agent_id, mime, item["photo"]))
                db.execute("UPDATE agents SET photo_version=photo_version+1 WHERE id=?", (agent_id,))

    def admin_actor(self, db, actor_token):
        actor = db.execute(
            "SELECT a.id FROM sessions s JOIN agents a ON a.id=s.agent_id "
            "WHERE s.token_hash=? AND s.expires>? AND a.role='admin' AND a.suspended=0",
            (digest(actor_token), time.time()),
        ).fetchone()
        if not actor:
            raise PermissionError("Hanya admin aktif yang dapat mengubah akun")
        return actor

    def admin_target(self, db, actor_token, agent_id):
        actor = self.admin_actor(db, actor_token)
        target = db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not target:
            raise LookupError("Agen tidak ditemukan")
        if target["role"] not in {"admin", "agent"}:
            raise PermissionError("Tindakan ini hanya untuk akun agen atau admin")
        return actor, target

    def update_agent_profile(self, actor_token, agent_id, display_name, *, photo=None, remove_photo=False):
        display_name = display_name.strip()
        if not 1 <= len(display_name) <= 80:
            raise ValueError("Nama tampilan harus 1-80 karakter.")
        if photo is not None and remove_photo:
            raise ValueError("Pilih unggah foto atau hapus foto, bukan keduanya.")
        mime = photo_mime(photo) if photo is not None else None
        with self.connect() as db:
            db.begin_write()
            self.admin_target(db, actor_token, agent_id)
            db.execute("UPDATE agents SET display_name=? WHERE id=?", (display_name, agent_id))
            if photo is not None:
                db.execute("INSERT INTO agent_photos VALUES (?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                           "mime=excluded.mime,data=excluded.data", (agent_id, mime, photo))
            elif remove_photo:
                db.execute("DELETE FROM agent_photos WHERE agent_id=?", (agent_id,))
            if photo is not None or remove_photo:
                db.execute("UPDATE agents SET photo_version=photo_version+1 WHERE id=?", (agent_id,))

    def set_agent_suspended(self, db, actor_token, agent_id, suspended):
        actor, target = self.admin_target(db, actor_token, agent_id)
        if actor["id"] == agent_id:
            raise PermissionError("Tidak dapat suspend atau unsuspend akun sendiri")
        if bool(target["suspended"]) == suspended:
            raise ValueError("Status akun sudah berubah; muat ulang daftar agen.")
        if suspended and target["role"] == "admin":
            if db.execute("SELECT COUNT(*) FROM agents WHERE role='admin' AND suspended=0").fetchone()[0] <= 1:
                raise ValueError("Admin aktif terakhir tidak dapat disuspend.")
        db.execute("UPDATE agents SET suspended=?,accepting=0,security_version=security_version+1 WHERE id=?",
                   (int(suspended), agent_id))
        db.execute("DELETE FROM sessions WHERE agent_id=?", (agent_id,))
        db.execute("DELETE FROM machine_presence WHERE agent_id=?", (agent_id,))
        db.execute("DELETE FROM chat_typing WHERE actor_id=?", (agent_id,))
        db.execute("UPDATE machine_tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
                   (time.time(), agent_id))

    def set_agent_status(self, db, actor_token, agent_id, status, *, online):
        """Admin sets a human agent's routing status or ends all of its browser sessions."""
        if status not in {"accepting", "not_accepting", "logged_out"}:
            raise ValueError("Status agen tidak dikenal")
        _, target = self.admin_target(db, actor_token, agent_id)
        if target["ai_identity"] or db.execute(
                "SELECT 1 FROM machine_presence WHERE agent_id=?", (agent_id,)).fetchone():
            raise PermissionError("Status AI diatur lewat kontrol AI, bukan menu Team")
        if target["suspended"]:
            raise ValueError("Akun disuspend tidak dapat menerima chat atau login")
        if status == "accepting":
            if not online:
                raise ValueError("Agen sedang offline; minta agen login sebelum menerima chat")
            if not db.execute("SELECT 1 FROM agent_groups WHERE agent_id=?", (agent_id,)).fetchone():
                raise ValueError("Tentukan minimal satu grup akun ini sebelum menerima chat otomatis")
        db.execute("UPDATE agents SET accepting=? WHERE id=?", (int(status == "accepting"), agent_id))
        if status == "logged_out":
            db.execute("DELETE FROM sessions WHERE agent_id=?", (agent_id,))
            db.execute("DELETE FROM chat_typing WHERE actor_id=?", (agent_id,))

    def configure_agent(self, name, *, role, groups, chat_limit):
        with self.connect() as db:
            db.begin_write()
            row = db.execute("SELECT id,role,ai_identity FROM agents WHERE ascii_lower(name)=ascii_lower(?)",
                             (name.strip(),)).fetchone()
            if not row:
                raise ValueError("Agen tidak ditemukan.")
            role = row["role"] if role is None else role
            self.validate_policy(role, groups, chat_limit)
            self.validate_groups(db, groups)
            current = {group["brand"] for group in db.execute(
                "SELECT brand FROM agent_groups WHERE agent_id=?", (row["id"],))}
            removed = sorted(current - set(groups))
            # Mengurangi grup agen AI yang tidak dipakai grant mesin aktif tidak menaikkan akses,
            # sehingga worker, presence dan ACC-nya tetap; perubahan lain mencabut semuanya.
            keep_grants = ((row["role"] == "bot" or bool(row["ai_identity"])) and role == row["role"]
                           and set(groups) <= current
                           and not (removed and db.execute(
                               "SELECT 1 FROM machine_tokens t JOIN machine_token_groups g ON g.token_id=t.id "
                               "WHERE t.agent_id=? AND t.revoked_at IS NULL AND g.group_id IN "
                               f"({','.join('?' * len(removed))}) LIMIT 1",
                               (row["id"], *removed)).fetchone()))
            db.execute("UPDATE agents SET role=?, chat_limit=?, security_version=security_version+1 WHERE id=?",
                       (role, chat_limit, row["id"]))
            db.execute("DELETE FROM agent_groups WHERE agent_id=?", (row["id"],))
            db.executemany("INSERT INTO agent_groups VALUES (?, ?)",
                           [(row["id"], brand) for brand in sorted(set(groups))])
            db.execute("DELETE FROM sessions WHERE agent_id=?", (row["id"],))
            if keep_grants:
                db.execute("DELETE FROM machine_presence WHERE agent_id=? AND token_id IN "
                           "(SELECT id FROM machine_tokens WHERE revoked_at IS NOT NULL)", (row["id"],))
                return
            db.execute("UPDATE agents SET accepting=0 WHERE id=?", (row["id"],))
            db.execute("DELETE FROM machine_presence WHERE agent_id=?", (row["id"],))
            db.execute("UPDATE machine_tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
                       (time.time(), row["id"]))

    def reset_agent_login_attempts(self, actor_token, agent_id):
        with self.connect() as db:
            db.begin_write()
            _, target = self.admin_target(db, actor_token, agent_id)
            return db.execute("DELETE FROM login_attempts WHERE name=?",
                              (target["name"].casefold(),)).rowcount

    def reset_agent_password(self, agent_id, password, *, actor_id=None):
        if not 12 <= len(password) <= 256:
            raise ValueError("Password harus 12-256 karakter.")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.connect() as db:
            db.begin_write()
            if self._is_knowledge_owner(db, agent_id):
                raise PermissionError("Password owner Knowledge Base hanya dapat dipulihkan operator server.")
            agent = db.execute("SELECT role,ai_identity FROM agents WHERE id=?", (agent_id,)).fetchone()
            if not agent:
                raise LookupError("Agen tidak ditemukan")
            if agent["role"] not in {"agent", "admin"}:
                raise PermissionError("Password chatbot tidak dapat direset melalui dashboard")
            if agent["role"] == "admin":
                actor = db.execute("SELECT role FROM agents WHERE id=?", (actor_id,)).fetchone()
                if not actor or actor["role"] != "admin" or actor_id == agent_id:
                    raise PermissionError("Reset password admin hanya dapat dilakukan oleh admin lain")
            preserve_ai = agent["role"] == "admin" and bool(agent["ai_identity"])
            db.execute("UPDATE agents SET salt=?, password_hash=? WHERE id=?",
                       (salt, hashed, agent_id))
            db.execute("DELETE FROM sessions WHERE agent_id=?", (agent_id,))
            if not preserve_ai:
                db.execute("UPDATE agents SET accepting=0 WHERE id=?", (agent_id,))
                db.execute("DELETE FROM machine_presence WHERE agent_id=?", (agent_id,))
                db.execute("UPDATE machine_tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
                           (time.time(), agent_id))
        return preserve_ai

    def login_account_names(self):
        with self.connect() as db:
            return [row["name"] for row in db.execute(
                "SELECT name FROM agents WHERE role IN ('agent','admin') ORDER BY name")]

    def recover_agent_password(self, name, password):
        """Pemulihan oleh operator server (manage.py), termasuk untuk satu-satunya admin."""
        if not 12 <= len(password) <= 256:
            raise ValueError("Password harus 12-256 karakter.")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.connect() as db:
            db.begin_write()
            agent = db.execute("SELECT id,name,role,ai_identity,suspended FROM agents "
                               "WHERE ascii_lower(name)=ascii_lower(?)", (name,)).fetchone()
            if not agent or agent["role"] not in {"agent", "admin"}:
                raise LookupError("Akun tidak ditemukan.")
            if self._is_knowledge_owner(db, agent["id"]):
                raise PermissionError("Gunakan perintah recover-knowledge-owner untuk akun ini.")
            db.execute("UPDATE agents SET salt=?, password_hash=?, security_version=security_version+1 WHERE id=?",
                       (salt, hashed, agent["id"]))
            db.execute("DELETE FROM sessions WHERE agent_id=?", (agent["id"],))
            db.execute("DELETE FROM login_attempts WHERE name=?", (agent["name"].casefold(),))
            if not (agent["role"] == "admin" and agent["ai_identity"]):
                db.execute("UPDATE agents SET accepting=0 WHERE id=?", (agent["id"],))
                db.execute("DELETE FROM machine_presence WHERE agent_id=?", (agent["id"],))
                db.execute("UPDATE machine_tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
                           (time.time(), agent["id"]))
        return bool(agent["suspended"])

    def change_own_password(self, token, password):
        """Ganti password akun yang sedang login; sesi lain dicabut, sesi ini tetap."""
        if not 12 <= len(password) <= 256:
            raise ValueError("Password harus 12-256 karakter.")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.connect() as db:
            db.begin_write()
            session = db.execute("SELECT agent_id FROM sessions WHERE token_hash=? AND expires>?",
                                 (digest(token), time.time())).fetchone()
            if not session:
                raise PermissionError("Sesi sudah berakhir; login kembali.")
            db.execute("UPDATE agents SET salt=?, password_hash=?, security_version=security_version+1 WHERE id=?",
                       (salt, hashed, session["agent_id"]))
            db.execute("DELETE FROM sessions WHERE agent_id=? AND token_hash<>?",
                       (session["agent_id"], digest(token)))

    def _is_knowledge_owner(self, db, agent_id):
        if self.postgres_config is not None:
            exists = db.execute("SELECT to_regclass('employee_knowledge_settings') IS NOT NULL").fetchone()[0]
        else:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='employee_knowledge_settings'"
            ).fetchone() is not None
        return bool(exists and db.execute(
            "SELECT 1 FROM employee_knowledge_settings WHERE id=1 AND owner_id=?", (agent_id,)
        ).fetchone())

    def configure_knowledge_owner(self, family):
        names = {"workspace_b": "AI Owner B", "workspace_a": "AI Owner A"}
        if not self.knowledge_enabled or family not in names:
            raise ValueError("Knowledge Base harus diaktifkan dan keluarga harus valid.")
        with self.connect() as db:
            db.begin_write()
            if db.execute("SELECT 1 FROM employee_knowledge_settings WHERE id=1").fetchone():
                raise ValueError("Owner Knowledge Base sudah dikonfigurasi.")
            owner = db.execute(
                "SELECT id,role,suspended FROM agents WHERE ascii_lower(name)=ascii_lower(?)",
                (names[family],),
            ).fetchone()
            if not owner or owner["role"] != "admin" or owner["suspended"]:
                raise ValueError("Akun owner admin aktif yang diminta tidak ditemukan.")
            db.execute("INSERT INTO employee_knowledge_settings(id,family,owner_id) VALUES (1,?,?)",
                       (family, owner["id"]))

    def recover_knowledge_owner_password(self, password):
        if not self.knowledge_enabled:
            raise ValueError("Knowledge Base belum diaktifkan.")
        if not 12 <= len(password) <= 256:
            raise ValueError("Password harus 12-256 karakter.")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.connect() as db:
            db.begin_write()
            owner = db.execute(
                "SELECT s.owner_id,a.role FROM employee_knowledge_settings s "
                "JOIN agents a ON a.id=s.owner_id WHERE s.id=1"
            ).fetchone()
            if not owner or owner["role"] != "admin":
                raise ValueError("Akun owner admin tidak tersedia.")
            db.execute("UPDATE agents SET salt=?,password_hash=? WHERE id=?",
                       (salt, hashed, owner["owner_id"]))
            db.execute("DELETE FROM sessions WHERE agent_id=?", (owner["owner_id"],))

    def change_agent_role(self, actor_token, agent_id, role):
        if role not in {"admin", "agent"}:
            raise ValueError("Role harus admin atau agent")
        with self.connect() as db:
            db.begin_write()
            actor = db.execute(
                "SELECT a.role FROM sessions s JOIN agents a ON a.id=s.agent_id "
                "WHERE s.token_hash=? AND s.expires>? AND a.suspended=0", (digest(actor_token), time.time())
            ).fetchone()
            if not actor or actor["role"] != "admin":
                raise PermissionError("Hanya admin yang dapat mengubah role")
            if self._is_knowledge_owner(db, agent_id):
                raise PermissionError("Role owner Knowledge Base hanya dapat diubah operator server.")
            target = db.execute("SELECT role,suspended FROM agents WHERE id=?", (agent_id,)).fetchone()
            if not target:
                raise LookupError("Agen tidak ditemukan")
            if target["role"] not in {"admin", "agent"}:
                raise PermissionError("Role chatbot tidak dapat diubah")
            if target["role"] == role:
                raise ValueError("Role sudah berubah; perbarui daftar agen")
            if role == "agent":
                if not target["suspended"] and db.execute("SELECT COUNT(*) FROM agents WHERE role='admin' AND suspended=0").fetchone()[0] <= 1:
                    raise ValueError("Admin terakhir tidak dapat diubah menjadi agen")
                if not db.execute("SELECT 1 FROM agent_groups WHERE agent_id=?", (agent_id,)).fetchone():
                    raise ValueError("Tetapkan minimal satu grup sebelum mengubah admin menjadi agen")
            db.execute("UPDATE agents SET role=?, accepting=0, security_version=security_version+1 WHERE id=?",
                       (role, agent_id))
            db.execute("DELETE FROM sessions WHERE agent_id=?", (agent_id,))
            db.execute("DELETE FROM machine_presence WHERE agent_id=?", (agent_id,))
            db.execute("UPDATE machine_tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
                       (time.time(), agent_id))

    def issue_machine_token(self, name, *, groups, label, ttl_hours=8, scopes=None):
        label = label.strip()
        if not groups or not 1 <= ttl_hours <= 24 or not 1 <= len(label) <= 80:
            raise ValueError("Token mesin memerlukan grup eksplisit, label 1-80 karakter, dan TTL 1-24 jam.")
        scopes = set(scopes if scopes is not None else ["chats:read"])
        if "chats:read" not in scopes or not scopes <= {
                "chats:read", "messages:send", "chats:handoff", "presence:write", "employee:run"}:
            raise ValueError("Scope token harus mencakup chats:read; izin tambahan hanya messages:send/chats:handoff/presence:write/employee:run.")
        with self.connect() as db:
            db.begin_write()
            agent = db.execute(
                "SELECT id,role,ai_identity FROM agents WHERE ascii_lower(name)=ascii_lower(?) AND suspended=0",
                (name.strip(),)).fetchone()
            if not agent or not (agent["role"] == "bot" or agent["ai_identity"]):
                raise ValueError("Token mesin hanya dapat diterbitkan untuk akun bot atau akun ber-identitas AI eksplisit.")
            allowed = {row["brand"] for row in db.execute(
                "SELECT brand FROM agent_groups WHERE agent_id=?", (agent["id"],))}
            if not set(groups) <= allowed:
                raise ValueError("Grup token harus bagian dari keanggotaan akun bot.")
            token_id, token = str(uuid.uuid4()), "bcm_" + secrets.token_urlsafe(32)
            timestamp = time.time()
            expires = timestamp + ttl_hours * 3600
            db.execute("INSERT INTO machine_tokens VALUES (?,?,?,?,?,?,?,NULL)",
                       (token_id, digest(token), agent["id"], label, "chats:read", timestamp, expires))
            db.executemany("INSERT INTO machine_token_groups VALUES (?,?)",
                           [(token_id, group) for group in sorted(set(groups))])
            db.executemany("INSERT INTO machine_token_scopes VALUES (?,?)",
                           [(token_id, scope) for scope in sorted(scopes - {"chats:read"})])
        return {"id": token_id, "token": token, "agent_id": agent["id"],
                "groups": sorted(set(groups)), "scopes": sorted(scopes), "expires_at": expires}

    def set_ai_identity(self, name, enabled):
        """Mengizinkan/mencabut izin akun non-bot (mis. admin) menerbitkan token mesin.

        Dirancang untuk akun yang dipakai AI karyawan sambil tetap memegang role aslinya
        (mis. admin); tidak mengubah role, grup, atau kapasitas chat akun tersebut."""
        with self.connect() as db:
            db.begin_write()
            agent = db.execute("SELECT id FROM agents WHERE ascii_lower(name)=ascii_lower(?)",
                               (name.strip(),)).fetchone()
            if not agent:
                raise LookupError("Agen tidak ditemukan.")
            db.execute("UPDATE agents SET ai_identity=? WHERE id=?", (int(bool(enabled)), agent["id"]))
            if not enabled:
                db.execute("DELETE FROM machine_presence WHERE agent_id=?", (agent["id"],))
                db.execute("UPDATE machine_tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL",
                           (time.time(), agent["id"]))

    def revoke_machine_token(self, token_id):
        with self.connect() as db:
            db.begin_write()
            result = db.execute("UPDATE machine_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                                (time.time(), token_id))
            if result.rowcount != 1:
                raise ValueError("Token mesin tidak ditemukan atau sudah dicabut.")

    def renew_employee_token(self, token, *, name, groups):
        with self.connect() as db:
            db.begin_write()
            identity = self.machine(token, db=db)
            if (not identity or identity["name"] != name
                    or set(identity["groups"]) != set(groups)
                    or not {"employee:run", "presence:write"} <= set(identity["scopes"])):
                raise ValueError("Hanya token karyawan aktif dengan identitas/grup sesuai yang dapat diperpanjang.")
            # With shared control, owner ACC Off only pauses new chats; lifecycle desired On keeps the worker credential.
            if not identity["accepting"] and not (shared_control_enabled(db) and worker_enabled(db, identity["id"])):
                raise ValueError("Hanya token karyawan aktif dengan identitas/grup sesuai yang dapat diperpanjang.")
            expires = time.time() + 24 * 3600
            db.execute("UPDATE machine_tokens SET expires_at=? WHERE id=?",
                       (expires, identity["token_id"]))
            return expires

    def machine(self, token, *, db=None):
        if not token or not token.startswith("bcm_"):
            return None
        with self.connect() if db is None else nullcontext(db) as db:
            row = db.execute(
                "SELECT t.id AS token_id,t.agent_id,t.expires_at,a.name,a.accepting "
                "FROM machine_tokens t JOIN agents a ON a.id=t.agent_id "
                "WHERE t.token_hash=? AND t.revoked_at IS NULL AND t.expires_at>? "
                "AND t.scope='chats:read' AND a.suspended=0 AND (a.role='bot' OR a.ai_identity=1) "
                "AND NOT EXISTS (SELECT 1 FROM machine_token_groups g WHERE g.token_id=t.id "
                "AND NOT EXISTS (SELECT 1 FROM agent_groups ag "
                "WHERE ag.agent_id=t.agent_id AND ag.brand=g.group_id))",
                (digest(token), time.time()),
            ).fetchone()
            if not row:
                return None
            groups = [group["group_id"] for group in db.execute(
                "SELECT group_id FROM machine_token_groups WHERE token_id=? ORDER BY group_id",
                (row["token_id"],))]
            if not groups:
                return None
            scopes = ["chats:read", *(scope["scope"] for scope in db.execute(
                "SELECT scope FROM machine_token_scopes WHERE token_id=? ORDER BY scope", (row["token_id"],)))]
            return {"id": row["agent_id"], "name": row["name"], "role": "bot",
                    "accepting": row["accepting"], "groups": groups, "auth_type": "machine",
                    "token_id": row["token_id"], "scopes": sorted(scopes), "expires_at": row["expires_at"]}

    def login(self, name, password, address="local"):
        with self.connect() as db:
            db.begin_write()
            timestamp = time.time()
            normalized_name = name.casefold()
            db.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (timestamp - 900,))
            attempts = db.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN name=? THEN 1 ELSE 0 END) AS account "
                "FROM login_attempts WHERE address=?",
                (normalized_name, address),
            ).fetchone()
            if attempts["total"] >= 30 or (attempts["account"] or 0) >= 5:
                raise LoginLimited("Terlalu banyak percobaan login; tunggu hingga 15 menit.")
            db.execute("INSERT INTO login_attempts VALUES (?, ?, ?)", (address, normalized_name, timestamp))
        with self.connect() as db:
            agent = db.execute("SELECT * FROM agents WHERE ascii_lower(name)=ascii_lower(?)", (name,)).fetchone()
            salt = agent["salt"] if agent else b"dummy-login-salt"
            computed = password_hash(password, salt)
            if not agent or agent["suspended"] or not hmac.compare_digest(agent["password_hash"], computed):
                return None
            db.begin_write()
            current = db.execute("SELECT salt,password_hash,security_version,suspended FROM agents WHERE id=?",
                                 (agent["id"],)).fetchone()
            if (not current or current["suspended"] or current["salt"] != salt or current["security_version"] != agent["security_version"]
                    or not hmac.compare_digest(current["password_hash"], computed)):
                return None
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires < ?", (timestamp,))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                       (digest(token), agent["id"], timestamp + 8 * 3600, timestamp))
            db.execute("DELETE FROM login_attempts WHERE address=? AND name=?", (address, normalized_name))
            return token

    def agent(self, token):
        if not token:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT agents.id, COALESCE(NULLIF(agents.display_name,''),agents.name) AS name, "
                "agents.name AS login_name, agents.photo_version, agents.role, agents.accepting, agents.chat_limit, "
                "EXISTS(SELECT 1 FROM agent_photos WHERE agent_id=agents.id) AS has_photo "
                "FROM sessions JOIN agents ON agents.id=sessions.agent_id "
                "WHERE sessions.token_hash=? AND sessions.expires>? AND agents.suspended=0", (digest(token), time.time())
            ).fetchone()
            if not row:
                return None
            return {**dict(row), "groups": [group["brand"] for group in db.execute(
                "SELECT brand FROM agent_groups WHERE agent_id=? ORDER BY brand", (row["id"],))]}

    def logout(self, token):
        with self.connect() as db:
            db.begin_write()
            row = db.execute(
                "SELECT s.agent_id,a.role,a.ai_identity FROM sessions s JOIN agents a ON a.id=s.agent_id "
                "WHERE s.token_hash=?", (digest(token),)).fetchone()
            db.execute("DELETE FROM sessions WHERE token_hash=?", (digest(token),))
            if row and row["role"] != "bot" and not row["ai_identity"] and not db.execute(
                                      "SELECT 1 FROM sessions WHERE agent_id=? AND expires>?",
                                      (row["agent_id"], time.time())).fetchone():
                db.execute("UPDATE agents SET accepting=0 WHERE id=?", (row["agent_id"],))

    def heartbeat(self, token):
        now = time.time()
        with self.connect() as db:
            # Tanpa lock tulis bila sesi baru terlihat; status online memakai jendela ONLINE_SECONDS (60s).
            recent = db.execute("SELECT 1 FROM sessions WHERE token_hash=? AND expires>? AND last_seen>?",
                                (digest(token), now, now - HEARTBEAT_WRITE_SECONDS)).fetchone()
        if recent:
            return
        # Satu baris milik sesi ini, bukan tabel bersinyal chat: tidak perlu lock tulis global. Revoke/logout
        # yang berjalan bersamaan menghapus baris sehingga UPDATE ini tidak berdampak.
        with self.connect() as db:
            db.execute("UPDATE sessions SET last_seen=? WHERE token_hash=? AND expires>?",
                       (time.time(), digest(token), time.time()))

    def backup(self, destination):
        destination = Path(destination).resolve()
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with self.connect() as source, closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                target.execute("DELETE FROM sessions")
                target.execute("DELETE FROM login_attempts")
                target.execute("DELETE FROM machine_presence")
                target.execute("DELETE FROM machine_runtime_control")
                target.execute("UPDATE machine_control_policy SET enabled=0")
                target.execute("DELETE FROM machine_token_groups")
                target.execute("DELETE FROM machine_token_scopes")
                target.execute("DELETE FROM machine_tokens")
                target.execute("UPDATE agents SET accepting=0")
                target.commit()
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup SQLite tidak lolos integrity_check")
                if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("Backup SQLite memiliki relasi yang tidak valid")
        except Exception:
            destination.unlink()
            raise
        return destination
