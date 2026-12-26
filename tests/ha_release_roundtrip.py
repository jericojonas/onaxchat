"""Exercise customer messages across separate release processes on isolated PostgreSQL."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import uuid
from unittest.mock import patch

import httpx
import pg8000.dbapi
import psycopg
from sqlalchemy import create_engine


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("initialize", "old", "migrate-multi-ai", "new", "rollback"))
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    args = parser.parse_args()
    scratch = args.scratch.resolve(strict=True)
    if scratch.parent != Path("/tmp").resolve() or not scratch.name.startswith("chat-ha-release-qa-"):
        raise ValueError("Scratch directory must be a dedicated release QA directory in /tmp")
    release = args.release.resolve(strict=True)
    if release.parent != scratch or release.name not in {"old", "new"} or not release.is_dir():
        raise ValueError("Release must be a copy in the dedicated scratch directory")
    socket = scratch / "socket" / ".s.PGSQL.5432"
    if not socket.is_socket():
        raise ValueError("Dedicated PostgreSQL socket is not available")

    def raw_connection():
        connection = pg8000.dbapi.connect(user="postgres", database="postgres", unix_sock=str(socket))
        cursor = connection.cursor()
        cursor.execute("SELECT current_setting('data_directory'), current_setting('listen_addresses'), "
                       "inet_server_addr(), pg_is_in_recovery(), current_database()")
        data_dir, listen, address, recovery, database = cursor.fetchone()
        if (Path(data_dir).resolve() != scratch / "pgdata" or listen != "" or address is not None
                or recovery or database != "postgres"):
            connection.close()
            raise RuntimeError("PostgreSQL target is not the dedicated isolated test cluster")
        connection.rollback()
        return connection

    os.environ["CHAT_DATABASE"] = str(scratch / "module-default.sqlite3")
    for name in ("CHAT_POSTGRES_CONFIG", "CHAT_PUBLIC_ORIGIN", "CHAT_ALLOWED_IPS",
                 "CHAT_CUSTOMER_ALIAS_ORIGINS", "CHAT_MONITOR_IP", "CHAT_MONITOR_BACKUP_MARKER",
                 "CHAT_AGENT_IP_RESTRICTIONS"):
        os.environ.pop(name, None)
    sys.path.insert(0, str(release))
    from database import PostgresConnection
    from storage import Store

    def connect(_, **_options):
        return PostgresConnection(raw_connection())

    if args.phase == "initialize":
        from access_restrictions import ACCESS_SCHEMA
        from postgres_migration import import_snapshot
        from trusted_domains import DOMAIN_SCHEMA

        source = scratch / "source.sqlite3"
        if source.exists():
            raise FileExistsError("Test source database already exists")
        store = Store(source)
        with store.connect() as db:
            db.execute(ACCESS_SCHEMA)
            db.execute(DOMAIN_SCHEMA)
        probe = raw_connection()
        probe.close()
        engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(
            host=str(socket.parent), port=5432, user="postgres", dbname="postgres"))
        try:
            with engine.begin() as target:
                import_snapshot(source, target)
        finally:
            engine.dispose()
        print("isolated PostgreSQL initialized")
        return

    if args.phase == "migrate-multi-ai":
        from ai_multi_migration import upgrade_postgres

        engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(
            host=str(socket.parent), port=5432, user="postgres", dbname="postgres"))
        try:
            with engine.begin() as target:
                if not upgrade_postgres(target):
                    raise AssertionError("Expected additive multi-agent migration")
            with engine.begin() as target:
                if upgrade_postgres(target):
                    raise AssertionError("Multi-agent migration is not idempotent")
        finally:
            engine.dispose()
        print("multi-agent schema migrated without enabling agents")
        return

    from app import create_app

    async def exercise():
        with patch("storage.connect_postgres", side_effect=connect):
            app = create_app(scratch / "unused.sqlite3", postgres_config=scratch / "unused.json")
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
                    base_url="http://127.0.0.1:8890") as client:
                identity_path = scratch / "identity.json"
                if args.phase == "old":
                    response = await client.post("/api/customer/chats",
                        headers={"X-Requested-With": "chat-platform"},
                        json={"brand": "group-a", "name": "QA release", "login_id": "release-qa",
                              "category": "Pertanyaan umum"})
                    response.raise_for_status()
                    identity = response.json()
                    with identity_path.open("x") as stream:
                        json.dump(identity, stream)
                    expected = []
                else:
                    identity = json.loads(identity_path.read_text())
                    expected = ["old"] if args.phase == "new" else ["old", "new"]
                headers = {"X-Requested-With": "chat-platform",
                           "Authorization": "Bearer " + identity["token"],
                           "X-Chat-Thread": identity["thread_id"],
                           "Idempotency-Key": str(uuid.uuid4())}
                path = "/api/customer/chats/" + identity["chat_id"]
                response = await client.get(path, headers=headers)
                response.raise_for_status()
                contents = [event["content"] for event in response.json()["events"]]
                if any(f"release QA {phase}" not in contents for phase in expected):
                    raise AssertionError("Previously acknowledged message is missing")
                response = await client.post(path + "/messages", headers=headers,
                                             json={"text": f"release QA {args.phase}"})
                response.raise_for_status()
                response = await client.get(path, headers=headers)
                response.raise_for_status()
                contents = [event["content"] for event in response.json()["events"]]
                for phase in [*expected, args.phase]:
                    if contents.count(f"release QA {phase}") != 1:
                        raise AssertionError("Message is missing or duplicated")
                new_identity_path = scratch / "new-identity.json"
                if args.phase == "new":
                    response = await client.post("/api/customer/chats",
                        headers={"X-Requested-With": "chat-platform"},
                        json={"brand": "group-a", "name": "QA new release",
                              "login_id": "release-qa-new", "category": "Pertanyaan umum"})
                    response.raise_for_status()
                    new_identity = response.json()
                    with new_identity_path.open("x") as stream:
                        json.dump(new_identity, stream)
                    new_headers = {"X-Requested-With": "chat-platform",
                                   "Authorization": "Bearer " + new_identity["token"],
                                   "X-Chat-Thread": new_identity["thread_id"],
                                   "Idempotency-Key": str(uuid.uuid4())}
                    response = await client.post("/api/customer/chats/" + new_identity["chat_id"] + "/messages",
                                                 headers=new_headers, json={"text": "created in new release"})
                    response.raise_for_status()
                elif args.phase == "rollback":
                    new_identity = json.loads(new_identity_path.read_text())
                    response = await client.get("/api/customer/chats/" + new_identity["chat_id"],
                        headers={"Authorization": "Bearer " + new_identity["token"]})
                    response.raise_for_status()
                    new_contents = [event["content"] for event in response.json()["events"]]
                    if new_contents.count("created in new release") != 1:
                        raise AssertionError("Chat created in the new release was not preserved")
                print(f"{args.phase}: previously acknowledged messages preserved")

    asyncio.run(exercise())


if __name__ == "__main__":
    main()
