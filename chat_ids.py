from __future__ import annotations

import asyncio
import secrets
from typing import Annotated, TYPE_CHECKING, TypeAlias
from urllib.parse import parse_qsl, urlencode
from uuid import UUID, uuid4

from pydantic import Field
from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from storage import Store


ChatIdentifier: TypeAlias = UUID | Annotated[str, Field(pattern=r"^[A-Z0-9]{10}$")]
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS chat_id_policy ("
    "id INTEGER PRIMARY KEY CHECK(id=1),short_ids INTEGER NOT NULL CHECK(short_ids IN (0,1)),since TEXT)",
    "INSERT INTO chat_id_policy(id,short_ids) VALUES (1,0) ON CONFLICT(id) DO NOTHING",
    "CREATE TABLE IF NOT EXISTS chat_identifier_aliases ("
    "kind TEXT NOT NULL CHECK(kind IN ('chat','thread')),legacy_id TEXT NOT NULL,"
    "canonical_id TEXT NOT NULL,PRIMARY KEY(kind,legacy_id),UNIQUE(kind,canonical_id))",
)


def prepare_schema(db) -> None:
    for query in SCHEMA:
        db.execute(query)


def short_ids_enabled(db) -> bool:
    policy = db.execute("SELECT short_ids FROM chat_id_policy WHERE id=1").fetchone()
    if policy is None or policy[0] not in (0, 1):
        raise ValueError("Kebijakan format Chat/Thread ID belum tersedia")
    return bool(policy[0])


def new_identifier(db, kind: str) -> str:
    table, prefix = {"chat": ("chats", "C"), "thread": ("threads", "T")}[kind]
    if not short_ids_enabled(db):
        return str(uuid4())
    for _ in range(100):
        value = prefix + "".join(secrets.choice("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(9))
        if not db.execute(f"SELECT 1 FROM {table} WHERE id=?", (value,)).fetchone():
            return value
    raise RuntimeError("Gagal mengalokasikan Chat/Thread ID unik")


def resolve_identifier(db, kind: str, value: str) -> str:
    if len(value) != 36:
        return value
    row = db.execute("SELECT canonical_id FROM chat_identifier_aliases WHERE kind=? AND legacy_id=?",
                     (kind, value)).fetchone()
    return row[0] if row else value


class LegacyChatIdentifiers:
    def __init__(self, app: ASGIApp, store: Store):
        self.app, self.store = app, store

    def resolve(self, identifiers: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
        with self.store.connect() as db:
            db.begin_read()
            return {(kind, value): resolve_identifier(db, kind, value) for kind, value in identifiers}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        parts = scope["path"].split("/")
        chat_path = len(parts) >= 5 and parts[1] == "api" and parts[2] in {
            "customer", "agent", "machine"} and parts[3] == "chats"
        candidates = set()
        if chat_path and len(parts[4]) == 36:
            candidates.add(("chat", parts[4]))
        query = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        query_kinds = {"chat_id": "chat", "thread_id": "thread"}
        if scope["path"] == "/api/machine/chats":
            query_kinds["after"] = "chat"
        for key, value in query:
            if key in query_kinds and len(value) == 36:
                candidates.add((query_kinds[key], value))
        for key, value in scope["headers"]:
            if key == b"x-chat-thread" and len(value) == 36:
                candidates.add(("thread", value.decode("latin-1")))
        if candidates:
            resolved = await asyncio.to_thread(self.resolve, candidates)
            scope = dict(scope)
            if chat_path:
                parts[4] = resolved.get(("chat", parts[4]), parts[4])
                scope["path"] = "/".join(parts)
                scope["raw_path"] = scope["path"].encode("utf-8")
            scope["query_string"] = urlencode([
                (key, resolved.get((query_kinds.get(key), value), value)) for key, value in query
            ]).encode("utf-8")
            scope["headers"] = [
                (key, resolved.get(("thread", value.decode("latin-1")), value.decode("latin-1")).encode("latin-1"))
                if key == b"x-chat-thread" else (key, value) for key, value in scope["headers"]
            ]
        await self.app(scope, receive, send)
