import json
import re
from urllib.parse import urlsplit

import httpx

from storage import Store
from widget_forms import embed_origins


SOURCE = "https://raw.githubusercontent.com/gaji138top/lockdown/main/brand.txt"
MAX_BYTES = 64 * 1024
DOMAIN_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS widget_domain_sync ("
    "widget_id TEXT PRIMARY KEY REFERENCES widgets(id) ON DELETE CASCADE, "
    "managed_origins TEXT NOT NULL)"
)


def parse_domains(content: bytes) -> set[str]:
    if len(content) > MAX_BYTES:
        raise ValueError("Feed domain lebih dari 64 KiB.")
    origins = set()
    for line in content.decode("utf-8-sig").splitlines():
        domain = line.strip()
        if not domain or domain.startswith("#"):
            continue
        if ("/" in domain or ":" in domain or "." not in domain
                or re.fullmatch(r"[0-9.]+", domain)):
            raise ValueError(f"Feed harus berisi hostname DNS saja: {domain!r}")
        origins.update(embed_origins(["https://" + domain]))
    if not origins:
        raise ValueError("Feed domain kosong; konfigurasi terakhir dipertahankan.")
    return origins


def fetch_domains() -> set[str]:
    content = bytearray()
    with httpx.stream("GET", SOURCE, timeout=20, follow_redirects=False) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            content.extend(chunk)
            if len(content) > MAX_BYTES:
                raise ValueError("Feed domain lebih dari 64 KiB.")
    return parse_domains(bytes(content))


def synchronize(store: Store, origins: set[str], *, dry_run: bool = False) -> dict:
    if not origins:
        raise ValueError("Feed domain kosong.")
    with store.connect() as db:
        db.begin_write()
        if store.postgres_config is None:
            db.execute(DOMAIN_SCHEMA)
        managed = {row["widget_id"]: set(json.loads(row["managed_origins"]))
                   for row in db.execute("SELECT * FROM widget_domain_sync")}
        current = {row["widget_id"]: set(json.loads(row["embed_origins"]))
                   for row in db.execute("SELECT widget_id,embed_origins FROM widget_options")}
        widgets = {key for key, values in current.items() if values} | set(managed)
        if not widgets:
            raise ValueError("Tidak ada widget dengan Trusted domains yang sudah dikonfigurasi.")
        owners: dict[str, set[str]] = {}
        for widget_id in widgets:
            for origin in current.get(widget_id, set()) | managed.get(widget_id, set()):
                owners.setdefault(origin, set()).add(widget_id)
        assigned: dict[str, set[str]] = {widget_id: set() for widget_id in widgets}
        unmapped, ambiguous = [], []
        for origin in sorted(origins):
            hostname = urlsplit(origin).hostname
            if hostname is None:
                raise ValueError("Origin feed tidak mempunyai hostname.")
            hostname = hostname.removeprefix("www.")
            candidates = owners.get(origin, set()) | {
                widget_id for widget_id in widgets
                if re.fullmatch(re.escape(widget_id) + r"[a-z0-9-]*\.[a-z][a-z0-9-]*", hostname)
            }
            if len(candidates) == 1:
                assigned[next(iter(candidates))].add(origin)
            elif candidates:
                ambiguous.append(origin)
            else:
                unmapped.append(origin)
        changes = {}
        for widget_id in sorted(widgets):
            selected = assigned[widget_id]
            if not selected:
                if widget_id in managed:
                    raise ValueError(f"Feed tidak lengkap: tidak ada domain untuk {widget_id}.")
                continue
            previous = current.get(widget_id, set())
            known = managed.get(widget_id, set())
            target = (previous - known) | selected | (previous & set(ambiguous))
            target = set(embed_origins(sorted(target)))
            changes[widget_id] = {"added": sorted(target - previous),
                                  "removed": sorted(previous - target), "total": len(target)}
            db.execute("UPDATE widget_options SET embed_origins=? WHERE widget_id=?",
                       (json.dumps(sorted(target)), widget_id))
            db.execute(
                "INSERT INTO widget_domain_sync VALUES (?,?) ON CONFLICT(widget_id) "
                "DO UPDATE SET managed_origins=excluded.managed_origins",
                (widget_id, json.dumps(sorted(known | selected))),
            )
        if not changes:
            raise ValueError("Tidak ada domain feed yang cocok dengan widget instance ini.")
        if dry_run:
            db.rollback()
    return {"source": SOURCE, "dry_run": dry_run, "widgets": changes,
            "skipped_unmapped": unmapped, "skipped_ambiguous": ambiguous}
