"""Setup dan start untuk docker compose (lihat DOCKER.md).

`init` dijalankan sekali sebagai root: menyiapkan volume data, database lokasi IP, dan admin pertama.
`serve` menjalankan aplikasi di loopback untuk cloudflared yang berbagi jaringan,
atau di jaringan Docker bila CHAT_TRUSTED_PROXY_IPS diisi (tunnel bersama).
"""
import gzip
import os
import secrets
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

DATA = Path(__file__).parent / "data"
APP_UID = 1000
GEOIP_MAX_AGE_SECONDS = 35 * 24 * 3600


def download_geoip(target):
    if target.exists() and time.time() - target.stat().st_mtime < GEOIP_MAX_AGE_SECONDS:
        return
    this_month = date.today().replace(day=1)
    partial = target.with_suffix(".part")
    # Rilis bulan berjalan bisa belum terbit pada awal bulan.
    for month in (this_month, this_month - timedelta(days=1)):
        url = f"https://download.db-ip.com/free/dbip-city-lite-{month:%Y-%m}.mmdb.gz"
        try:
            request = Request(url, headers={"User-Agent": "onaxchat-setup"})
            with urlopen(request, timeout=60) as response, gzip.open(response) as source:
                with partial.open("wb") as output:
                    shutil.copyfileobj(source, output)
            partial.replace(target)
            print(f"Database lokasi IP terpasang: {url}")
            return
        except (OSError, EOFError) as exc:
            partial.unlink(missing_ok=True)
            print(f"Gagal mengunduh {url}: {exc}", file=sys.stderr)
    print("Perkiraan lokasi IP memakai database lama atau nonaktif.", file=sys.stderr)


def ensure_admin(data):
    """Buat admin pertama bila belum ada. Password acak disimpan di file, tidak dicetak ke log."""
    from storage import Store

    store = Store(data / "chat.sqlite3")
    with store.connect() as db:
        if db.execute("SELECT 1 FROM agents WHERE role='admin' LIMIT 1").fetchone():
            return
    name = os.environ.get("CHAT_ADMIN_NAME") or "admin"
    password = os.environ.get("CHAT_ADMIN_PASSWORD")
    generated = not password
    if generated:
        password = secrets.token_urlsafe(18)
    # Tanpa grup, admin tidak bisa menerima chat.
    groups = [group["id"] for group in store.groups()]
    store.create_agent(name, password, role="admin", groups=groups)
    if generated:
        secret_file = data / "initial-admin-password.txt"
        secret_file.touch(mode=0o600)
        secret_file.write_text(password + "\n", encoding="utf-8")
        print(f"Admin '{name}' dibuat. Password ada di data/{secret_file.name}")
    else:
        print(f"Admin '{name}' dibuat dengan password dari .env")


def init():
    DATA.mkdir(exist_ok=True)
    download_geoip(DATA / "dbip-city-lite.mmdb")
    ensure_admin(DATA)
    for path in (DATA, *DATA.rglob("*")):
        os.chown(path, APP_UID, APP_UID)


def serve():
    geoip = DATA / "dbip-city-lite.mmdb"
    if geoip.exists():
        os.environ.setdefault("CHAT_GEOIP_DATABASE", str(geoip))
    # --no-proxy-headers: aplikasi memvalidasi header Cloudflare sendiri dan memeriksa IP peer asli.
    # Di luar loopback hanya untuk tunnel bersama; aplikasi tetap menolak peer selain proxy tepercaya.
    host = "0.0.0.0" if os.environ.get("CHAT_TRUSTED_PROXY_IPS") else "127.0.0.1"
    os.execvp("uvicorn", ["uvicorn", "app:app", "--host", host, "--port", "8000",
                          "--no-proxy-headers"])


if __name__ == "__main__":
    {"init": init, "serve": serve}[sys.argv[1]]()
