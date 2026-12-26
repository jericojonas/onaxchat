"""General resources are shared within one database, not a chat routing group."""

GENERAL = "__general__"
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS general_tag_catalog ("
    "tag TEXT PRIMARY KEY,name TEXT NOT NULL,author_id TEXT REFERENCES agents(id) ON DELETE SET NULL,"
    "created_at TEXT,deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)))",
    "CREATE TABLE IF NOT EXISTS general_tag_policy ("
    "id INTEGER PRIMARY KEY CHECK(id=1),remind INTEGER NOT NULL CHECK(remind IN (0,1)))",
    "CREATE TABLE IF NOT EXISTS general_canned_responses (shortcut TEXT PRIMARY KEY,text TEXT NOT NULL)",
)


def prepare_schema(db):
    for statement in SCHEMA:
        db.execute(statement)
