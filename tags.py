"""Group-scoped tag catalog; deleting a choice never removes historical tags."""

import re
from general_scope import GENERAL


SCHEMA = (
    "CREATE TABLE IF NOT EXISTS tag_catalog ("
    "group_id TEXT NOT NULL REFERENCES chat_groups(id),tag TEXT NOT NULL,name TEXT NOT NULL,"
    "author_id TEXT REFERENCES agents(id) ON DELETE SET NULL,created_at TEXT,"
    "deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)),PRIMARY KEY(group_id,tag))",
    "CREATE TABLE IF NOT EXISTS tag_policy ("
    "group_id TEXT PRIMARY KEY REFERENCES chat_groups(id),"
    "remind INTEGER NOT NULL CHECK(remind IN (0,1)))",
)


def prepare_schema(db):
    for statement in SCHEMA:
        db.execute(statement)
    db.execute(
        "INSERT INTO tag_catalog(group_id,tag,name) "
        "SELECT DISTINCT c.brand,t.tag,t.tag FROM thread_tags t JOIN chats c ON c.id=t.chat_id "
        "WHERE NOT EXISTS (SELECT 1 FROM general_tag_catalog g WHERE g.tag=t.tag) "
        "ON CONFLICT(group_id,tag) DO NOTHING")


def normalize_tag(value):
    name = " ".join(value.split())
    if not re.fullmatch(r"[\w -]{1,70}", name) or len(name.casefold()) > 70:
        raise ValueError("Tag harus 1-70 huruf/angka/spasi/-/_")
    return name.casefold(), name


def catalog(db, group_id, *, include_general=False):
    general = group_id == GENERAL
    source = ("SELECT tag,name,author_id,created_at,0 AS priority FROM general_tag_catalog WHERE deleted=0"
              if general else
              "SELECT tag,name,author_id,created_at,1 AS priority FROM tag_catalog WHERE group_id=? AND deleted=0")
    parameters = [] if general else [group_id]
    if include_general and not general:
        source += " UNION ALL SELECT tag,name,author_id,created_at,0 FROM general_tag_catalog WHERE deleted=0"
    rows = db.execute(
        f"WITH choices AS ({source}) "
        "SELECT p.remind,t.tag,t.name,t.author_id,COALESCE(NULLIF(a.display_name,''),a.name) AS author,t.created_at "
        "FROM (SELECT COALESCE((SELECT remind FROM tag_policy WHERE group_id=?),"
        "(SELECT remind FROM general_tag_policy WHERE id=1),0) AS remind) p "
        "LEFT JOIN choices t ON 1=1 LEFT JOIN agents a ON a.id=t.author_id ORDER BY t.tag,t.priority",
        [*parameters, group_id]).fetchall()
    items = {row["tag"]: {key: row[key] for key in ("tag", "name", "author_id", "author", "created_at")}
             for row in rows if row["tag"] is not None}
    return {"remind": bool(rows[0]["remind"]), "items": list(items.values())}


def available(db, group_id, tag):
    return db.execute(
        "SELECT 1 FROM tag_catalog WHERE group_id=? AND tag=? AND deleted=0 "
        "UNION ALL SELECT 1 FROM general_tag_catalog WHERE tag=? AND deleted=0 LIMIT 1",
        (group_id, tag, tag)).fetchone() is not None


def register_tag(db, group_id, value, author_id, timestamp):
    tag, name = normalize_tag(value)
    if group_id == GENERAL:
        db.execute(
            "INSERT INTO general_tag_catalog(tag,name,author_id,created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(tag) DO UPDATE SET name=excluded.name,author_id=excluded.author_id,"
            "created_at=excluded.created_at,deleted=0 WHERE general_tag_catalog.deleted=1",
            (tag, name, author_id, timestamp))
        return tag
    db.execute(
        "INSERT INTO tag_catalog(group_id,tag,name,author_id,created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(group_id,tag) DO UPDATE SET name=excluded.name,author_id=excluded.author_id,"
        "created_at=excluded.created_at,deleted=0 WHERE tag_catalog.deleted=1",
        (group_id, tag, name, author_id, timestamp))
    return tag
