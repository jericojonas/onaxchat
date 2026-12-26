"""Determine the database used by a running, instance-specific chat service."""

import os
from pathlib import Path
import re
import subprocess


LIVE_APP = Path("/opt/chat-platform")
RELEASES = Path("/opt/chat-platform-ha/runtime-releases")


def _runtime(service: str, *, app_directory: bool) -> tuple[Path | None, list[str]]:
    def main_pid() -> str:
        return subprocess.check_output(
            ["systemctl", "show", service, "--property=MainPID", "--value"], text=True).strip()

    pid = main_pid()
    if not pid.isdecimal() or int(pid) <= 0:
        raise RuntimeError("Backend chat tidak berjalan; backend aktif tidak dapat dipastikan.")
    environment = (Path("/proc") / pid / "environ").read_bytes().split(b"\0")
    directory = (Path("/proc") / pid / "cwd").resolve(strict=True) if app_directory else None
    if main_pid() != pid:
        raise RuntimeError("Backend chat berubah saat memeriksa konfigurasi; coba lagi.")
    if directory is not None and directory != LIVE_APP:
        if (directory.parent.parent != RELEASES or directory.name != "app"
                or not re.fullmatch(r"[0-9a-f]{64}", directory.parent.name)):
            raise RuntimeError("Direktori aplikasi backend aktif tidak dikenal.")
    values = [entry.partition(b"=")[2] for entry in environment
              if entry.startswith(b"CHAT_POSTGRES_CONFIG=")]
    if not values:
        return directory, []
    if len(values) != 1:
        raise RuntimeError("Konfigurasi backend chat tidak tunggal.")
    value = os.fsdecode(values[0])
    if not value or not Path(value).is_absolute():
        raise RuntimeError("Konfigurasi PostgreSQL backend chat bukan path absolut.")
    return directory, ["--postgres-config", value]


def backend_options(service: str) -> list[str]:
    return _runtime(service, app_directory=False)[1]


def backend_runtime(service: str) -> tuple[Path, list[str]]:
    directory, options = _runtime(service, app_directory=True)
    if directory is None:
        raise RuntimeError("Direktori aplikasi backend tidak tersedia.")
    return directory, options
