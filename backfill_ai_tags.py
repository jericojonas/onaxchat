"""Backfill verified machine-response tags on an existing HA database."""

import argparse
from pathlib import Path
import time

from database import connect_postgres


def backfill_batch(db, cursor, limit):
    db.begin_write()
    rows = db.execute(
        "SELECT r.chat_id,r.thread_id,r.principal,r.request_id,e.kind,e.private,e.author_id "
        "FROM requests r JOIN events e ON e.id=r.event_id AND e.chat_id=r.chat_id "
        "AND e.thread_id=r.thread_id "
        "WHERE (r.chat_id,r.thread_id,r.principal,r.request_id)>(?,?,?,?) "
        "ORDER BY r.chat_id,r.thread_id,r.principal,r.request_id LIMIT ?",
        (*cursor, limit),
    ).fetchall()
    inserted = 0
    for row in rows:
        if (row["kind"] == "message" and not row["private"] and row["author_id"]
                and row["principal"] == "machine:" + row["author_id"]):
            inserted += db.execute(
                "INSERT INTO thread_tags(thread_id,chat_id,tag) VALUES (?,?,'ai') ON CONFLICT DO NOTHING",
                (row["thread_id"], row["chat_id"]),
            ).rowcount
    if not rows:
        return cursor, 0, 0
    last = rows[-1]
    return tuple(last[key] for key in ("chat_id", "thread_id", "principal", "request_id")), len(rows), inserted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-config", required=True, type=Path)
    parser.add_argument("--apply", required=True, action="store_true")
    parser.add_argument("--batch-size", type=int, default=200)
    args = parser.parse_args()
    if not args.postgres_config.is_absolute():
        parser.error("--postgres-config wajib path absolut")
    if not 1 <= args.batch_size <= 500:
        parser.error("--batch-size harus antara 1 dan 500")
    cursor = ("", "", "", "")
    scanned = inserted = batches = 0
    while True:
        db = connect_postgres(args.postgres_config)
        try:
            with db:
                cursor, count, added = backfill_batch(db, cursor, args.batch_size)
        finally:
            db.close()
        scanned += count
        inserted += added
        if not count:
            break
        batches += 1
        if batches % 100 == 0:
            print(f"Backfill berjalan: {scanned} request diperiksa, {inserted} tag ditambahkan.", flush=True)
        time.sleep(0.05)
    print(f"Backfill selesai: {scanned} request diperiksa, {inserted} tag ditambahkan.")


if __name__ == "__main__":
    main()
