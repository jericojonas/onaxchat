"""Persiapan sekali jalan untuk docker compose: volume data dan database DB-IP City Lite."""
import gzip
import os
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

DATABASE = Path("/geoip/dbip-city-lite.mmdb")
SESSIONS = Path("/demo/sessions")
MAX_AGE_SECONDS = 35 * 24 * 3600


def download(month):
    url = f"https://download.db-ip.com/free/dbip-city-lite-{month:%Y-%m}.mmdb.gz"
    partial = DATABASE.with_suffix(".part")
    request = Request(url, headers={"User-Agent": "onaxchat-demo-setup"})
    with urlopen(request, timeout=60) as response, gzip.open(response) as source:
        with partial.open("wb") as target:
            shutil.copyfileobj(source, target)
    partial.chmod(0o644)
    partial.replace(DATABASE)
    print(f"Database lokasi IP terpasang: {url}")


def main():
    SESSIONS.mkdir(parents=True, exist_ok=True)
    for path in (SESSIONS.parent, SESSIONS):
        os.chown(path, 1000, 1000)
    if DATABASE.exists() and time.time() - DATABASE.stat().st_mtime < MAX_AGE_SECONDS:
        return 0
    this_month = date.today().replace(day=1)
    # Rilis bulan berjalan bisa belum terbit pada awal bulan.
    for month in (this_month, this_month - timedelta(days=1)):
        try:
            download(month)
            return 0
        except (OSError, EOFError) as exc:
            print(f"Gagal mengunduh database {month:%Y-%m}: {exc}", file=sys.stderr)
    if DATABASE.exists():
        print("Memakai database lokasi IP yang lama.", file=sys.stderr)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
