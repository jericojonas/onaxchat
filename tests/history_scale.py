"""Opt-in synthetic inbox benchmark. Never accepts production HA addresses or port 5440."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
import textwrap
import time
from typing import Literal
from types import SimpleNamespace
import uuid

from fastapi import Query, Request
import pg8000.dbapi
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from database import PostgresConnection, quote_identifier
from inbox import _encode, page
from postgres_migration import import_snapshot
from storage import Store


CHAT_SCOPE = "(?='admin' OR EXISTS (SELECT 1 FROM agent_groups WHERE agent_id=? AND brand=c.brand))"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-directory", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--baseline-ref", required=True, help="Git ref containing the legacy offset inbox endpoint")
    args = parser.parse_args()
    if args.port == 5440 or args.rows < 1000:
        parser.error("Gunakan cluster lokal terisolasi, port non-produksi, dan sedikitnya 1000 baris.")
    marker = args.data_directory.resolve() / "HISTORY_SCALE_TEST_ONLY"
    if marker.read_text().strip() != "bo-integrasi-synthetic-only":
        parser.error("Marker cluster sintetis wajib tersedia sebelum benchmark.")
    if shutil.disk_usage(args.data_directory).free < args.rows * 6000 + 2 * 1024**3:
        parser.error("Ruang disk tidak mencukupi untuk fixture dan cadangan ruang aman.")
    schema = "history_scale_" + uuid.uuid4().hex

    def raw_connection():
        return pg8000.dbapi.connect(host="127.0.0.1", port=args.port, database="postgres",
                                   user="postgres", timeout=60)

    guard = raw_connection()
    try:
        cursor = guard.cursor()
        cursor.execute("SHOW data_directory")
        if Path(cursor.fetchone()[0]).resolve() != args.data_directory.resolve():
            raise RuntimeError("Direktori cluster server berbeda; benchmark ditolak.")
        cursor.execute("SELECT pg_read_file('HISTORY_SCALE_TEST_ONLY')")
        if cursor.fetchone()[0].strip() != marker.read_text().strip():
            raise RuntimeError("Marker cluster server berbeda.")
    finally:
        guard.close()
    engine = create_engine(URL.create("postgresql+psycopg", username="postgres",
                                     host="127.0.0.1", port=args.port, database="postgres"),
                           hide_parameters=True)
    created = False
    try:
        with tempfile.TemporaryDirectory(prefix="history-scale-") as directory:
            store = Store(Path(directory) / "synthetic.sqlite3")
            store.create_agent("Benchmark sintetis", "synthetic-only-password", role="admin")
            with store.connect() as sqlite:
                agent_id = sqlite.execute("SELECT id FROM agents WHERE role='admin'").fetchone()[0]
            with engine.begin() as db:
                db.exec_driver_sql(f"CREATE SCHEMA {quote_identifier(schema)}")
            created = True
            with engine.begin() as db:
                import_snapshot(store.path, db, schema_name=schema)
        print(f"Seeding {args.rows:,} synthetic chats and messages", flush=True)
        with engine.begin() as db:
            db.exec_driver_sql(f"SET LOCAL search_path TO {quote_identifier(schema)}")
            # Bulk fixture construction only; measured reads and parity tests use normal triggers.
            db.exec_driver_sql("SET LOCAL session_replication_role=replica")
            for name in ("inbox_search_chats", "inbox_search_events", "inbox_search_tags"):
                db.exec_driver_sql(f"DROP INDEX {name}")
            db.exec_driver_sql(
                "CREATE TEMP TABLE seed AS SELECT i,'S'||lpad(i::text,9,'0') AS id,"
                "to_char(timestamp '2020-01-01'+i*interval '1 second','YYYY-MM-DD\"T\"HH24:MI:SS.MS')||'+00:00' AS stamp "
                f"FROM generate_series(1,{args.rows}) i")
            db.exec_driver_sql(
                "INSERT INTO customers(id,scope,token_hash,created_at) "
                "SELECT 'C'||id,'group:group-a',md5(id),stamp FROM seed")
            db.exec_driver_sql(
                "INSERT INTO chats(id,brand,customer_name,login_id,category,customer_token_hash,status,agent_id,"
                "created_at,updated_at,customer_id,current_thread_id,inbox_started_at,inbox_started_day) "
                "SELECT id,'group-a','Sintetis '||i,'synthetic-'||i,'Pertanyaan umum',md5(id),"
                f"CASE WHEN i>{args.rows}-100 THEN 'active' ELSE 'closed' END,%s,"
                "stamp,stamp,'C'||id,'T'||id,stamp,julianday(stamp) FROM seed", (agent_id,))
            db.exec_driver_sql(
                "INSERT INTO threads(id,chat_id,sequence,created_at,closed_at,customer_name,login_id,category,agent_id) "
                "SELECT 'T'||id,id,1,created_at,CASE WHEN status='closed' THEN updated_at END,"
                "customer_name,login_id,category,agent_id FROM chats")
            db.exec_driver_sql(
                "INSERT INTO events(id,chat_id,author,kind,content,private,created_at,sender_role,thread_id) "
                "SELECT 'E'||id,id,'Sintetis','message',"
                f"CASE WHEN mod(substring(id from 2)::bigint,{max(1, args.rows // 10)})=0 "
                "THEN 'needle!100%%_sintetis' ELSE 'pesan sintetis '||id END,"
                "0,created_at,'customer','T'||id FROM chats")
            db.exec_driver_sql(
                "INSERT INTO inbox_counts SELECT brand,COALESCE(agent_id,''),status,COUNT(*) "
                "FROM chats GROUP BY brand,COALESCE(agent_id,''),status")
            db.exec_driver_sql("UPDATE inbox_clock SET generation=generation+1")
            for name, table, expression in (
                ("inbox_search_chats", "chats", "lower(customer_name || ' ' || login_id || ' ' || id || ' ' || category)"),
                ("inbox_search_events", "events", "lower(content)"),
                ("inbox_search_tags", "thread_tags", "tag"),
            ):
                db.exec_driver_sql(
                    f"CREATE INDEX {name} ON {table} USING gin (({expression}) public.gin_trgm_ops)")
            for table in ("chats", "threads", "events", "inbox_counts"):
                db.exec_driver_sql(f"ANALYZE {table}")
        user = {"id": agent_id, "role": "admin"}
        options = dict(view="closed", status="", brand="", owner="", scope="", q="", tag="",
                       date_from=None, date_to=None, sort="newest", offset=0, limit=30,
                       pagination="cursor", page_id="", if_none_match=None)

        def reader():
            db = PostgresConnection(raw_connection())
            with db:
                db.execute(f"SET search_path TO {quote_identifier(schema)}")
                db.execute("SET statement_timeout='60s'")
            return db

        def measure(db, **changes):
            start = time.perf_counter()
            with db:
                db.begin_read()
                data, etag = page(db, user, CHAT_SCOPE, **{**options, **changes})
            return (time.perf_counter() - start) * 1000, data, etag

        def samples(db, **changes):
            results = [measure(db, **changes)[0] for _ in range(12)]
            return {"p50_ms": round(statistics.median(results), 2),
                    "p95_ms": round(sorted(results)[math.ceil(len(results) * .95) - 1], 2)}

        db = reader()
        try:
            _, first, etag = measure(db)
            assert first["total"] == args.rows - 100 and len(first["items"]) == 30
            signature = json.loads(base64.urlsafe_b64decode(
                first["next_page_id"] + "=" * (-len(first["next_page_id"]) % 4)))[2]
            with db:
                position = db.execute("SELECT inbox_started_at,id FROM chats WHERE id=?",
                                      ("S" + str(args.rows // 10).zfill(9),)).fetchone()
            deep = _encode(position[0], position[1], signature)
            rare = measure(db, q="needle!100%_")[1]
            assert rare["total"] >= 1 and rare["total"] < 100
            assert measure(db, if_none_match=etag)[1] is None
            results = {"rows": args.rows, "archive": samples(db), "deep_cursor": samples(db, page_id=deep),
                       "search_literal": samples(db, q="needle!100%_"), "unchanged": samples(db, if_none_match=etag)}
            source = subprocess.check_output(
                ["git", "show", args.baseline_ref + ":platform-chat-platform/app.py"],
                cwd=Path(__file__).resolve().parents[2]).decode()
            start = source.index('    @app.get("/api/agent/inbox")')
            end = source.index("    def read_report(", start)
            baseline = textwrap.dedent(source[start:end])

            @contextmanager
            def connection():
                with db:
                    yield db

            def fail(code, detail):
                raise RuntimeError(f"Baseline HTTP {code}: {detail}")

            namespace = {
                "app": SimpleNamespace(get=lambda _: lambda function: function),
                "agent": lambda _: user, "store": SimpleNamespace(connect=connection),
                "CHAT_SCOPE": CHAT_SCOPE, "Request": Request, "Literal": Literal, "Query": Query,
                "datetime": datetime, "timezone": timezone, "fail": fail,
            }
            exec(compile(baseline, "<baseline-inbox>", "exec"), namespace)
            started = time.perf_counter()
            legacy = namespace["inbox"](None, **{key: value for key, value in options.items()
                                                if key not in {"pagination", "page_id", "if_none_match"}})
            results["baseline_archive_ms"] = round((time.perf_counter() - started) * 1000, 2)
            results["baseline_ref"] = args.baseline_ref
            results["baseline_query_sha256"] = hashlib.sha256(baseline.encode()).hexdigest()
            assert legacy["total"] == first["total"] and len(legacy["items"]) == 30
            captured = []
            execute = db.execute

            def trace(query, parameters=()):
                captured.append((query, parameters))
                return execute(query, parameters)

            db.execute = trace
            measure(db, page_id=deep)
            db.execute = execute
            query, values = next((query, values) for query, values in captured if "ORDER BY c.inbox_started_at" in query)
            with db:
                plan = db.execute("EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " + query, values).fetchone()[0]
            plan = json.loads(plan) if isinstance(plan, str) else plan

            def nodes(node):
                yield node
                for child in node.get("Plans", []):
                    yield from nodes(child)

            scans = [node for node in nodes(plan[0]["Plan"]) if node.get("Relation Name") == "chats"]
            assert scans and all(node["Actual Rows"] + node.get("Rows Removed by Filter", 0) < 1000 for node in scans)
            results["deep_chat_rows_visited"] = sum(node["Actual Rows"] + node.get("Rows Removed by Filter", 0) for node in scans)
            results["deep_index_names"] = [node.get("Index Name") for node in scans]
            for metric in ("archive", "deep_cursor", "search_literal"):
                assert results[metric]["p95_ms"] < 500, (metric, results[metric])
            assert results["unchanged"]["p95_ms"] < 100

            def concurrent_reader(_):
                connection = reader()
                try:
                    return [measure(connection)[0] for _ in range(5)]
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=8) as pool:
                parallel = [value for batch in pool.map(concurrent_reader, range(8)) for value in batch]
            results["concurrent_readers"] = {"readers": 8, "requests": len(parallel),
                                            "p95_ms": round(sorted(parallel)[math.ceil(len(parallel) * .95) - 1], 2)}
            print(json.dumps(results, indent=2), flush=True)
        finally:
            db.close()
    finally:
        if created:
            with engine.begin() as db:
                db.exec_driver_sql(f"DROP SCHEMA {quote_identifier(schema)} CASCADE")
        engine.dispose()


if __name__ == "__main__":
    main()
