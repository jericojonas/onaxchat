"""Indexed inbox queries shared by cursor and legacy offset clients."""

import base64
import binascii
import hashlib
import json
from datetime import datetime


class InvalidInboxCursor(ValueError):
    pass


def _encode(key: str, identifier: str, scope: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([key, identifier, scope]).encode()).decode().rstrip("=")


def _decode(value: str, scope: str) -> tuple[str, str]:
    try:
        parts = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
    except (ValueError, binascii.Error, UnicodeDecodeError) as error:
        raise InvalidInboxCursor("Penanda halaman tidak valid. Muat ulang daftar.") from error
    if (not isinstance(parts, list) or len(parts) != 3 or
            not all(isinstance(part, str) for part in parts) or parts[2] != scope or
            not 1 <= len(parts[0]) <= 80 or not 1 <= len(parts[1]) <= 36):
        raise InvalidInboxCursor("Penanda halaman tidak cocok dengan akun atau filter. Muat ulang daftar.")
    try:
        datetime.fromisoformat(parts[0])
    except ValueError as error:
        raise InvalidInboxCursor("Waktu pada penanda halaman tidak valid.") from error
    return parts[0], parts[1]


def page(db, user, chat_scope, *, view, status, brand, owner, scope, q, tag,
         date_from, date_to, sort, offset, limit, pagination, page_id, if_none_match, archive_visits=False,
         untagged=False):
    groups = [row[0] for row in db.execute(
        "SELECT brand FROM agent_groups WHERE agent_id=? ORDER BY brand", (user["id"],))]
    context = [user["id"], user["role"], groups, view, status, brand, owner, scope, q.strip(), tag,
               str(date_from), str(date_to), sort]
    if view == "closed" and archive_visits:
        context.append("archive-visits-v1")
    if untagged:
        context.append("untagged")
    signature = hashlib.sha256(json.dumps(context).encode()).hexdigest()
    generation = db.execute("SELECT generation FROM inbox_clock WHERE id=1").fetchone()[0]
    etag = '"' + hashlib.sha256(json.dumps(
        ["unread-count-v1", signature, generation, pagination, page_id, offset, limit]).encode()).hexdigest() + '"'
    if page_id and (pagination != "cursor" or offset):
        raise InvalidInboxCursor("Penanda halaman tidak dapat digabung dengan offset.")
    position = _decode(page_id, signature) if page_id else None
    if pagination == "cursor" and offset:
        raise InvalidInboxCursor("Pagination cursor tidak memakai offset.")
    if if_none_match == etag:
        return None, etag

    closed = view == "closed"
    archived = closed and archive_visits
    source = "threads t JOIN chats c ON c.id=t.chat_id" if archived else "chats c"
    clauses = [chat_scope, "t.closed_at IS NOT NULL" if archived else
               "c.status='closed'" if closed else "c.status!='closed'"]
    values = [user["role"], user["id"]]
    for operator, value in ((">=", date_from), ("<", date_to)):
        if value is not None:
            day = "julianday(t.created_at)" if archived else "c.inbox_started_day"
            clauses.append(f"{day} {operator} julianday(?)")
            values.append(value.isoformat())
    if scope == "supervise":
        clauses.extend(["c.status IN ('active','inactive')", "c.agent_id!=?"])
        values.append(user["id"])
    owner_column = "t.agent_id" if archived else "c.agent_id"
    for clause, value in (("c.brand=?", brand), ("c.status=?", status if not closed else ""),
                          (f"{owner_column}=?", user["id"] if owner == "mine" else owner)):
        if value:
            clauses.append(clause)
            values.append(value)
    if q.strip():
        pattern = "%" + q.strip().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        if archived:
            clauses.append(
                "(lower(t.customer_name || ' ' || t.login_id || ' ' || c.id || ' ' || t.id || ' ' || t.category) "
                "LIKE lower(?) ESCAPE '!' OR t.id IN "
                "(SELECT thread_id FROM events WHERE lower(content) LIKE lower(?) ESCAPE '!' "
                "UNION SELECT thread_id FROM thread_tags WHERE tag LIKE lower(?) ESCAPE '!'))")
        else:
            clauses.append(
                "c.id IN (SELECT id FROM chats WHERE "
                "lower(customer_name || ' ' || login_id || ' ' || id || ' ' || category) LIKE lower(?) ESCAPE '!' "
                "UNION SELECT chat_id FROM events WHERE lower(content) LIKE lower(?) ESCAPE '!' "
                "UNION SELECT chat_id FROM thread_tags WHERE tag LIKE lower(?) ESCAPE '!')")
        values.extend([pattern] * 3)
    if tag.strip():
        thread_column = "t.id" if archived else "c.current_thread_id"
        clauses.append(f"EXISTS (SELECT 1 FROM thread_tags tt WHERE tt.thread_id={thread_column} AND tt.tag=?)")
        values.append(" ".join(tag.split()).casefold())
    if untagged:
        thread_column = "t.id" if archived else "c.current_thread_id"
        clauses.append(f"NOT EXISTS (SELECT 1 FROM thread_tags tt WHERE tt.thread_id={thread_column})")
    where = " AND ".join(clauses)
    if not archived and not any((q.strip(), tag.strip(), untagged, date_from, date_to)):
        total = db.execute("SELECT COALESCE(SUM(amount),0) FROM inbox_counts c WHERE " + where, values).fetchone()[0]
    else:
        total = db.execute("SELECT COUNT(*) FROM " + source + " WHERE " + where, values).fetchone()[0]
    counts = db.execute(
        "SELECT SUM(CASE WHEN status!='closed' THEN amount ELSE 0 END) AS open, "
        "SUM(CASE WHEN status='closed' THEN amount ELSE 0 END) AS closed, "
        "SUM(CASE WHEN status='queued' THEN amount ELSE 0 END) AS queued, "
        "SUM(CASE WHEN status!='closed' AND agent_id=? THEN amount ELSE 0 END) AS mine "
        "FROM inbox_counts c WHERE " + chat_scope, (user["id"], user["role"], user["id"])).fetchone()
    unread_count = db.execute(
        "SELECT COUNT(*) FROM chats c JOIN events e ON e.thread_id=c.current_thread_id "
        "LEFT JOIN chat_reads r ON r.thread_id=e.thread_id AND r.actor_id=? "
        "LEFT JOIN events seen ON seen.id=r.event_id "
        "WHERE " + chat_scope + " AND c.status!='closed' AND c.agent_id=? "
        "AND e.private=0 AND e.sender_role='customer' AND e.kind IN ('message','file') "
        "AND e.rowid>COALESCE(seen.rowid,0)",
        (user["id"], user["role"], user["id"], user["id"])).fetchone()[0]
    column = "t.created_at" if archived else "c.inbox_started_at" if closed else "c.updated_at"
    identifier = "t.id" if archived else "c.id"
    direction = "DESC" if sort == "newest" else "ASC"
    tie_direction = direction if pagination == "cursor" else "ASC"
    if position:
        operator = "<" if sort == "newest" else ">"
        where += f" AND ({column},{identifier}) {operator} (?,?)"
        values.extend(position)
    window = "LIMIT ?" if pagination == "cursor" else "LIMIT ? OFFSET ?"
    window_values = [limit + 1] if pagination == "cursor" else [limit, offset]
    fields = (
        "t.id AS thread_id,t.customer_name,t.login_id,t.category,'closed' AS status,t.agent_id,"
        "t.created_at AS started_at" if archived else
        "c.customer_name,c.login_id,c.category,c.status,c.agent_id,c.inbox_started_at AS started_at")
    thread_column = "t.id" if archived else "c.current_thread_id"
    rows = db.execute(
        "SELECT c.id,c.customer_id,c.current_thread_id,c.brand,c.brand AS group_id," + fields +
        ",COALESCE(NULLIF(a.display_name,''),a.name) AS agent_name,"
        "g.name AS group_name,c.created_at,c.updated_at,"
        f"(SELECT substr(content,1,140) FROM events WHERE thread_id={thread_column} AND private=0 "
        "AND kind!='filled_form' ORDER BY rowid DESC LIMIT 1) AS preview "
        f"FROM {source} LEFT JOIN agents a ON a.id={owner_column} JOIN chat_groups g ON g.id=c.brand WHERE " +
        where + f" ORDER BY {column} {direction},{identifier} {tie_direction} {window}",
        [*values, *window_values]).fetchall()
    more = pagination == "cursor" and len(rows) > limit
    rows = rows[:limit]
    unread = {}
    if rows and not archived:
        placeholders = ",".join("?" for _ in rows)
        unread = dict(db.execute(
            "SELECT e.thread_id,COUNT(*) FROM events e "
            "LEFT JOIN chat_reads r ON r.thread_id=e.thread_id AND r.actor_id=? "
            "LEFT JOIN events seen ON seen.id=r.event_id "
            f"WHERE e.thread_id IN ({placeholders}) AND e.private=0 AND e.sender_role='customer' "
            "AND e.kind IN ('message','file') AND e.rowid>COALESCE(seen.rowid,0) GROUP BY e.thread_id",
            [user["id"], *[row["current_thread_id"] for row in rows]]))
    result = {"items": [{**dict(row), "unread_count": unread.get(row["current_thread_id"], 0)} for row in rows],
              "total": total, "offset": offset, "limit": limit, "unread_count": unread_count,
              "counts": {key: counts[key] or 0 for key in counts.keys()}}
    if archived:
        result["archive_visits"] = True
    if pagination == "cursor":
        key = "started_at" if closed else "updated_at"
        result.update(pagination="cursor", revision=generation,
                      next_page_id=_encode(rows[-1][key], rows[-1]["thread_id" if archived else "id"],
                                           signature) if more else None)
    return result, etag
