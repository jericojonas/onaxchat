"""Inactivity timeouts per instance, setara menu Chat settings > Inactivity timeouts di LiveChat."""

from dataclasses import dataclass
import time

from database import PostgresConnection


TABLE = "chat_timeouts"
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS chat_timeouts ("
    "id INTEGER PRIMARY KEY CHECK (id = 1), "
    "first_response_enabled INTEGER NOT NULL, first_response_minutes INTEGER NOT NULL, "
    "inactive_enabled INTEGER NOT NULL, inactive_minutes INTEGER NOT NULL, "
    "close_enabled INTEGER NOT NULL, close_minutes INTEGER NOT NULL, "
    "updated_at REAL NOT NULL, updated_by TEXT REFERENCES agents(id))"
)
FIELDS = ("first_response_enabled", "first_response_minutes", "inactive_enabled", "inactive_minutes",
          "close_enabled", "close_minutes")
# Default sama dengan perilaku sebelum fitur ini: 1 menit transfer, 10 menit inactive, 60 menit tutup.
DEFAULTS = {"first_response_enabled": True, "first_response_minutes": 1,
            "inactive_enabled": True, "inactive_minutes": 10,
            "close_enabled": True, "close_minutes": 60}
MAX_MINUTES = 1440
# Horizon tindakan AI saat penutupan otomatis dimatikan: AI tidak meninjau chat idle tanpa batas.
MACHINE_HORIZON_SECONDS = 3600


@dataclass(frozen=True)
class Timeouts:
    first_response: int | None
    inactive: int | None
    close: int | None
    settings: dict

    @property
    def machine_close(self) -> int:
        return self.close or MACHINE_HORIZON_SECONDS

    @property
    def machine_first_response(self) -> int:
        return self.first_response or self.machine_close


def available(db) -> bool:
    if isinstance(db, PostgresConnection):
        return bool(db.execute("SELECT to_regclass('chat_timeouts') IS NOT NULL").fetchone()[0])
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_timeouts'").fetchone() is not None


def settings(db) -> dict:
    row = db.execute(f"SELECT {','.join(FIELDS)} FROM chat_timeouts WHERE id=1").fetchone() if available(db) else None
    if row is None:
        return dict(DEFAULTS)
    return {name: bool(row[name]) if name.endswith("_enabled") else int(row[name]) for name in FIELDS}


def load(db) -> Timeouts:
    values = settings(db)
    seconds = {key: values[f"{key}_minutes"] * 60 if values[f"{key}_enabled"] else None
               for key in ("first_response", "inactive", "close")}
    return Timeouts(seconds["first_response"], seconds["inactive"], seconds["close"], values)


def validate(values: dict) -> dict:
    if set(values) != set(FIELDS):
        raise ValueError("Pengaturan timeout tidak lengkap.")
    cleaned = {}
    for name in FIELDS:
        value = values[name]
        if name.endswith("_enabled"):
            if not isinstance(value, bool):
                raise ValueError("Status aktif timeout harus true/false.")
        elif type(value) is not int or not 1 <= value <= MAX_MINUTES:
            raise ValueError(f"Menit timeout harus 1-{MAX_MINUTES}.")
        cleaned[name] = value
    if (cleaned["inactive_enabled"] and cleaned["close_enabled"]
            and cleaned["close_minutes"] <= cleaned["inactive_minutes"]):
        raise ValueError("Batas tutup chat harus lebih lama dari batas inactive.")
    return cleaned


def save(db, values: dict, agent_id: str) -> dict:
    cleaned = validate(values)
    if not available(db):
        raise LookupError("Tabel pengaturan timeout belum dimigrasikan pada database ini.")
    db.execute(
        f"INSERT INTO chat_timeouts (id,{','.join(FIELDS)},updated_at,updated_by) VALUES (1,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET " + ",".join(f"{name}=excluded.{name}" for name in FIELDS) +
        ",updated_at=excluded.updated_at,updated_by=excluded.updated_by",
        (*(int(cleaned[name]) for name in FIELDS), time.time(), agent_id))
    return cleaned


def minutes_text(seconds: int) -> str:
    return f"{seconds // 60} menit"
