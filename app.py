import asyncio
import base64
import binascii
import hmac
import hashlib
import html
import http.client
import json
import logging
import os
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from ipaddress import IPv6Address, ip_address, ip_network
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pg8000.dbapi import InterfaceError
from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from starlette.concurrency import run_in_threadpool

from database import COMMITTED_WRITES, DatabaseUnavailable, LockUnavailable
from change_feed import ChangeFeed
from inbox import InvalidInboxCursor, page as inbox_page
from chat_ids import ChatIdentifier, LegacyChatIdentifiers, new_identifier, resolve_identifier, short_ids_enabled
from tags import available as tag_available, catalog as tag_catalog, normalize_tag, register_tag
from general_scope import GENERAL
from storage import DEFAULT_CATEGORIES, LoginLimited, Store, digest, now
from reports import ReportLimitExceeded, build_report
from report_export import export_report
from visitor import VisitContext, connection_info, redacted_url
from geolocation import GeoLocator
from widget_forms import form_answers
from access_restrictions import AccessConflict, AccessRestrictions, Cloudflare, CloudflareError, agent_path
from office_enrollment import issue_browser_code, load_issuer_key
from worker_state import WORKER_STATE_NAMES, machine_lease_seconds, shared_control_enabled, worker_enabled
import chat_timeouts
import employee_hybrid
import group_archive
import knowledge_base
import ai_agent_settings
import ai_provider_probe
import ai_roster
import ai_settings
import ai_vault
import harness


ROOT = Path(__file__).parent
_LOGGER = logging.getLogger(__name__)
MAX_ATTACHMENT = 10 * 1024 * 1024
REACTION_EMOJIS = ("👍", "❤️", "😂", "😮", "😢", "🙏", "🎉")
ONLINE_SECONDS = 60
RESPONSE_COOLDOWN_SECONDS = 120
# Ambang idle protokol penutupan AI (tutup tanpa pertanyaan penutup), bukan setting Inactivity timeouts.
INACTIVE_SECONDS = 600
# Heartbeat status agen ditulis berkala, bukan tiap detik: setiap tulis memegang lock global
# selama commit sinkron ke replika, sehingga tulis per detik menahan kirim/tag/close.
STATUS_HEARTBEAT_SECONDS = 15
STATUS_GAP_SECONDS = 30
# Batas snapshot SSE pelanggan; JSON ASCII sehingga panjangnya sama dengan buffer 64 KB di klien.
STREAM_SNAPSHOT_LIMIT = 48000
# Typing mengalah ke penulis jauh sebelum deadlock_timeout PostgreSQL (1 detik); penulis hanya commit
# beberapa milidetik, jadi ulangan berikutnya biasanya langsung berhasil.
TYPING_LOCK_TIMEOUT_MS = 100
TYPING_LOCK_ATTEMPTS = 3
BACKUP_MAX_AGE_SECONDS = 30 * 3600
CHAT_SCOPE = "(?='admin' OR EXISTS (SELECT 1 FROM agent_groups WHERE agent_id=? AND brand=c.brand))"


class Login(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


class AccessPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    ips: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(max_length=100)
    revision: int = Field(ge=0)


class NewChat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand: str | None = None
    widget_id: str | None = None
    group_id: str | None = None
    name: str = Field(min_length=1, max_length=80)
    login_id: str = Field(min_length=1, max_length=100)
    category: str = Field(default="", max_length=80)
    visit: VisitContext | None = None
    answers: dict[str, str | bool] = Field(default_factory=dict, max_length=20)
    visitor_id: uuid.UUID | None = None
    visitor_token: str | None = Field(default=None, max_length=100)


class NewThread(NewChat):
    previous_thread_id: str = Field(min_length=1, max_length=36)


class GroupSettings(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class GroupDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    members: list[str] = Field(max_length=500)


class GroupLogoUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    photo: str = Field(min_length=1, max_length=6990508)


class KnowledgeProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(max_length=knowledge_base.MAX_CONTENT)
    base_revision: int = Field(ge=0)


class KnowledgeDocumentProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=knowledge_base.MAX_SOURCE_BYTES)
    base_revision: int = Field(ge=0)


class KnowledgeReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slot: int = Field(ge=1, le=3)
    provider: Literal["gemini", "openai", "qwen"]
    key: str = Field(default="", max_length=1024)
    token_id: str = Field(default="", max_length=64)


class WidgetSettings(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    greeting: str = Field(min_length=1, max_length=1000)
    welcome_message: str | None = Field(default=None, max_length=1000)
    group_id: str
    select_group: bool = False
    allowed_groups: list[str] = Field(default_factory=list, max_length=100)
    categories: list[str] = Field(max_length=20)
    category_required: bool = True
    form_fields: list[dict] = Field(default_factory=list, max_length=20)
    embed_origins: list[str] = Field(default_factory=list, max_length=30)


class AgentPolicy(BaseModel):
    groups: list[str] = Field(max_length=100)
    chat_limit: int = Field(ge=1, le=100)


class NewAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=12, max_length=256)
    groups: list[str] = Field(min_length=1, max_length=100)


class AgentPassword(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=12, max_length=256)


class OwnPassword(AgentPassword):
    current_password: str = Field(min_length=1, max_length=256)


class AgentRole(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["agent", "admin"]


class AgentProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str = Field(min_length=1, max_length=80)
    photo: str | None = Field(default=None, max_length=6990508)
    remove_photo: bool = False


class AgentSuspension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suspended: bool


class AgentStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["accepting", "not_accepting", "logged_out"]


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class TypingState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool
    text: str = Field(default="", max_length=4000)


class ReadState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: uuid.UUID


class ReactionState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    emoji: str = Field(min_length=1, max_length=8)
    active: bool


class MachineAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["reply", "handoff", "silent", "close", "hold"]
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    text: str = Field(default="", max_length=4000)
    note: str = Field(default="", max_length=4000)
    service_state: Literal["working", "waiting_customer", "waiting_system", "resolved"] | None = None
    handoff_template: str | None = Field(default=None, max_length=4000)


class HarnessRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_id: str = Field(min_length=1, max_length=100)
    arguments: dict = Field(default_factory=dict)
    consent: dict | None = None


class HarnessToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    revision: int = Field(ge=1)


class HarnessTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict = Field(default_factory=dict)


class MachinePresence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: uuid.UUID
    accepting: bool | None = None
    release: bool = False


class WorkerStateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    payload: str = Field(max_length=2 * 1024 * 1024)


class WorkerJournalAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: str = Field(max_length=200)
    actor_id: str = Field(min_length=1, max_length=100)
    group_id: str = Field(min_length=1, max_length=100)
    chat_id: ChatIdentifier
    thread_id: ChatIdentifier
    request_id: uuid.UUID
    action: Literal["reply", "handoff", "silent", "close", "hold"]
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    text: str = Field(default="", max_length=4000)
    note: str = Field(default="", max_length=4000)
    service_state: Literal["working", "waiting_customer", "waiting_system", "resolved"] | None = None
    handoff_template: str | None = Field(default=None, max_length=4000)


class WorkerJournalEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["primary", "auxiliary"]
    action: WorkerJournalAction


class WorkerJournalFinish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["done", "rejected"]


class CannedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)


class Transfer(BaseModel):
    agent_id: str | None = None
    group_id: str | None = None
    note: str = Field(default="", max_length=4000)
    owner_id: str | None = Field(default=None, min_length=1)


class SuperviseTakeover(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_id: str = Field(min_length=1)


class TagChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str = Field(min_length=1, max_length=70)
    active: bool


class TagCreate(BaseModel):
    name: str = Field(min_length=1, max_length=70)


class TagPolicy(BaseModel):
    remind: bool


class Whisper(Message):
    recipient_id: uuid.UUID


class VisitorRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visit: VisitContext


class VisitorUpdate(VisitorRegistration):
    token: str = Field(min_length=20, max_length=100)
    dismiss_invitation: bool = False
    chat_id: ChatIdentifier | None = None


class CannedImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_id: str
    scope: Literal["private", "shared"] = "private"
    items: list[dict[str, str]] = Field(min_length=1, max_length=200)


class InactivityTimeouts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    first_response_enabled: bool
    first_response_minutes: int
    inactive_enabled: bool
    inactive_minutes: int
    close_enabled: bool
    close_minutes: int


class EmployeeHybrid(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    base_revision: int


class Routing(BaseModel):
    accepting: bool


def fail(status, detail):
    raise HTTPException(status_code=status, detail=detail)


def clean(value, label):
    value = value.strip()
    if not value:
        fail(422, f"{label} wajib diisi")
    return value


def machine_conflict(code, detail):
    raise HTTPException(status_code=409, detail=detail, headers={"X-Machine-Conflict": code})


def validate_handoff_template(action):
    template = action.handoff_template
    if template is not None and (action.action != "handoff" or action.text or "{nama}" not in template):
        fail(422, "Templat handoff memerlukan aksi handoff, slot {nama}, dan teks kosong")


IPV4_PROBE_PATH = re.compile(r"/api/customer/chats/[^/]+/ipv4")


def ipv4_probe_cors(origin):
    return {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": "authorization, x-requested-with",
            "Access-Control-Max-Age": "600", "Vary": "Origin"}


CLOSING_PROMPT_NOTE = "native-closing-v1"
CLOSING_PROMPT_MARKER = "native-closing-v1:"


def machine_closing_prompt_is_latest(db, chat, agent_id):
    last = db.execute(
        "SELECT id,author_id FROM events WHERE thread_id=? AND private=0 "
        "AND kind IN ('message','file','filled_form') ORDER BY rowid DESC LIMIT 1",
        (chat["current_thread_id"],)).fetchone()
    return bool(last and last["author_id"] == agent_id and db.execute(
        "SELECT 1 FROM events WHERE thread_id=? AND kind='system' AND private=1 AND content=?",
        (chat["current_thread_id"], CLOSING_PROMPT_MARKER + last["id"])).fetchone()
        and db.execute("SELECT 1 FROM requests WHERE event_id=? AND principal=?",
                       (last["id"], "machine:" + agent_id)).fetchone())


def event(db, chat_id, author, kind, content, private=False, agent_response=False, *, author_id=None):
    event_id = str(uuid.uuid4())
    timestamp = now()
    sender_role = "system" if kind in {"system", "welcome"} else "agent" if agent_response or private else "customer"
    chat = db.execute("SELECT current_thread_id,customer_id,agent_id FROM chats WHERE id=?", (chat_id,)).fetchone()
    if sender_role == "customer":
        author_id = chat["customer_id"]
    elif sender_role == "agent":
        author_id = author_id or chat["agent_id"]
        staff = db.execute("SELECT name,display_name,role FROM agents WHERE id=?", (author_id,)).fetchone()
        if staff["display_name"] and author == staff["name"]:
            author = staff["display_name"]
        if staff["role"] == "bot":
            sender_role = "bot"
    db.execute("INSERT INTO events (id, chat_id, author, kind, content, private, created_at, sender_role, "
               "thread_id,author_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (event_id, chat_id, author, kind, content, int(private), timestamp, sender_role,
                chat["current_thread_id"], author_id))
    db.execute("UPDATE chats SET updated_at=? WHERE id=?", (timestamp, chat_id))
    if kind in {"message", "file"} and not private:
        db.execute("DELETE FROM chat_typing WHERE thread_id=? AND actor_id=?",
                   (chat["current_thread_id"], author_id))
        if agent_response:
            db.execute("DELETE FROM handoff_waits WHERE thread_id=?", (chat["current_thread_id"],))
        db.execute(
            "UPDATE chats SET last_message_at=?, status=CASE WHEN status='inactive' THEN 'active' "
            "ELSE status END, first_response_at=CASE WHEN ? THEN COALESCE(first_response_at, ?) "
            "ELSE first_response_at END WHERE id=?",
            (time.time(), agent_response, time.time(), chat_id),
        )
    return event_id


def attachment_type(data, *, allow_video=False):
    if data.startswith((b"%PDF-1.", b"%PDF-2.")):
        if not data[-1024:].rstrip().endswith(b"%%EOF"):
            fail(415, "Dokumen PDF tidak lengkap atau tidak valid")
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if allow_video:
        if len(data) >= 16 and data[4:8] == b"ftyp":
            size = int.from_bytes(data[:4], "big")
            brand = bytes(data[8:12])
            if 16 <= size <= min(len(data), 4096) and size % 4 == 0:
                if brand == b"qt  ":
                    return "video/quicktime"
                if brand in {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"MSNV", b"dash"}:
                    return "video/mp4"
        if data[:4] == b"\x1a\x45\xdf\xa3" and b"\x42\x82\x84webm" in data[4:4096]:
            return "video/webm"
        fail(415, "Hanya gambar PNG, JPEG, WebP, PDF, atau video MP4, MOV, WebM yang didukung.")
    fail(415, "Hanya gambar PNG, JPEG, WebP, atau PDF yang didukung")


def request_key(request):
    key = request.headers.get("idempotency-key", "")
    try:
        return str(uuid.UUID(key))
    except ValueError:
        fail(422, "Idempotency-Key UUID wajib untuk pengiriman")


def previous_request(db, chat_id, principal, key, fingerprint):
    row = db.execute(
        "SELECT fingerprint, event_id FROM requests WHERE chat_id=? AND principal=? AND request_id=? "
        "AND thread_id=(SELECT current_thread_id FROM chats WHERE id=chat_id)",
        (chat_id, principal, key),
    ).fetchone()
    if row and row["fingerprint"] != fingerprint:
        fail(409, "Idempotency-Key sudah digunakan untuk isi yang berbeda")
    return row["event_id"] if row else None


def remember_request(db, chat_id, principal, key, fingerprint, event_id):
    db.execute("INSERT INTO requests (chat_id,thread_id,principal,request_id,fingerprint,event_id) "
               "SELECT ?,current_thread_id,?,?,?,? FROM chats WHERE id=?",
               (chat_id, principal, key, fingerprint, event_id, chat_id))


def current_thread(db, chat, request):
    expected = request.headers.get("x-chat-thread")
    sequence = db.execute("SELECT sequence FROM threads WHERE id=?", (chat["current_thread_id"],)).fetchone()[0]
    if expected != chat["current_thread_id"] and (expected is not None or sequence > 1):
        fail(409, "Thread berubah atau X-Chat-Thread belum diberikan; muat ulang percakapan sebelum bertindak")


def finish_thread(db, chat):
    db.execute("DELETE FROM chat_typing WHERE thread_id=?", (chat["current_thread_id"],))
    db.execute("DELETE FROM handoff_waits WHERE thread_id=?", (chat["current_thread_id"],))
    db.execute("UPDATE chats SET status='closed',routing_humans_only=0 WHERE id=?", (chat["id"],))
    db.execute("UPDATE threads SET closed_at=?,agent_id=? WHERE id=?",
               (now(), chat["agent_id"], chat["current_thread_id"]))


def online(db, agent_id, group_id=None):
    if not db.execute("SELECT 1 FROM agents WHERE id=? AND suspended=0", (agent_id,)).fetchone():
        return False
    if db.execute("SELECT 1 FROM machine_presence WHERE agent_id=?", (agent_id,)).fetchone():
        return db.execute(
            "SELECT 1 FROM machine_presence_grants WHERE agent_id=? AND expires_at>? AND last_seen>? "
            "AND (CAST(? AS TEXT) IS NULL OR group_id=?) LIMIT 1",
            (agent_id, time.time(), time.time() - machine_lease_seconds(db), group_id, group_id),
        ).fetchone() is not None
    return db.execute(
        "SELECT 1 FROM sessions WHERE agent_id=? AND expires>? AND last_seen>? LIMIT 1",
        (agent_id, time.time(), time.time() - ONLINE_SECONDS),
    ).fetchone() is not None


def can_access(db, user, brand):
    return bool(db.execute("SELECT 1 FROM agents WHERE id=? AND suspended=0", (user["id"],)).fetchone()) and (
        user["role"] == "admin" or db.execute(
        "SELECT 1 FROM agent_groups WHERE agent_id=? AND brand=?", (user["id"], brand)
    ).fetchone() is not None)


def has_capacity(db, user):
    count = db.execute("SELECT COUNT(*) FROM chats WHERE agent_id=? AND status='active'",
                       (user["id"],)).fetchone()[0]
    return count < user["chat_limit"]


def assign(db, chat, user, timestamp, description):
    db.execute("DELETE FROM handoff_waits WHERE thread_id=?", (chat["current_thread_id"],))
    inactive = chat_timeouts.load(db).inactive
    status = "inactive" if inactive and timestamp - chat["last_message_at"] >= inactive else "active"
    db.execute("UPDATE chats SET status=?, agent_id=?, assigned_at=?,routing_humans_only=0 WHERE id=?",
               (status, user["id"], timestamp, chat["id"]))
    db.execute("UPDATE agents SET last_assigned_at=? WHERE id=?", (timestamp, user["id"]))
    return event(db, chat["id"], "Sistem", "system", description)


# AI karyawan yang hidup baru terlambat setelah pesan/file pelanggan (bukan form pre-chat) melewati batas, sehingga
# worker tidak perlu mengirim pesan tunggu ke pelanggan yang belum menulis. AI mati/tanpa presence tetap memakai
# waktu penugasan. Parameter: last_seen batas lease, waktu sekarang, batas waktu pesan pelanggan (epoch).
LIVE_MACHINE_CUSTOMER_CLOCK = (
    "EXISTS (SELECT 1 FROM machine_presence_grants g WHERE g.agent_id={chat}.agent_id "
    "AND g.group_id={chat}.brand AND g.last_seen>? AND g.expires_at>?) "
    "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.thread_id={chat}.current_thread_id AND e.private=0 "
    "AND e.sender_role='customer' AND e.kind IN ('message','file') AND julianday(e.created_at)<=julianday(?))")


def customer_clock_params(db, timestamp, limit):
    return (timestamp - machine_lease_seconds(db), timestamp,
            datetime.fromtimestamp(timestamp - limit, timezone.utc).isoformat())


FIRST_RESPONSE_TIMEOUTS = (
    "SELECT * FROM chats WHERE status IN ('active', 'inactive') "
    "AND first_response_at IS NULL AND assigned_at<=? "
    "AND NOT EXISTS (SELECT 1 FROM handoff_waits h WHERE h.thread_id=chats.current_thread_id) "
    "AND NOT EXISTS (SELECT 1 FROM machine_turns m JOIN machine_presence_grants g "
    "ON g.agent_id=m.agent_id AND g.group_id=chats.brand "
    "WHERE m.thread_id=chats.current_thread_id AND m.agent_id=chats.agent_id "
    "AND g.last_seen>? AND g.expires_at>?) "
    "AND NOT (" + LIVE_MACHINE_CUSTOMER_CLOCK.format(chat="chats") + ")")
HANDOFF_WAITING_CHATS = (
    "SELECT c.* FROM handoff_waits h JOIN chats c ON c.current_thread_id=h.thread_id "
    "JOIN events e ON e.id=h.event_id "
    "WHERE c.status IN ('active','inactive') AND c.agent_id=h.agent_id "
    "ORDER BY e.rowid")
QUEUED_CHATS = ("SELECT c.* FROM chats c JOIN threads t ON t.id=c.current_thread_id "
                "WHERE c.status='queued' ORDER BY t.created_at,c.id")


def agent_status_change(db, person, timestamp):
    """Return (None|'insert'|'touch', previous row, insert values) for the agent status history."""
    state = (int(online(db, person["id"])), person["accepting"])
    groups = [row[0] for row in db.execute(
        "SELECT brand FROM agent_groups WHERE agent_id=? ORDER BY brand", (person["id"],))]
    group_ids = json.dumps(groups)
    ready_groups = json.dumps([group for group in groups if state[1] and online(db, person["id"], group)])
    observed = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    previous = db.execute("SELECT * FROM agent_status_history WHERE agent_id=? "
                          "ORDER BY id DESC LIMIT 1", (person["id"],)).fetchone()
    values = (person["id"], *state, observed, group_ids, ready_groups)
    age = (timestamp - datetime.fromisoformat(previous["observed_until"]).timestamp()
           if previous and previous["observed_until"] else None)
    if (previous is None or (previous["online"], previous["accepting"]) != state
            or previous["group_ids"] != group_ids or previous["ready_groups"] != ready_groups
            or age is None or age > STATUS_GAP_SECONDS):
        return "insert", previous, values
    return ("touch" if age >= STATUS_HEARTBEAT_SECONDS else None), previous, values


def available_agent(db, chat, timestamp, *, humans_only=False, prefer_ai=True):
    active_chats = "(SELECT COUNT(*) FROM chats c WHERE c.agent_id=a.id AND c.status='active')"
    return db.execute(
        "SELECT a.id, COALESCE(NULLIF(a.display_name,''),a.name) AS name, "
        f"{active_chats} AS active_chats FROM agents a "
        "JOIN agent_groups g ON g.agent_id=a.id "
        f"WHERE g.brand=? AND a.accepting=1 AND a.suspended=0 AND {active_chats}<a.chat_limit "
        + ("AND a.role IN ('agent','admin') AND a.ai_identity=0 " if humans_only else "") +
        "AND (EXISTS (SELECT 1 FROM machine_presence_grants p WHERE p.agent_id=a.id AND p.group_id=g.brand "
        "AND p.expires_at>? AND p.last_seen>?) OR "
        "(a.ai_identity=0 AND NOT EXISTS (SELECT 1 FROM machine_presence p WHERE p.agent_id=a.id) "
        "AND EXISTS (SELECT 1 FROM sessions s WHERE s.agent_id=a.id AND s.expires>? AND s.last_seen>?))) "
        "AND NOT EXISTS (SELECT 1 FROM response_timeouts t "
        "WHERE t.chat_id=? AND t.agent_id=a.id AND t.retry_at>?) "
        "ORDER BY " + ("CASE WHEN a.role='bot' OR a.ai_identity=1 THEN 0 ELSE 1 END, " if prefer_ai else "") +
        "active_chats, a.last_assigned_at, a.id LIMIT 1",
        (chat["brand"], timestamp, timestamp - machine_lease_seconds(db),
         timestamp, timestamp - ONLINE_SECONDS, chat["id"], timestamp),
    ).fetchone()


def machine_revision(db, chat):
    latest = db.execute("SELECT id FROM events WHERE thread_id=? ORDER BY rowid DESC LIMIT 1",
                        (chat["current_thread_id"],)).fetchone()
    return digest(json.dumps([
        chat["brand"], chat["current_thread_id"], chat["agent_id"], chat["assigned_at"],
        chat["status"], latest["id"] if latest else None,
    ], separators=(",", ":")))


def create_app(path, *, public_origin: str | None = None, allowed_ips: tuple[str, ...] = (),
               postgres_config: Path | None = None,
               customer_alias_origins: tuple[str, ...] = (),
               monitor_ip: str | None = None, monitor_backup_marker: Path | None = None,
               access_cloudflare: Cloudflare | None = None, office_issuer_key: str | None = None,
               public_customers: bool = False, trusted_proxy_ips: tuple[str, ...] = (),
               ipv4_edge_origin: str | None = None, ipv4_edge_key: str = "",
               knowledge_enabled: bool = False, knowledge_source: Path | None = None,
               knowledge_document_enabled: bool = False,
               knowledge_source_family: str | None = None, ai_settings_key: bytes | None = None,
               ai_settings_admin_enabled: bool = True, ai_legacy_keys: dict[str, str] | None = None,
               ai_legacy_models: dict[str, str] | None = None,
               multi_ai_enabled: bool = False, media_only: bool = False,
               ai_qwen_enabled: bool = False, employee_hybrid_key: str | None = None,
               ai_vault_enabled: bool = False, harness_enabled: bool = False,
               ai_qwen_owner_enabled: bool = False, harness_transport=None):
    if employee_hybrid_key is not None and len(employee_hybrid_key) < 32:
        raise ValueError("Kunci toggle hybrid minimal 32 karakter.")
    if knowledge_document_enabled and not knowledge_enabled:
        raise ValueError("Dokumen KB utama memerlukan Knowledge Base yang aktif.")
    if ai_settings_key is not None and not knowledge_enabled:
        raise ValueError("Setup AI memerlukan Knowledge Base dan owner yang aktif.")
    if multi_ai_enabled and ai_settings_key is None:
        raise ValueError("Multiagen memerlukan Setup AI dan kunci enkripsi.")
    if ai_vault_enabled and ai_settings_key is None:
        raise ValueError("Vault AI memerlukan Setup AI dan kunci enkripsi.")
    if harness_enabled and ai_settings_key is None:
        raise ValueError("Harness AI memerlukan Setup AI dan kunci enkripsi.")
    if ai_legacy_keys and (ai_settings_key is None or set(ai_legacy_keys) - {"gemini", "openai"}):
        raise ValueError("Token legacy hanya dapat dipakai untuk katalog Setup AI.")
    legacy_keys = dict(ai_legacy_keys or {})
    if ai_legacy_models and (set(ai_legacy_models) - {"gemini", "openai"} or any(
            not ai_settings.MODEL_NAME.fullmatch(model) for model in ai_legacy_models.values())):
        raise ValueError("Model legacy Setup AI tidak valid.")
    legacy_models = dict(ai_legacy_models or {})
    ai_config = ai_settings.AISettings(ai_settings_key) if ai_settings_key is not None else None
    if ((knowledge_source is None) != (knowledge_source_family is None)
            or (knowledge_source is not None and not knowledge_source.is_absolute())
            or (knowledge_source_family is not None and knowledge_source_family not in {"workspace_b", "workspace_a"})
            or (knowledge_source is not None and (knowledge_source.name != "knowledge.md"
                                                  or knowledge_source.parent.name != knowledge_source_family))):
        raise ValueError("Sumber KB memerlukan path absolut instances/<keluarga>/knowledge.md dan keluarga valid.")
    public_host = None
    ipv4_edge_host = None
    customer_alias_hosts = set()
    customer_origins: set[str] = set()
    networks = tuple(ip_network(value) for value in allowed_ips)
    monitor_address = ip_address(monitor_ip) if monitor_ip is not None else None
    if monitor_address is not None and (public_origin is None or not monitor_address.is_global):
        raise ValueError("Monitor memerlukan origin staging dan satu IP publik")
    if monitor_backup_marker is not None and monitor_address is None:
        raise ValueError("Monitor backup memerlukan IP monitor")
    if ipv4_edge_origin is not None:
        if public_origin is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ipv4_edge_key):
            raise ValueError("Gateway IPv4 memerlukan origin publik dan key terpisah yang valid")
    elif ipv4_edge_key:
        raise ValueError("Key gateway IPv4 memerlukan origin gateway")
    if public_origin is not None:
        hosts = []
        origins = (public_origin, *customer_alias_origins)
        if ipv4_edge_origin is not None:
            origins += (ipv4_edge_origin,)
        for origin in origins:
            parsed = HttpUrl(origin)
            hostname = urlsplit(origin).hostname
            if (parsed.scheme != "https" or origin != f"https://{hostname}"
                    or str(parsed) != origin + "/"
                    or hostname in {"localhost", "127.0.0.1", "::1"}):
                raise ValueError("Origin staging harus https://hostname tanpa port, path, atau kredensial")
            if hostname in hosts:
                raise ValueError("Hostname publik dan alias pelanggan tidak boleh duplikat")
            hosts.append(hostname)
        public_host = hosts[0]
        customer_alias_hosts = set(hosts[1:1 + len(customer_alias_origins)])
        customer_origins = {public_origin, *customer_alias_origins}
        if ipv4_edge_origin is not None:
            ipv4_edge_host = hosts[-1]
        if not networks or any(network.prefixlen == 0 for network in networks):
            raise ValueError("Staging memerlukan allowlist IP eksplisit, bukan seluruh internet")
    elif networks:
        raise ValueError("Allowlist IP memerlukan origin staging HTTPS")
    elif customer_alias_origins:
        raise ValueError("Alias pelanggan memerlukan origin publik HTTPS")
    elif public_customers:
        raise ValueError("Chat pelanggan publik memerlukan origin publik HTTPS")
    trusted_proxies = {ip_address(value) for value in trusted_proxy_ips}
    if trusted_proxies and (public_origin is None or any(proxy.is_global for proxy in trusted_proxies)):
        raise ValueError("Proxy tepercaya memerlukan origin publik dan IP jaringan privat")
    proxy_hosts = {str(proxy) for proxy in trusted_proxies}
    geoip_path = os.environ.get("CHAT_GEOIP_DATABASE")
    geolocator = GeoLocator(Path(geoip_path) if geoip_path else None)
    store = Store(path, postgres_config=postgres_config, knowledge_enabled=knowledge_enabled,
                  knowledge_document_enabled=knowledge_document_enabled,
                  ai_settings_enabled=ai_config is not None, multi_ai_enabled=multi_ai_enabled,
                  ai_vault_enabled=ai_vault_enabled,
                  bounded_writes=True)
    harness_service = harness.Harness(ai_config, postgres=postgres_config is not None) if harness_enabled else None
    if harness_service is not None:
        with store.connect() as db:
            db.begin_write()
            harness.ensure_schema(db, postgres=postgres_config is not None)
    with store.connect() as db:
        exists = (db.execute("SELECT to_regclass('employee_ai_settings') IS NOT NULL").fetchone()[0]
                  if postgres_config is not None else
                  db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='employee_ai_settings'").fetchone())
        if exists:
            row = db.execute("SELECT revision,ciphertext FROM employee_ai_settings WHERE id=1").fetchone()
            proposal = db.execute("SELECT 1 FROM employee_ai_proposals LIMIT 1").fetchone()
            if (row or proposal) and (ai_config is None or not knowledge_enabled):
                raise ValueError("Setup AI tersimpan memerlukan kunci dan owner yang dikonfigurasi.")
            if row and ai_config is not None:
                family = knowledge_base._settings(db)["family"]
                ai_config._open(family, f"active:{row['revision']}", row["ciphertext"])
        multi_tables = ("employee_ai_roster", "employee_ai_roster_proposals",
                        "employee_ai_agent_settings", "employee_ai_agent_proposals")
        multi_exists = [
            bool(db.execute("SELECT to_regclass(?) IS NOT NULL", (table,)).fetchone()[0])
            if postgres_config is not None else
            bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())
            for table in multi_tables
        ]
        if any(multi_exists):
            if not all(multi_exists):
                raise ValueError("Schema multiagen tidak lengkap.")
            has_multi_data = any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                                 for table in multi_tables)
            if has_multi_data and not multi_ai_enabled:
                raise ValueError("Data multiagen tersimpan memerlukan aplikasi yang mendukung multiagen.")
            if has_multi_data and ai_config is not None:
                family = knowledge_base._settings(db)["family"]
                per_agent = ai_agent_settings.AgentAISettings(ai_config)
                for agent in db.execute("SELECT agent_id FROM employee_ai_agent_settings"):
                    per_agent._active(db, family, agent["agent_id"])
    if access_cloudflare is not None and public_host is None:
        raise ValueError("Access restrictions memerlukan ingress staging HTTPS.")
    access = (AccessRestrictions(store, allowed_ips, access_cloudflare, public_host, monitor_ip)
              if access_cloudflare is not None else None)

    def status_plan(db, timestamp):
        """(perlu insert berlock?, id baris terakhir yang di-heartbeat) untuk riwayat status agen."""
        changes = [agent_status_change(db, person, timestamp)
                   for person in db.execute("SELECT id,accepting FROM agents").fetchall()]
        if any(action == "insert" for action, _, _ in changes):
            return True, []
        if not any(action == "touch" for action, _, _ in changes):
            return False, []
        # Semua agen di-heartbeat bersamaan agar observed_until selaras: satu commit tiap 15 detik,
        # bukan satu commit per agen yang jatuh tempo bergiliran.
        return False, [previous["id"] for _, previous, _ in changes if previous is not None]

    def touch_status(ids, timestamp):
        observed = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        with store.connect() as db:
            db.lock_status()
            for row in db.execute(
                    "SELECT h.id,h.observed_until FROM agent_status_history h WHERE h.id IN (" +
                    ",".join("?" * len(ids)) + ") AND NOT EXISTS (SELECT 1 FROM agent_status_history n "
                    "WHERE n.agent_id=h.agent_id AND n.id>h.id)", ids).fetchall():
                # Baris yang sudah lewat jeda pengamatan menjadi interval baru lewat insert berlock.
                if row["observed_until"] and (
                        timestamp - datetime.fromisoformat(row["observed_until"]).timestamp() <= STATUS_GAP_SECONDS):
                    db.execute("UPDATE agent_status_history SET observed_until=? WHERE id=?", (observed, row["id"]))

    def clear_stale_typing(timestamp):
        # Sama dengan endpoint typing: tanpa lock tulis global dan mengalah ke penulis chat; siklus berikutnya mengulang.
        try:
            with store.connect() as db:
                db.yield_locks(TYPING_LOCK_TIMEOUT_MS)
                db.execute("DELETE FROM chat_typing WHERE updated_at<=?", (timestamp - 8,))
        except LockUnavailable:
            pass

    def maintenance_due(db, timestamp, plan=None):
        """Read-only check with the same predicates as maintain(); avoids the global write lock when idle."""
        if (plan or status_plan(db, timestamp))[0]:
            return True
        limits = chat_timeouts.load(db)
        if limits.close and db.execute("SELECT 1 FROM chats WHERE status!='closed' AND last_message_at<=? LIMIT 1",
                                       (timestamp - limits.close,)).fetchone():
            return True
        if limits.inactive and db.execute("SELECT 1 FROM chats WHERE status='active' AND last_message_at<=? LIMIT 1",
                                          (timestamp - limits.inactive,)).fetchone():
            return True
        if limits.first_response and db.execute(
                FIRST_RESPONSE_TIMEOUTS + " LIMIT 1",
                (timestamp - limits.first_response, timestamp - machine_lease_seconds(db), timestamp,
                 *customer_clock_params(db, timestamp, limits.first_response))).fetchone():
            return True
        for chat in db.execute(HANDOFF_WAITING_CHATS).fetchall():
            if available_agent(db, chat, timestamp, humans_only=True):
                return True
        for chat in db.execute(QUEUED_CHATS).fetchall():
            if available_agent(db, chat, timestamp, humans_only=bool(chat["routing_humans_only"])):
                return True
        return False

    def maintain():
        # Juga dipanggil di akhir request yang tulisannya sudah commit; lock sibuk tidak boleh membuat request
        # itu tampak gagal. routing_worker mengulang tiap detik.
        try:
            maintain_once()
        except LockUnavailable:
            _LOGGER.warning("Pemeliharaan routing dilewati karena lock tulis sibuk; diulang siklus berikutnya.")

    def maintain_once():
        timestamp = time.time()
        with store.connect() as db:
            stale_typing = db.execute("SELECT 1 FROM chat_typing WHERE updated_at<=? LIMIT 1",
                                      (timestamp - 8,)).fetchone()
            plan = status_plan(db, timestamp)
            touches = plan[1]
            due = maintenance_due(db, timestamp, plan)
        if stale_typing:
            clear_stale_typing(timestamp)
        if touches and not due:
            touch_status(touches, timestamp)
        if not due:
            return
        with store.connect() as db:
            db.begin_write()
            db.lock_status()
            timestamp = time.time()
            for person in db.execute("SELECT id,accepting FROM agents").fetchall():
                action, previous, values = agent_status_change(db, person, timestamp)
                observed = values[3]
                if action == "insert":
                    if previous and previous["observed_until"] and (
                            timestamp - datetime.fromisoformat(previous["observed_until"]).timestamp() <= STATUS_GAP_SECONDS):
                        db.execute("UPDATE agent_status_history SET observed_until=? WHERE id=?", (observed, previous["id"]))
                    db.execute("INSERT INTO agent_status_history"
                               "(agent_id,online,accepting,occurred_at,group_ids,ready_groups,observed_until) "
                               "VALUES (?,?,?,?,?,?,?)", (*values, observed))
                elif action == "touch":
                    db.execute("UPDATE agent_status_history SET observed_until=? WHERE id=?", (observed, previous["id"]))
            limits = chat_timeouts.load(db)
            for chat in db.execute(
                "SELECT * FROM chats WHERE status!='closed' AND last_message_at<=?",
                (timestamp - limits.close,),
            ).fetchall() if limits.close else ():
                finish_thread(db, chat)
                event(db, chat["id"], "Sistem", "system",
                      f"Chat ditutup otomatis setelah {chat_timeouts.minutes_text(limits.close)} tanpa pesan.")
            for chat in db.execute(
                "SELECT * FROM chats WHERE status='active' AND last_message_at<=?",
                (timestamp - limits.inactive,),
            ).fetchall() if limits.inactive else ():
                db.execute("UPDATE chats SET status='inactive' WHERE id=?", (chat["id"],))
                event(db, chat["id"], "Sistem", "system",
                      f"Chat menjadi inactive setelah {chat_timeouts.minutes_text(limits.inactive)} tanpa pesan.")
            for chat in db.execute(
                FIRST_RESPONSE_TIMEOUTS,
                (timestamp - limits.first_response, timestamp - machine_lease_seconds(db), timestamp,
                 *customer_clock_params(db, timestamp, limits.first_response)),
            ).fetchall() if limits.first_response else ():
                db.execute(
                    "INSERT INTO response_timeouts (chat_id,agent_id,retry_at) VALUES (?,?,?) "
                    "ON CONFLICT(chat_id,agent_id) DO UPDATE SET retry_at=excluded.retry_at",
                    (chat["id"], chat["agent_id"], timestamp + RESPONSE_COOLDOWN_SECONDS))
                db.execute("UPDATE chats SET status='queued', agent_id=NULL, assigned_at=NULL WHERE id=?",
                           (chat["id"],))
                event(db, chat["id"], "Sistem", "system",
                      f"Belum ada respons pertama dalam {chat_timeouts.minutes_text(limits.first_response)}; "
                      "chat dikembalikan ke antrean agen lain. "
                      "Agen sebelumnya dapat dipilih lagi setelah cooldown 2 menit.")
            for chat in db.execute(HANDOFF_WAITING_CHATS).fetchall():
                target = available_agent(db, chat, timestamp, humans_only=True)
                if target:
                    assign(db, chat, target, timestamp, f"Chat ditransfer ke {target['name']}.")
            for chat in db.execute(QUEUED_CHATS).fetchall():
                target = available_agent(db, chat, timestamp, humans_only=bool(chat["routing_humans_only"]))
                if target:
                    assign(db, chat, target, timestamp, f"Chat ditugaskan otomatis ke {target['name']}.")

    routing_active = False
    change_feed = ChangeFeed(store) if store.postgres_config is not None and not media_only else None

    async def routing_worker():
        while True:
            await asyncio.sleep(1)
            try:
                await asyncio.to_thread(maintain)
            except (DatabaseUnavailable, InterfaceError, OSError, LockUnavailable):
                _LOGGER.exception(
                    "Pemeliharaan routing belum terkonfirmasi; "
                    "akan mengevaluasi snapshot database baru pada siklus berikutnya.")

    @asynccontextmanager
    async def lifespan(app):
        nonlocal routing_active
        if media_only:
            try:
                yield
            finally:
                geolocator.close()
            return
        try:
            await asyncio.to_thread(maintain)
        except LockUnavailable:
            # Proses lain (mis. API lama saat rollover) sedang menulis; routing_worker mengulang tiap detik.
            _LOGGER.warning("Pemeliharaan awal menunggu lock tulis; dilanjutkan oleh siklus routing.")
        if change_feed:
            change_feed.start(asyncio.get_running_loop())
        async with asyncio.TaskGroup() as tasks:
            worker = tasks.create_task(routing_worker())
            routing_active = True
            try:
                yield
            finally:
                routing_active = False
                worker.cancel()
                if change_feed:
                    await asyncio.to_thread(change_feed.stop)
                geolocator.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.store = store
    app.state.media_only = media_only
    app.state.change_feed = change_feed
    app.state.geolocator = geolocator
    app.add_middleware(LegacyChatIdentifiers, store=store)

    @app.middleware("http")
    async def track_committed_writes(request, call_next):
        token = COMMITTED_WRITES.set([])
        try:
            return await call_next(request)
        finally:
            COMMITTED_WRITES.reset(token)

    @app.exception_handler(LockUnavailable)
    async def write_lock_busy(request, exc):
        # 55P03 membatalkan transaksi berjalan; aman diulang hanya bila request belum meng-commit tulisan lain.
        if COMMITTED_WRITES.get():
            return JSONResponse({"detail": "Server sedang sibuk dan sebagian perubahan mungkin sudah tersimpan. "
                                           "Muat ulang chat sebelum mencoba lagi."},
                                status_code=503, headers={"Retry-After": "2"})
        return JSONResponse({"detail": "Server sedang sibuk; permintaan belum diproses. Silakan coba lagi."},
                            status_code=503, headers={"Retry-After": "1", "X-Chat-Retry": "safe"})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if request.method == "POST" and request.url.path == "/api/admin/agents":
            return JSONResponse({"detail": "Data agen tidak valid; periksa nama, password, dan grup."}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def local_only(request, call_next):
        from_proxy = bool(request.client) and request.client.host in proxy_hosts
        if not from_proxy and (not request.client or request.client.host not in {"127.0.0.1", "::1"}):
            return Response("Koneksi aplikasi harus melalui loopback", status_code=403)
        if len(request.headers.getlist("host")) != 1:
            return Response("Host tidak valid", status_code=403)
        host = urlsplit("//" + request.headers.get("host", "")).hostname
        machine_path = request.url.path == "/api/machine" or request.url.path.startswith("/api/machine/")
        customer_alias = request.headers["host"] in customer_alias_hosts
        ipv4_edge_request = ipv4_edge_host is not None and request.headers["host"] == ipv4_edge_host
        edge_headers = ("x-chat-ipv4-edge-key", "x-chat-ipv4-client-ip")
        if not ipv4_edge_request and any(header in request.headers for header in edge_headers):
            return Response("Metadata gateway IPv4 memerlukan hostname gateway yang dikonfigurasi", status_code=403)
        tunnel_request = public_host is not None and (
            request.headers["host"] == public_host or customer_alias or ipv4_edge_request)
        # Proxy tidak boleh memakai jalur lokal (Host: localhost), yang melewati allowlist.
        if from_proxy and not tunnel_request:
            return Response("Proxy hanya boleh mengakses hostname publik", status_code=403)
        if tunnel_request:
            if customer_alias and not (
                    request.url.path == "/api/widgets"
                    or request.url.path.startswith(("/widget/", "/chat/", "/static/",
                                                    "/api/widgets/", "/api/customer/", "/api/visitors/"))):
                return Response("Domain alias hanya tersedia untuk chat pelanggan", status_code=403)
            if machine_path:
                return Response("API mesin hanya tersedia melalui koneksi internal", status_code=403)
            if (request.headers.getlist("x-forwarded-proto") != ["https"]
                    or len(request.headers.getlist("cf-connecting-ip")) != 1
                    or any(header in request.headers for header in ("forwarded", "x-real-ip"))):
                return Response("Metadata Cloudflare Tunnel tidak valid", status_code=403)
            try:
                address = ip_address(request.headers["cf-connecting-ip"])
            except ValueError:
                return Response("IP Cloudflare Tunnel tidak valid", status_code=403)
            if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            if ipv4_edge_request:
                if (any(len(request.headers.getlist(header)) != 1 for header in edge_headers)
                        or not hmac.compare_digest(request.headers[edge_headers[0]].encode(),
                                                   ipv4_edge_key.encode())):
                    return Response("Autentikasi metadata gateway IPv4 tidak valid", status_code=403)
                try:
                    address = ip_address(request.headers[edge_headers[1]])
                except ValueError:
                    return Response("IP pelanggan gateway IPv4 tidak valid", status_code=403)
                if address.version != 4 or not address.is_global:
                    return Response("Gateway IPv4 wajib membawa IPv4 publik asli pelanggan", status_code=403)
                if request.url.path == "/_monitor/health":
                    return Response("Monitor hanya tersedia melalui ingress kanonis", status_code=403)
            monitor_request = (request.method == "GET" and request.url.path == "/_monitor/health"
                               and address == monitor_address)
            if request.url.path == "/_monitor/health" and not monitor_request:
                return Response("IP tidak diizinkan untuk monitor", status_code=403)
            if access:
                restricted = agent_path(request.url.path) and not access.allows(address)
            else:
                # public_customers: allowlist hanya menjaga workspace agen dan API admin.
                restricted = ((not public_customers or agent_path(request.url.path))
                              and not any(address in network for network in networks))
            if access and monitor_address == address and not monitor_request:
                return Response("IP monitor hanya boleh mengakses endpoint health", status_code=403)
            if not monitor_request and restricted:
                return Response("IP tidak diizinkan untuk staging", status_code=403)
            request.state.monitor_request = monitor_request
            request.scope["client"] = (str(address), 0)
            request.scope["scheme"] = "https"
            request.state.ip_source = "ipv4_edge" if ipv4_edge_request else "cloudflare_tunnel"
            if ipv4_edge_request and IPV4_PROBE_PATH.fullmatch(request.url.path):
                probe_origin = request.headers.get("origin")
                if probe_origin not in customer_origins:
                    return Response("Origin probe IPv4 tidak diizinkan", status_code=403)
                if request.method == "OPTIONS":
                    if request.headers.get("access-control-request-method") != "POST":
                        return Response("Preflight probe IPv4 tidak valid", status_code=403)
                    return Response(status_code=204, headers=ipv4_probe_cors(probe_origin))
                if request.method != "POST" or request.headers.get("x-requested-with") != "chat-platform":
                    return Response("Probe IPv4 wajib POST dengan penanda klien", status_code=403)
                response = await call_next(request)
                response.headers.update(ipv4_probe_cors(probe_origin))
                response.headers["Cache-Control"] = "no-store"
                return response
        elif any(header in request.headers for header in (
                "forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-proto", "cf-connecting-ip")):
            return Response("Header proxy memerlukan ingress staging yang dikonfigurasi", status_code=403)
        elif host not in {"127.0.0.1", "localhost", "::1"}:
            return Response("Prototipe hanya dapat diakses dari komputer lokal", status_code=403)
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if not machine_path and scheme.casefold() == "bearer" and credential.startswith("bcm_"):
            return Response("Token mesin hanya berlaku pada namespace mesin", status_code=403)
        machine_action = (request.method == "POST"
                          and request.url.path.startswith("/api/machine/chats/")
                          and request.url.path.endswith("/actions"))
        machine_presence = request.method == "POST" and request.url.path == "/api/machine/presence"
        machine_state_write = (request.method == "POST"
                               and request.url.path.startswith("/api/machine/worker-state/"))
        machine_harness_run = (request.method == "POST"
                               and request.url.path.startswith("/api/machine/harness/"))
        machine_journal_write = (request.method == "POST"
                                 and request.url.path.startswith("/api/machine/worker-journal"))
        if machine_path and request.method != "GET" and not (
                machine_action or machine_presence or machine_state_write or machine_journal_write
                or machine_harness_run):
            return Response("Metode tidak diizinkan pada namespace mesin", status_code=403)
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if request.headers.get("x-requested-with") != "chat-platform" or (
                    (tunnel_request or origin) and origin != str(request.base_url).rstrip("/")):
                return Response("Permintaan lintas origin ditolak", status_code=403)
        if media_only and not (
                request.url.path == "/_internal/media-health" or re.fullmatch(
                    r"/api/(?:agent|customer)/chats/[^/]+/files(?:/[^/]+)?", request.url.path)):
            return Response("Endpoint tidak tersedia pada proses media", status_code=404)
        if not media_only and request.url.path.startswith("/api/") and not machine_path and not routing_active:
            await asyncio.to_thread(maintain)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        ancestors = getattr(request.state, "frame_ancestors", "'none'")
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; style-src 'self'; "
            + (f"connect-src 'self' {ipv4_edge_origin}; " if ipv4_edge_origin is not None else "")
            + f"script-src 'self'; frame-ancestors {ancestors}; base-uri 'none'"
        )
        return response

    def agent(request):
        if (access and getattr(request.state, "ip_source", None) in {"cloudflare_tunnel", "ipv4_edge"}
                and not access.allows(ip_address(request.client.host))):
            fail(403, "IP tidak diizinkan untuk workspace agen")
        if request.headers.get("authorization"):
            fail(401, "Bearer tidak berlaku pada API dashboard; gunakan namespace mesin")
        result = store.agent(request.cookies.get("agent_session", ""))
        if not result:
            fail(401, "Silakan login sebagai agen")
        return result

    def machine(request, db=None):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        user = store.machine(token, db=db) if scheme.casefold() == "bearer" else None
        if not user:
            fail(401, "Token mesin tidak sah, kedaluwarsa, atau sudah dicabut")
        return user

    def worker_lease(db, user, worker_id):
        if not worker_enabled(db, user["id"]):
            machine_conflict("worker_off", "AI dimatikan operator")
        row = db.execute(
            "SELECT 1 FROM machine_presence_grants WHERE agent_id=? AND token_id=? AND worker_id=? "
            "AND expires_at>? AND last_seen>? LIMIT 1",
            (user["id"], user["token_id"], worker_id, time.time(), time.time() - machine_lease_seconds(db)),
        ).fetchone()
        if not row:
            machine_conflict("worker_lease", "Lease worker tidak aktif atau sudah diambil worker lain")

    def admin(request):
        user = agent(request)
        if user["role"] != "admin":
            fail(403, "Hanya admin yang dapat mengubah pengaturan")
        return user

    def observe_visitor(db, chat_id, request: Request, context: VisitContext | None = None):
        address, scope, user_agent = connection_info(request)
        timestamp = now()
        db.execute(
            "INSERT INTO chat_visits "
            "(chat_id,thread_id,ip,ip_scope,ip_source,user_agent,page_url,referrer,first_seen_at,last_seen_at) "
            "VALUES (?,(SELECT current_thread_id FROM chats WHERE id=?),?,?,?,?,?,?,?,?) "
            "ON CONFLICT(thread_id) DO UPDATE SET "
            # IPv4 dari gateway tidak ditimpa IPv6 domain utama: panel hanya bisa mencocokkan riwayat login IPv4.
            "ip=CASE WHEN chat_visits.ip_source='ipv4_edge' AND excluded.ip LIKE '%:%' THEN chat_visits.ip "
            "ELSE excluded.ip END, "
            "ip_scope=CASE WHEN chat_visits.ip_source='ipv4_edge' AND excluded.ip LIKE '%:%' THEN chat_visits.ip_scope "
            "ELSE excluded.ip_scope END, "
            "ip_source=CASE WHEN chat_visits.ip_source='ipv4_edge' AND excluded.ip LIKE '%:%' "
            "THEN chat_visits.ip_source ELSE excluded.ip_source END, user_agent=excluded.user_agent, "
            "last_seen_at=excluded.last_seen_at "
            "WHERE excluded.last_seen_at>=chat_visits.last_seen_at",
            (chat_id, chat_id, address, scope, getattr(request.state, "ip_source", "connection"), user_agent,
             redacted_url(context.page_url) if context else None,
             redacted_url(context.referrer) if context else None, timestamp, timestamp),
        )

    def customer(db, chat_id, request, observe=True):
        header = request.headers.get("authorization", "")
        token = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
        chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if not chat or not token or not hmac.compare_digest(chat["customer_token_hash"], digest(token)):
            fail(404, "Chat tidak ditemukan")
        if observe and chat["status"] != "closed":
            observe_visitor(db, chat_id, request)
        return chat

    def chat_for_agent(db, chat_id, user):
        chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if not chat or not can_access(db, user, chat["brand"]):
            fail(404, "Chat tidak ditemukan")
        return chat

    def owned(chat, user):
        if chat["status"] not in {"active", "inactive"} or chat["agent_id"] != user["id"]:
            fail(409, "Chat harus aktif dan menjadi tanggung jawab agen ini")

    def public_chat(db, chat, private, thread_id=None, viewer_id=None):
        thread = db.execute("SELECT * FROM threads WHERE id=? AND chat_id=?",
                            (thread_id or chat["current_thread_id"], chat["id"])).fetchone()
        if not thread:
            fail(404, "Thread tidak ditemukan")
        latest = thread["id"] == chat["current_thread_id"]
        active = latest and chat["status"] != "closed"
        owner = chat["agent_id"] if latest else thread["agent_id"]
        rows = db.execute(
            "SELECT e.id,e.author,e.kind,e.content,e.private,e.created_at,e.sender_role,e.author_id,e.thread_id,"
            "e.rowid AS sequence,f.mime AS content_type FROM events e LEFT JOIN files f ON f.event_id=e.id "
            "WHERE e.thread_id=? " + ("" if private else "AND e.private=0 ") + "ORDER BY e.rowid",
            (thread["id"],),
        ).fetchall()
        visitor = None
        if private:
            row = db.execute("SELECT * FROM chat_visits WHERE thread_id=?", (thread["id"],)).fetchone()
            if row:
                visitor = {key: row[key] for key in row.keys() if key not in {"chat_id", "thread_id"}}
                visitor.update(bot_ip=row["ip"] if row["ip_scope"] == "public" else None)
                visitor["geolocation"] = geolocator.lookup(row["ip"])
        customer_user = {"id": chat["customer_id"], "type": "customer", "name": thread["customer_name"],
                         "present": active, "visibility": "all"}
        if private:
            customer_user["last_visit"] = {"ip": visitor["bot_ip"] if visitor else None}
        users = [customer_user]
        staff_ids = {row["author_id"] for row in rows if row["sender_role"] in {"agent", "bot"} and row["author_id"]}
        if owner:
            staff_ids.add(owner)
        for staff_id in sorted(staff_ids):
            staff = db.execute("SELECT id,COALESCE(NULLIF(display_name,''),name) AS name,role FROM agents WHERE id=?", (staff_id,)).fetchone()
            if staff:
                users.append({"id": staff["id"], "type": "agent", "name": staff["name"],
                              "role": "bot" if staff["role"] == "bot" else "agent",
                              "present": active and staff_id == owner, "visibility": "all"})
        native_events = []
        for row in rows:
            item = {"id": row["id"], "type": {"system": "system_message", "welcome": "system_message"}.get(row["kind"], row["kind"]),
                    "author_id": row["author_id"], "author_role": row["sender_role"],
                    "created_at": row["created_at"], "visibility": "agents" if row["private"] else "all",
                    "identity_known": row["author_id"] is not None or row["sender_role"] == "system"}
            if row["kind"] == "filled_form":
                item["fields"] = json.loads(row["content"])
            elif row["kind"] == "file":
                item["content_type"] = row["content_type"]
                item["download_path"] = f"/api/{'agent' if private else 'customer'}/chats/{chat['id']}/files/{row['id']}"
            else:
                item["text"] = row["content"]
            native_events.append(item)
        viewer_role = "agent" if private else "customer"
        viewer_id = viewer_id or (None if private else chat["customer_id"])
        peer_read = db.execute(
            "SELECT COALESCE(MAX(e.rowid),0) FROM chat_reads r JOIN events e ON e.id=r.event_id "
            "WHERE r.thread_id=? AND r.role!=?", (thread["id"], viewer_role)).fetchone()[0]
        own_read = db.execute(
            "SELECT e.id,e.rowid AS sequence FROM chat_reads r JOIN events e ON e.id=r.event_id "
            "WHERE r.thread_id=? AND r.actor_id=?", (thread["id"], viewer_id)).fetchone()
        reactions = {}
        for reaction in db.execute(
            "SELECT r.event_id,r.emoji,COUNT(*) AS count,MAX(CASE WHEN r.actor_id=? THEN 1 ELSE 0 END) AS mine "
            "FROM chat_reactions r JOIN events e ON e.id=r.event_id WHERE e.thread_id=? "
            "GROUP BY r.event_id,r.emoji ORDER BY r.emoji", (viewer_id, thread["id"])):
            reactions.setdefault(reaction["event_id"], []).append({
                key: reaction[key] for key in ("emoji", "count", "mine")})
        events = []
        principal = viewer_id if private else "customer"
        client_requests = {row["event_id"]: row["request_id"] for row in db.execute(
            "SELECT event_id,request_id FROM requests WHERE chat_id=? AND thread_id=? AND principal=?",
            (chat["id"], thread["id"], principal))}
        unread_count = 0
        for row in rows:
            if row["kind"] == "filled_form" and not private:
                continue
            item = {key: row[key] for key in row.keys() if key != "sequence"}
            if row["id"] in client_requests:
                item["client_request_id"] = client_requests[row["id"]]
            if row["kind"] == "filled_form":
                item["fields"] = json.loads(row["content"])
            sequence = row["sequence"]
            outgoing = (row["sender_role"] in {"agent", "bot"}) if private else row["sender_role"] == "customer"
            conversational = (not row["private"] and row["kind"] in {"message", "file"}
                              and row["sender_role"] in {"customer", "agent", "bot"})
            item["read_by_other"] = bool(conversational and outgoing and sequence <= peer_read)
            if conversational and not outgoing and sequence > (own_read["sequence"] if own_read else 0):
                unread_count += 1
            item["reactions"] = reactions.get(row["id"], [])
            events.append(item)
        typing = []
        for row in db.execute(
            "SELECT t.role,t.text,CASE WHEN t.role='agent' THEN COALESCE(NULLIF(a.display_name,''),a.name) ELSE ? END AS name "
            "FROM chat_typing t LEFT JOIN agents a ON a.id=t.actor_id "
            "WHERE t.thread_id=? AND t.role!=? AND t.updated_at>? "
            "AND (t.role='customer' OR t.actor_id=?)",
            (thread["customer_name"], thread["id"], viewer_role, time.time() - 8, owner)):
            person = {"role": row["role"], "name": row["name"]}
            if private and viewer_id == owner and row["role"] == "customer" and row["text"]:
                person["text"] = row["text"]
            typing.append(person)
        tag_options = tag_catalog(db, chat["brand"], include_general=True) if private else None
        return {
            "id": chat["id"], "brand": chat["brand"], "name": thread["customer_name"],
            "login_id": thread["login_id"], "category": thread["category"], "status": chat["status"] if latest else "closed",
            "agent_id": owner, "events": events,
            "typing": typing if active else [],
            "tags": [row["tag"] for row in db.execute(
                "SELECT tag FROM thread_tags WHERE thread_id=? ORDER BY tag", (thread["id"],))] if private else [],
            "tag_editable": bool(private and viewer_id and (
                viewer_id == owner or db.execute("SELECT role FROM agents WHERE id=?", (viewer_id,)).fetchone()["role"] == "admin")),
            "available_tags": tag_options["items"] if tag_options else [],
            "tag_reminder": bool(tag_options and tag_options["remind"]),
            "whispers": [dict(row) for row in db.execute(
                "SELECT w.id,w.sender_id,w.recipient_id,w.text,w.created_at,COALESCE(NULLIF(a.display_name,''),a.name) AS sender_name,"
                "COALESCE(NULLIF(r.display_name,''),r.name) AS recipient_name FROM whispers w JOIN agents a ON a.id=w.sender_id "
                "JOIN agents r ON r.id=w.recipient_id WHERE w.thread_id=? "
                "AND (w.sender_id=? OR w.recipient_id=?) ORDER BY w.created_at,w.rowid",
                (thread["id"], viewer_id, viewer_id))] if private else [],
            "read_state": {"last_event_id": own_read["id"] if own_read else None, "unread_count": unread_count},
            "handoff_pending": bool(active and db.execute(
                "SELECT 1 FROM handoff_waits WHERE thread_id=? AND agent_id=?",
                (thread["id"], owner)).fetchone()),
            "created_at": thread["created_at"], "updated_at": chat["updated_at"] if latest else thread["closed_at"],
            "widget_id": chat["widget_id"],
            "group_id": chat["brand"],
            "customer_id": chat["customer_id"], "current_thread_id": chat["current_thread_id"],
            "access": {"group_ids": [chat["brand"]]}, "users": users,
            "thread": {"id": thread["id"], "sequence": thread["sequence"], "active": active,
                       "created_at": thread["created_at"], "closed_at": thread["closed_at"],
                       "legacy": bool(thread["legacy"]), "events": native_events},
            "threads": [dict(row) for row in db.execute(
                "SELECT id,sequence,created_at,closed_at FROM threads WHERE chat_id=? ORDER BY sequence DESC",
                (chat["id"],))],
            **({"continuation": (dict(link) if (link := db.execute(
                "SELECT chat_id,thread_id FROM thread_starts WHERE source_chat_id=? AND source_thread_id=?",
                (chat["id"], thread["id"])).fetchone()) else None)} if not private else {}),
            **({"conversations": [dict(row) for row in db.execute(
                "SELECT c.id,c.current_thread_id,g.name AS group_name,c.created_at,c.status FROM chats c "
                "JOIN chat_groups g ON g.id=c.brand WHERE c.customer_id=? ORDER BY c.created_at DESC,c.id",
                (chat["customer_id"],))]} if not private else {}),
            "group_name": db.execute("SELECT name FROM chat_groups WHERE id=?", (chat["brand"],)).fetchone()["name"],
            "agent_name": db.execute("SELECT COALESCE(NULLIF(display_name,''),name) AS name FROM agents WHERE id=?", (owner,)).fetchone()["name"] if owner else None,
            "agent_photo_version": db.execute("SELECT photo_version FROM agents WHERE id=?", (owner,)).fetchone()[0] if owner else 0,
            "agent_has_photo": bool(owner and db.execute(
                "SELECT 1 FROM agent_photos WHERE agent_id=?", (owner,)).fetchone()),
            **({"owner_online": online(db, owner, chat["brand"]), "visitor": visitor} if private else {}),
        }

    @app.get("/")
    def preview_page():
        # Katalog uji widget tidak untuk pengunjung produksi.
        if public_customers:
            return RedirectResponse("/chat/general")
        return FileResponse(ROOT / "static" / "preview.html")

    @app.get("/_internal/media-health")
    def media_health(request: Request):
        if not media_only:
            return Response(status_code=404)
        if getattr(request.state, "ip_source", None) in {"cloudflare_tunnel", "ipv4_edge"}:
            return Response(status_code=403)
        with store.connect() as db:
            db.execute("SELECT id FROM agents LIMIT 1").fetchone()
        return Response(status_code=204)

    @app.get("/_monitor/health")
    def monitor_health(request: Request):
        if not getattr(request.state, "monitor_request", False):
            return Response(status_code=403)
        with store.connect() as db:
            db.execute("SELECT id FROM agents LIMIT 1").fetchone()
        if monitor_backup_marker is not None:
            try:
                age = time.time() - monitor_backup_marker.stat().st_mtime
            except FileNotFoundError:
                return Response(status_code=503)
            if age < 0 or age > BACKUP_MAX_AGE_SECONDS:
                return Response(status_code=503)
        return Response(status_code=204)

    @app.get("/widget/{widget_id}")
    def customer_page(widget_id: str, request: Request):
        if not store.widget(widget_id):
            fail(404, "Widget tidak ditemukan")
        config = store.widget(widget_id)
        if config["embed_origins"]:
            request.state.frame_ancestors = "'self' " + " ".join(config["embed_origins"])
        return FileResponse(ROOT / "static" / "customer.html")

    @app.get("/chat/{widget_id}")
    def chat_page(widget_id: str, group: str | None = Query(default=None, max_length=64)):
        config = store.widget(widget_id)
        if not config:
            fail(404, "Widget tidak ditemukan")
        allowed = config["allowed_groups"] if config["select_group"] else [config["group_id"]]
        if group is not None and group not in allowed:
            fail(422, "Grup tidak tersedia pada widget ini")
        content = (ROOT / "static" / "customer.html").read_text(encoding="utf-8")
        marker = 'data-widget-open="false"'
        content = content.replace(marker, marker + ' data-chat-page="true" data-chat-group="' +
                                  html.escape(group or "", quote=True) + '"', 1)
        return HTMLResponse(content)

    @app.get("/agent")
    def agent_page():
        return FileResponse(ROOT / "static" / "agent.html")

    @app.get("/static/{name}")
    def static(name: str):
        if name not in {"app.css", "favicon.svg", "world-map.svg", "customer.js", "agent.js", "delivery.js", "chat-ui.js", "chat-interactions.js", "preview.js", "settings.js", "canned.js", "reports.js", "team.js", "workspace-tools.js", "widget-tools.js", "embed.js", "embed.css", "harness.js"}:
            fail(404, "Tidak ditemukan")
        return FileResponse(ROOT / "static" / name)

    @app.get("/api/widgets")
    def widgets():
        return [{"id": item["id"], "title": item["title"], "group_name": item["group_name"],
                 "select_group": item["select_group"]} for item in store.widgets()]

    def widget_logo_path(widget_id: str) -> Path:
        return ROOT / "static" / "brand-logos" / (quote(widget_id, safe="") + ".png")

    def group_logo_path(group_id: str) -> Path:
        return ROOT / "static" / "brand-logos" / (quote(group_id, safe="") + ".png")

    def public_groups():
        groups = store.groups()
        for group in groups:
            path = group_logo_path(group["id"])
            group["logo_url"] = (f"/api/groups/{quote(group['id'], safe='')}/logo?v={group['logo_version']}"
                                 if group["has_custom_logo"] or path.is_file() else None)
        return groups

    @app.get("/api/groups/{group_id}/logo")
    def group_logo(group_id: str):
        if not any(group["id"] == group_id for group in store.groups()):
            fail(404, "Logo brand tidak ditemukan")
        logo = store.group_logo(group_id)
        if logo:
            return Response(logo["data"], media_type=logo["mime"],
                            headers={"Cache-Control": "no-cache"})
        path = group_logo_path(group_id)
        if not path.is_file():
            fail(404, "Logo brand tidak ditemukan")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})

    @app.get("/api/widgets/{widget_id}")
    def widget(widget_id: str):
        config = store.widget(widget_id)
        if not config:
            fail(404, "Widget tidak ditemukan")
        group = next((item for item in public_groups() if item["id"] == config["group_id"]), None)
        config["logo_url"] = group["logo_url"] if group and group["logo_url"] else (
            f"/api/widgets/{quote(widget_id, safe='')}/logo" if widget_logo_path(widget_id).is_file() else None)
        if ipv4_edge_origin is not None:
            config["ipv4_probe_origin"] = ipv4_edge_origin
        return config

    @app.get("/api/widgets/{widget_id}/logo")
    def widget_logo(widget_id: str):
        logo = widget_logo_path(widget_id)
        if not store.widget(widget_id) or not logo.is_file():
            fail(404, "Logo widget tidak ditemukan")
        return FileResponse(logo, media_type="image/png")

    @app.get("/api/admin/config")
    def configuration(request: Request):
        admin(request)
        return {"groups": public_groups(), "widgets": store.widgets(), "agents": agents(request),
                "canned_responses": store.canned_responses(),
                "office_enrollment": office_issuer_key is not None,
                "knowledge_enabled": knowledge_enabled, "knowledge_document_enabled": knowledge_document_enabled,
                "ai_settings_enabled": ai_config is not None and ai_settings_admin_enabled,
                "ai_vault_enabled": ai_vault_enabled and ai_settings_admin_enabled,
                "ai_qwen_enabled": ai_qwen_enabled and ai_config is not None and ai_settings_admin_enabled,
                "multi_ai_enabled": multi_ai_enabled and ai_settings_admin_enabled,
                "harness_enabled": harness_service is not None and ai_settings_admin_enabled,
                "access_restrictions": access.view(request.client.host) if access else {"configured": False},
                "timeouts": timeouts_view(), "employee_hybrid": employee_hybrid_view()}

    def timeouts_view():
        with store.connect() as db:
            db.begin_read()
            return {**chat_timeouts.settings(db), "available": chat_timeouts.available(db)}

    @app.put("/api/admin/timeouts")
    def save_timeouts(body: InactivityTimeouts, request: Request):
        user = admin(request)
        with store.connect() as db:
            db.begin_write()
            try:
                chat_timeouts.save(db, body.model_dump(), user["id"])
            except ValueError as error:
                fail(422, str(error))
            except LookupError as error:
                fail(409, str(error) + " Jalankan migrasi chat-timeouts terlebih dahulu.")
        return timeouts_view()

    def employee_hybrid_view():
        with store.connect() as db:
            db.begin_read()
            return {**employee_hybrid.settings(db), "available": employee_hybrid.available(db),
                    "reader_configured": employee_hybrid_key is not None}

    @app.put("/api/admin/employee-hybrid")
    def save_employee_hybrid(body: EmployeeHybrid, request: Request):
        user = admin(request)
        with store.connect() as db:
            db.begin_write()
            try:
                employee_hybrid.save(db, body.enabled, body.base_revision, user["id"])
            except ValueError as error:
                fail(422, str(error))
            except LookupError as error:
                fail(409, str(error) + " Jalankan migrasi employee-hybrid terlebih dahulu.")
            except RuntimeError as error:
                fail(409, str(error))
        return employee_hybrid_view()

    @app.get("/api/employee-hybrid")
    def read_employee_hybrid(request: Request, response: Response):
        # Bot CS di luar allowlist Cloudflare membaca toggle ini dengan kunci terpisah, bukan token mesin.
        response.headers["Cache-Control"] = "no-store"
        supplied = request.headers.get("x-employee-hybrid-key", "")
        if employee_hybrid_key is None or not hmac.compare_digest(supplied.encode(), employee_hybrid_key.encode()):
            fail(401, "Kunci toggle hybrid tidak sah")
        with store.connect() as db:
            db.begin_read()
            try:
                return employee_hybrid.settings(db)
            except ValueError as error:
                fail(503, str(error))

    def require_ai_config():
        if ai_config is None:
            fail(503, "Setup AI belum diaktifkan.")
        return ai_config

    def require_ai_admin():
        config = require_ai_config()
        if not ai_settings_admin_enabled:
            fail(503, "Pengelolaan Setup AI sementara dinonaktifkan.")
        return config

    def require_ai_vault():
        config = require_ai_admin()
        if not ai_vault_enabled:
            fail(503, "Vault token AI belum diaktifkan.")
        return ai_vault.Vault(config)

    @app.get("/api/admin/ai-vault")
    def get_ai_vault(request: Request, response: Response):
        admin(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            return require_ai_vault().list_admin(store, request.cookies["agent_session"])
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.post("/api/admin/ai-vault/{kind}")
    async def add_ai_vault_item(kind: Literal["providers", "tokens"], request: Request, response: Response):
        admin(request)
        vault = require_ai_vault()
        response.headers["Cache-Control"] = "no-store"
        try:
            raw = await request.body()
            if len(raw) > 8192:
                fail(413, "Data vault AI terlalu besar.")
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Format data vault AI tidak valid.")
            if kind == "providers":
                if set(body) != {"name"}:
                    raise ValueError("Format provider AI tidak valid.")
                identity = vault.add_provider(store, request.cookies["agent_session"], body["name"])
            else:
                if set(body) != {"name", "provider_id", "protocol", "endpoint", "key"}:
                    raise ValueError("Format token AI tidak valid.")
                identity = vault.add_token(store, request.cookies["agent_session"], **body)
        except PermissionError as exc:
            fail(403, str(exc))
        except UnicodeDecodeError:
            fail(422, "Data vault AI bukan UTF-8 yang valid.")
        except ValueError as exc:
            fail(422, str(exc))
        return {"id": identity}

    def expand_vault_slots(session, slots):
        if not isinstance(slots, list):
            return slots
        result = []
        for item in slots:
            if not isinstance(item, dict) or "token_id" not in item:
                if isinstance(item, dict) and item.get("endpoint") and not ai_vault_enabled:
                    raise ValueError("Endpoint tambahan memerlukan vault AI yang aktif.")
                result.append(item)
                continue
            if (set(item) != {"provider", "model", "token_id"} or not isinstance(item["token_id"], str)
                    or not item["token_id"]):
                raise ValueError("Format pilihan token AI tidak valid.")
            token = require_ai_vault().resolve(store, session, item["token_id"])
            if token["protocol"] != item["provider"]:
                raise ValueError("Protokol token tidak sesuai provider slot.")
            slot = {"provider": token["protocol"], "model": item["model"], "key": token["key"]}
            if token["endpoint"]:
                slot["endpoint"] = token["endpoint"]
            result.append(slot)
        return result

    def annotate_ai_view(data, session, agent_id=None):
        if not ai_vault_enabled:
            return data
        vault = require_ai_vault()
        with store.connect() as db:
            db.begin_read()
            family = vault._context(db, session)
            if agent_id is None:
                revision, slots = ai_config._active(db, family)
            else:
                revision, slots = ai_agent_settings.AgentAISettings(ai_config)._active(db, family, agent_id)
            if data["family"] != family or data["revision"] != revision:
                raise ai_settings.AISettingsConflict("Konfigurasi AI berubah; muat ulang.")
            vault.annotate(db, family, slots, data["slots"])
            for proposal in data["proposals"]:
                if proposal["status"] != "pending":
                    continue
                if agent_id is None:
                    row = db.execute("SELECT ciphertext,changes,status FROM employee_ai_proposals WHERE id=?",
                                     (proposal["id"],)).fetchone()
                    if row is None or row["status"] != "pending":
                        raise ai_settings.AISettingsConflict("Usulan AI berubah; muat ulang.")
                    identity = ai_settings._proposal_identity(proposal["id"], row["changes"])
                else:
                    row = db.execute(
                        "SELECT ciphertext,changes,status,account_json,base_revision,author_id "
                        "FROM employee_ai_agent_proposals WHERE id=? AND agent_id=?",
                        (proposal["id"], agent_id)).fetchone()
                    if row is None or row["status"] != "pending":
                        raise ai_settings.AISettingsConflict("Usulan AI berubah; muat ulang.")
                    identity = ai_agent_settings._proposal_identity(
                        agent_id, proposal["id"], row["changes"], row["account_json"],
                        row["base_revision"], row["author_id"])
                if json.loads(row["changes"]) != proposal["slots"]:
                    raise ai_settings.AISettingsConflict("Usulan AI berubah; muat ulang.")
                proposed = ai_config._open(family, identity, row["ciphertext"])
                vault.annotate(db, family, proposed, proposal["slots"])
        return data

    def require_multi_ai():
        config = require_ai_admin()
        if not multi_ai_enabled:
            fail(503, "Multiagen AI belum diaktifkan.")
        return ai_agent_settings.AgentAISettings(config)

    def require_qwen_enabled(slots, *, agent):
        if any(slot["provider"] == "qwen" for slot in slots):
            if not ai_qwen_enabled:
                raise ValueError("Qwen belum diaktifkan untuk Setup AI.")
            # Worker owner berjalan remote tanpa jalur gateway Qwen; hanya agen tambahan lokal HA yang terhubung.
            # Instance mandiri yang menjalankan worker owner di host yang sama dapat mengizinkannya secara eksplisit.
            if not agent and not ai_qwen_owner_enabled:
                raise ValueError("Qwen hanya tersedia untuk konfigurasi agen AI tambahan.")

    @app.get("/api/admin/ai-roster")
    def get_ai_roster(request: Request, response: Response):
        admin(request)
        require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            return ai_roster.read_admin(store, request.cookies["agent_session"])
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.post("/api/admin/ai-roster/proposals")
    async def propose_ai_roster(request: Request, response: Response):
        admin(request)
        require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            raw = await request.body()
            if len(raw) > 4096:
                fail(413, "Usulan agen AI terlalu besar.")
            body = json.loads(raw)
            if not isinstance(body, dict) or set(body) != {"base_revision", "agent_ids"}:
                raise ValueError("Format usulan agen AI tidak valid.")
            identity = ai_roster.propose(store, request.cookies["agent_session"],
                                         body["agent_ids"], body["base_revision"])
        except ai_roster.RosterConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except UnicodeDecodeError:
            fail(422, "Usulan agen AI bukan UTF-8 yang valid.")
        except ValueError as exc:
            fail(422, str(exc))
        return {"id": identity, "status": "pending"}

    @app.post("/api/admin/ai-roster/proposals/{proposal_id}/review")
    def review_ai_roster(proposal_id: uuid.UUID, body: KnowledgeReview, request: Request, response: Response):
        admin(request)
        require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            revision = ai_roster.review(store, request.cookies["agent_session"], str(proposal_id),
                                        body.decision == "approve")
        except ai_roster.RosterConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"status": "approved" if revision is not None else "rejected", "revision": revision}

    @app.get("/api/admin/ai-agents/{agent_id}/settings")
    def get_agent_ai_settings(agent_id: uuid.UUID, request: Request, response: Response):
        admin(request)
        config = require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            return annotate_ai_view(config.read_admin(store, request.cookies["agent_session"], str(agent_id)),
                                    request.cookies["agent_session"], str(agent_id))
        except ai_settings.AISettingsConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.get("/api/admin/ai-agents/{agent_id}/models")
    async def get_agent_ai_models(agent_id: uuid.UUID, request: Request, response: Response,
                                  slot: int = Query(ge=1, le=3), provider: Literal["gemini", "openai", "qwen"] = "gemini"):
        admin(request)
        config = require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            require_qwen_enabled([{"provider": provider}], agent=True)
            key = config.model_catalog_key(store, request.cookies["agent_session"], str(agent_id), slot, provider)
            return {"provider": provider, "models": await ai_provider_probe.list_models(provider, key)}
        except ai_provider_probe.ProbeError as exc:
            fail(503, str(exc))
        except ValueError as exc:
            fail(409, str(exc))

    @app.post("/api/admin/ai-agents/{agent_id}/models")
    async def post_agent_ai_models(agent_id: uuid.UUID, body: ModelCatalog, request: Request, response: Response):
        admin(request)
        config = require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        if body.token_id:
            try:
                with store.connect() as db:
                    db.begin_read()
                    knowledge_base._admin(db, request.cookies["agent_session"])
                    config._account(db, knowledge_base._settings(db), str(agent_id))
            except PermissionError as exc:
                fail(403, str(exc))
            except ValueError as exc:
                fail(409, str(exc))
        return await typed_model_catalog(body, lambda: config.model_catalog_key(
            store, request.cookies["agent_session"], str(agent_id), body.slot, body.provider, legacy_keys),
            session=request.cookies["agent_session"], agent=True)

    @app.post("/api/admin/ai-agents/{agent_id}/proposals")
    async def propose_agent_ai_settings(agent_id: uuid.UUID, request: Request, response: Response):
        admin(request)
        config = require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            raw = await request.body()
            if len(raw) > 16384:
                fail(413, "Usulan Setup AI terlalu besar.")
            body = json.loads(raw)
            if not isinstance(body, dict) or set(body) != {"base_revision", "slots"}:
                raise ValueError("Format usulan Setup AI tidak valid.")
            family, account, slots, summary = config.prepare_proposal(
                store, request.cookies["agent_session"], str(agent_id),
                expand_vault_slots(request.cookies["agent_session"], body["slots"]), body["base_revision"],
                legacy_keys)
            require_qwen_enabled(slots, agent=True)
            await ai_provider_probe.verify(slots)
            identity = config.propose(store, request.cookies["agent_session"], family, account, slots, summary,
                                      body["base_revision"])
        except ai_settings.AISettingsConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except UnicodeDecodeError:
            fail(422, "Usulan Setup AI bukan UTF-8 yang valid.")
        except ValueError as exc:
            fail(422, str(exc))
        return {"id": identity, "status": "pending"}

    @app.post("/api/admin/ai-agents/proposals/{proposal_id}/review")
    async def review_agent_ai_settings(proposal_id: uuid.UUID, body: KnowledgeReview,
                                       request: Request, response: Response):
        admin(request)
        config = require_multi_ai()
        response.headers["Cache-Control"] = "no-store"
        try:
            identity = str(proposal_id)
            if body.decision == "approve":
                _, slots = config.prepare_review(store, request.cookies["agent_session"], identity)
                require_qwen_enabled(slots, agent=True)
                await ai_provider_probe.verify(slots)
            revision = config.review(store, request.cookies["agent_session"], identity,
                                     body.decision == "approve")
        except ai_settings.AISettingsConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except ai_provider_probe.ProbeError as exc:
            fail(422, str(exc))
        except ValueError as exc:
            fail(503, str(exc))
        return {"status": "approved" if revision is not None else "rejected", "revision": revision}

    @app.get("/api/admin/ai-settings")
    def get_ai_settings(request: Request, response: Response):
        admin(request)
        config = require_ai_admin()
        response.headers["Cache-Control"] = "no-store"
        try:
            return annotate_ai_view(config.read_admin(store, request.cookies["agent_session"]),
                                    request.cookies["agent_session"])
        except ai_settings.AISettingsConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.get("/api/admin/ai-settings/models")
    async def get_ai_models(request: Request, response: Response,
                            slot: int = Query(ge=1, le=3), provider: Literal["gemini", "openai", "qwen"] = "gemini"):
        admin(request)
        config = require_ai_admin()
        response.headers["Cache-Control"] = "no-store"
        try:
            require_qwen_enabled([{"provider": provider}], agent=False)
            key = config.model_catalog_key(store, request.cookies["agent_session"], slot, provider, legacy_keys)
            return {"provider": provider, "models": await ai_provider_probe.list_models(provider, key)}
        except ai_provider_probe.ProbeError as exc:
            fail(503, str(exc))
        except ValueError as exc:
            fail(409, str(exc))

    def models_in_use(provider):
        """Approved slots per AI agent; the owner's worker defaults apply until Setup AI is approved."""
        labels = ("Utama", "Cadangan 1", "Cadangan 2")
        used = []
        with store.connect() as db:
            db.begin_read()
            settings = knowledge_base._settings(db)
            names = {row["id"]: row["name"] for row in db.execute(
                "SELECT id,COALESCE(NULLIF(display_name,''),name) AS name FROM agents")}
            owner = names.get(settings["owner_id"], "Owner")
            _, active = ai_config._active(db, settings["family"])
            if active:
                used += [(slot["provider"], slot["model"], f"{owner} · {labels[index]}")
                         for index, slot in enumerate(active)]
            else:
                used += [(name, legacy_models[name], f"{owner} · {'Utama' if name == 'gemini' else 'Cadangan'}")
                         for name in ("gemini", "openai") if name in legacy_models]
            if multi_ai_enabled:
                per_agent = ai_agent_settings.AgentAISettings(ai_config)
                _, roster = ai_roster._active(db, settings["owner_id"])
                for agent_id in roster:
                    if agent_id == settings["owner_id"]:
                        continue
                    _, slots = per_agent._active(db, settings["family"], agent_id)
                    used += [(slot["provider"], slot["model"], f"{names.get(agent_id, agent_id)} · {labels[index]}")
                             for index, slot in enumerate(slots or [])]
        return [{"model": model, "label": label} for name, model, label in used if name == provider]

    async def typed_model_catalog(body: ModelCatalog, active_key, *, session, agent):
        try:
            require_qwen_enabled([{"provider": body.provider}], agent=agent)
            endpoint = ""
            if body.token_id:
                if body.key:
                    raise ValueError("Pilih token tersimpan atau masukkan token baru, bukan keduanya.")
                token = require_ai_vault().resolve(store, session, body.token_id)
                if token["protocol"] != body.provider:
                    raise ValueError("Protokol token tidak sesuai provider slot.")
                key, endpoint = token["key"], token["endpoint"]
            elif body.key:
                if body.key != body.key.strip() or any(ord(char) < 33 or ord(char) > 126 for char in body.key):
                    raise ValueError("Token tidak valid.")
                key = body.key
            else:
                key = active_key()
            return {"provider": body.provider, "models": await ai_provider_probe.list_models(
                        body.provider, key, **({"endpoint": endpoint} if endpoint else {})),
                    "in_use": models_in_use(body.provider)}
        except ai_provider_probe.ProbeError as exc:
            fail(503, str(exc))
        except ValueError as exc:
            fail(409, str(exc))

    @app.post("/api/admin/ai-settings/models")
    async def post_ai_models(body: ModelCatalog, request: Request, response: Response):
        admin(request)
        config = require_ai_admin()
        response.headers["Cache-Control"] = "no-store"
        return await typed_model_catalog(body, lambda: config.model_catalog_key(
            store, request.cookies["agent_session"], body.slot, body.provider, legacy_keys),
            session=request.cookies["agent_session"], agent=False)

    @app.post("/api/admin/ai-settings/proposals")
    async def propose_ai_settings(request: Request, response: Response):
        admin(request)
        config = require_ai_admin()
        response.headers["Cache-Control"] = "no-store"
        try:
            raw = await request.body()
            if len(raw) > 16384:
                fail(413, "Usulan Setup AI terlalu besar.")
            body = json.loads(raw)
            if (not isinstance(body, dict) or set(body) != {"base_revision", "slots"}
                    or type(body["base_revision"]) is not int or body["base_revision"] < 0):
                raise ValueError("Format usulan Setup AI tidak valid.")
            family, slots, summary = config.prepare_proposal(
                store, request.cookies["agent_session"],
                expand_vault_slots(request.cookies["agent_session"], body["slots"]), body["base_revision"], legacy_keys)
            require_qwen_enabled(slots, agent=False)
            await ai_provider_probe.verify(slots)
            identity = config.propose(store, request.cookies["agent_session"], family, slots, summary,
                                      body["base_revision"])
        except ai_settings.AISettingsConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except UnicodeDecodeError:
            fail(422, "Usulan Setup AI bukan UTF-8 yang valid.")
        except ValueError as exc:
            fail(422, str(exc))
        return {"id": identity, "status": "pending"}

    @app.post("/api/admin/ai-settings/proposals/{proposal_id}/review")
    async def review_ai_settings(proposal_id: uuid.UUID, body: KnowledgeReview, request: Request,
                                 response: Response):
        admin(request)
        config = require_ai_admin()
        response.headers["Cache-Control"] = "no-store"
        try:
            identity = str(proposal_id)
            if body.decision == "approve":
                _, slots = config.prepare_review(store, request.cookies["agent_session"], identity)
                require_qwen_enabled(slots, agent=False)
                await ai_provider_probe.verify(slots)
            revision = config.review(store, request.cookies["agent_session"], identity,
                                     body.decision == "approve")
        except ai_settings.AISettingsConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except ai_provider_probe.ProbeError as exc:
            fail(422, str(exc))
        except ValueError as exc:
            fail(503, str(exc))
        return {"status": "approved" if revision is not None else "rejected", "revision": revision}

    def require_knowledge():
        if not knowledge_enabled:
            fail(503, "Knowledge Base belum diaktifkan.")

    def require_knowledge_document():
        require_knowledge()
        if not knowledge_document_enabled:
            fail(503, "Dokumen KB utama belum diaktifkan.")

    def require_harness():
        if harness_service is None:
            fail(503, "Harness AI belum diaktifkan.")
        if not ai_settings_admin_enabled:
            fail(503, "Pengelolaan Setup AI sementara dinonaktifkan.")
        return harness_service

    def harness_call(function, *args):
        try:
            return function(*args)
        except harness.HarnessDenied as exc:
            fail(403, str(exc))
        except harness.HarnessConflict as exc:
            fail(409, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))

    @app.get("/api/admin/harness")
    def get_harness(request: Request, response: Response):
        user = admin(request)
        response.headers["Cache-Control"] = "no-store"
        return harness_call(require_harness().view_admin, store, user["id"])

    @app.post("/api/admin/harness/connections")
    def create_harness_connection(body: dict, request: Request, response: Response):
        user = admin(request)
        response.headers["Cache-Control"] = "no-store"
        return {"id": harness_call(require_harness().save_connection, store, user["id"], None, body)}

    @app.put("/api/admin/harness/connections/{connection_id}")
    def update_harness_connection(connection_id: uuid.UUID, body: dict, request: Request, response: Response):
        user = admin(request)
        response.headers["Cache-Control"] = "no-store"
        return {"id": harness_call(require_harness().save_connection, store, user["id"], str(connection_id), body)}

    @app.delete("/api/admin/harness/connections/{connection_id}")
    def delete_harness_connection(connection_id: uuid.UUID, request: Request):
        user = admin(request)
        harness_call(require_harness().delete_connection, store, user["id"], str(connection_id))
        return {"ok": True}

    @app.post("/api/admin/harness/connections/{connection_id}/test")
    async def test_harness_connection(connection_id: uuid.UUID, request: Request, response: Response):
        user = await run_in_threadpool(admin, request)
        response.headers["Cache-Control"] = "no-store"
        service = require_harness()
        plan = await run_in_threadpool(harness_call, service.prepare_connection_test, store, str(connection_id))
        status, http_status, result = await harness.execute(plan, transport=harness_transport)
        return {"status": status, **result, "tested_by": user["name"]}

    @app.post("/api/admin/harness/connections/{connection_id}/read-tools")
    def submit_harness_read_tools(connection_id: uuid.UUID, body: dict, request: Request):
        user = admin(request)
        return harness_call(require_harness().submit_read_tools, store, user["id"], str(connection_id), body)

    @app.post("/api/admin/harness/connections/{connection_id}/read-tools/enabled")
    def enable_harness_read_tools(connection_id: uuid.UUID, body: dict, request: Request):
        user = admin(request)
        return harness_call(require_harness().set_read_tools_enabled, store, user["id"], str(connection_id), body)

    @app.post("/api/admin/harness/tools")
    def create_harness_tool(body: dict, request: Request):
        user = admin(request)
        return {"id": harness_call(require_harness().save_tool, store, user["id"], None, body)}

    @app.put("/api/admin/harness/tools/{tool_id}")
    def update_harness_tool(tool_id: uuid.UUID, body: dict, request: Request):
        user = admin(request)
        return {"id": harness_call(require_harness().save_tool, store, user["id"], str(tool_id), body)}

    @app.delete("/api/admin/harness/tools/{tool_id}")
    def delete_harness_tool(tool_id: uuid.UUID, request: Request):
        user = admin(request)
        harness_call(require_harness().delete_tool, store, user["id"], str(tool_id))
        return {"ok": True}

    @app.post("/api/admin/harness/tools/{tool_id}/enabled")
    def toggle_harness_tool(tool_id: uuid.UUID, body: HarnessToggle, request: Request):
        user = admin(request)
        harness_call(require_harness().set_enabled, store, user["id"], str(tool_id), body.enabled, body.revision)
        return {"ok": True}

    @app.post("/api/admin/harness/tools/{tool_id}/test")
    async def test_harness_tool(tool_id: uuid.UUID, body: HarnessTest, request: Request, response: Response):
        user = await run_in_threadpool(admin, request)
        response.headers["Cache-Control"] = "no-store"
        service = require_harness()
        plan = await run_in_threadpool(harness_call, service.prepare_test, store, user["id"], str(tool_id),
                                       body.arguments)
        status, http_status, result = await harness.execute(plan, transport=harness_transport)

        def record():
            with store.connect() as db:
                db.begin_write()
                service.record_test(db, user["id"], plan, status, http_status, result)
        await run_in_threadpool(record)
        return {"status": status, **result}

    @app.get("/api/admin/knowledge")
    def get_knowledge(request: Request):
        admin(request)
        require_knowledge()
        try:
            return knowledge_base.read_admin(store, request.cookies["agent_session"])
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.get("/api/admin/knowledge/source")
    def get_knowledge_source(request: Request):
        admin(request)
        require_knowledge()
        try:
            return knowledge_base.read_source(
                store, request.cookies["agent_session"], knowledge_source, knowledge_source_family)
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.get("/api/admin/knowledge/document")
    def get_knowledge_document(request: Request):
        admin(request)
        require_knowledge_document()
        try:
            return knowledge_base.read_document_admin(store, request.cookies["agent_session"])
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(503, str(exc))

    @app.post("/api/admin/knowledge/document/proposals")
    def propose_knowledge_document(body: KnowledgeDocumentProposal, request: Request):
        admin(request)
        require_knowledge_document()
        try:
            proposal_id = knowledge_base.propose_document(
                store, request.cookies["agent_session"], body.content, body.base_revision)
        except knowledge_base.KnowledgeConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"id": proposal_id, "status": "pending"}

    @app.post("/api/admin/knowledge/document/proposals/{proposal_id}/review")
    def review_knowledge_document(proposal_id: uuid.UUID, body: KnowledgeReview, request: Request):
        admin(request)
        require_knowledge_document()
        try:
            revision = knowledge_base.review_document(
                store, request.cookies["agent_session"], str(proposal_id), body.decision == "approve")
        except knowledge_base.KnowledgeConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except ValueError as exc:
            fail(503, str(exc))
        return {"status": "approved" if revision is not None else "rejected", "revision": revision}

    @app.post("/api/admin/knowledge/proposals")
    def propose_knowledge(body: KnowledgeProposal, request: Request):
        admin(request)
        require_knowledge()
        try:
            proposal_id = knowledge_base.propose(
                store, request.cookies["agent_session"], body.content, body.base_revision)
        except knowledge_base.KnowledgeConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"id": proposal_id, "status": "pending"}

    @app.post("/api/admin/knowledge/proposals/{proposal_id}/review")
    def review_knowledge(proposal_id: uuid.UUID, body: KnowledgeReview, request: Request):
        admin(request)
        require_knowledge()
        try:
            revision = knowledge_base.review(store, request.cookies["agent_session"],
                                             str(proposal_id), body.decision == "approve")
        except knowledge_base.KnowledgeConflict as exc:
            fail(409, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except ValueError as exc:
            fail(503, str(exc))
        return {"status": "approved" if revision is not None else "rejected", "revision": revision}

    @app.post("/api/admin/office-panel/pairing")
    def office_pairing(request: Request):
        admin(request)
        if request.headers.get("origin") != str(request.base_url).rstrip("/"):
            fail(403, "Permintaan lintas origin ditolak")
        if office_issuer_key is None:
            fail(503, "Penerbit kode Workspace A belum dikonfigurasi")
        try:
            return {"code": issue_browser_code(office_issuer_key)}
        except (OSError, ValueError, http.client.HTTPException):
            fail(503, "Koordinator Workspace A belum dapat menerbitkan kode")

    def tag_group(db, group_id):
        if group_id != GENERAL and not group_archive.is_active(db, group_id):
            fail(404, "Grup tidak ditemukan")

    @app.get("/api/agent/tags/{group_id}")
    def agent_tags(group_id: str, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_read()
            if group_id != GENERAL and not can_access(db, user, group_id):
                fail(404, "Grup tidak ditemukan")
            tag_group(db, group_id)
            return tag_catalog(db, group_id)

    @app.get("/api/agent/archive-tags")
    def agent_archive_tags(request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_read()
            rows = db.execute(
                "SELECT tag,name,0 AS priority FROM general_tag_catalog WHERE deleted=0 "
                "UNION ALL SELECT tc.tag,tc.name,1 FROM tag_catalog tc "
                "WHERE tc.deleted=0 AND (?='admin' OR EXISTS "
                "(SELECT 1 FROM agent_groups WHERE agent_id=? AND brand=tc.group_id)) "
                "UNION ALL SELECT DISTINCT tt.tag,tt.tag,2 FROM thread_tags tt "
                "JOIN threads t ON t.id=tt.thread_id JOIN chats c ON c.id=t.chat_id "
                "WHERE t.closed_at IS NOT NULL AND " + CHAT_SCOPE,
                (user["role"], user["id"], user["role"], user["id"])).fetchall()
        choices = {}
        for row in sorted(rows, key=lambda row: (row["priority"], row["tag"], row["name"])):
            choices.setdefault(row["tag"], {"tag": row["tag"], "name": row["name"]})
        return {"items": sorted(choices.values(), key=lambda item: (item["name"].casefold(), item["tag"]))}

    @app.get("/api/admin/tags/{group_id}")
    def get_tags(group_id: str, request: Request):
        admin(request)
        with store.connect() as db:
            db.begin_read()
            tag_group(db, group_id)
            return tag_catalog(db, group_id)

    @app.post("/api/admin/tags/{group_id}")
    def create_tag(group_id: str, body: TagCreate, request: Request):
        user = admin(request)
        try:
            tag, _ = normalize_tag(body.name)
        except ValueError as error:
            fail(422, str(error))
        with store.connect() as db:
            db.begin_write()
            tag_group(db, group_id)
            exists = (db.execute("SELECT 1 FROM general_tag_catalog WHERE tag=? AND deleted=0", (tag,))
                      if group_id == GENERAL else db.execute(
                          "SELECT 1 FROM tag_catalog WHERE group_id=? AND tag=? AND deleted=0", (group_id, tag)))
            if exists.fetchone():
                fail(409, "Tag sudah ada pada grup ini")
            register_tag(db, group_id, body.name, user["id"], now())
        return {"ok": True}

    @app.put("/api/admin/tags/{group_id}/policy")
    def set_tag_policy(group_id: str, body: TagPolicy, request: Request):
        admin(request)
        with store.connect() as db:
            db.begin_write()
            tag_group(db, group_id)
            if group_id == GENERAL:
                db.execute("INSERT INTO general_tag_policy VALUES (1,?) ON CONFLICT(id) "
                           "DO UPDATE SET remind=excluded.remind", (body.remind,))
            else:
                db.execute("INSERT INTO tag_policy VALUES (?,?) ON CONFLICT(group_id) "
                           "DO UPDATE SET remind=excluded.remind", (group_id, body.remind))
        return {"ok": True}

    @app.delete("/api/admin/tags/{group_id}/{tag}")
    def delete_tag(group_id: str, tag: str, request: Request):
        admin(request)
        with store.connect() as db:
            db.begin_write()
            tag_group(db, group_id)
            deleted = (db.execute("UPDATE general_tag_catalog SET deleted=1 WHERE tag=? AND deleted=0", (tag,))
                       if group_id == GENERAL else db.execute(
                           "UPDATE tag_catalog SET deleted=1 WHERE group_id=? AND tag=? AND deleted=0", (group_id, tag)))
            if not deleted.rowcount:
                fail(404, "Tag tidak ditemukan")
        return {"ok": True}

    @app.put("/api/admin/access-restrictions")
    def save_access_restrictions(body: AccessPolicy, request: Request):
        user = admin(request)
        if access is None:
            fail(503, "Sinkronisasi Cloudflare belum dikonfigurasi.")
        if getattr(request.state, "ip_source", None) not in {"cloudflare_tunnel", "ipv4_edge"}:
            fail(403, "Ubah whitelist melalui dashboard staging agar IP admin terverifikasi.")
        try:
            return access.save(body.enabled, body.ips, body.revision, request.client.host, user["id"])
        except ValueError as error:
            fail(400, str(error))
        except AccessConflict as error:
            fail(409, str(error))
        except CloudflareError as error:
            fail(502, str(error) + " Sinkronisasi belum selesai; akses tetap dibatasi.")

    @app.get("/api/agent/canned-responses")
    def canned_responses(request: Request, group_id: str = Query(min_length=1, max_length=64)):
        user = agent(request)
        with store.connect() as db:
            if not can_access(db, user, group_id):
                fail(403, "Template grup ini tidak dapat diakses")
            if group_id != GENERAL and not group_archive.is_active(db, group_id):
                fail(404, "Grup tidak ditemukan")
        shared = store.canned_responses(group_id, include_general=True)
        with store.connect() as db:
            private = [dict(row) for row in db.execute(
                "SELECT group_id,shortcut,text,'private' AS scope FROM private_canned "
                "WHERE agent_id=? AND group_id=? ORDER BY shortcut", (user["id"], group_id))]
        return [*shared, *private]

    @app.put("/api/agent/canned-responses/{group_id}/{shortcut}")
    def save_private_canned(group_id: str, shortcut: str, body: CannedResponse, request: Request):
        user = agent(request)
        with store.connect() as db:
            if not can_access(db, user, group_id):
                fail(403, "Template grup ini tidak dapat diakses")
            if not group_archive.is_active(db, group_id):
                fail(404, "Grup tidak ditemukan")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", shortcut):
                fail(422, "Shortcut harus 1-64 huruf kecil, angka, - atau _")
            db.execute("INSERT INTO private_canned VALUES (?,?,?,?) ON CONFLICT(agent_id,group_id,shortcut) "
                       "DO UPDATE SET text=excluded.text", (user["id"], group_id, shortcut, clean(body.text, "Template")))
        return {"ok": True}

    @app.delete("/api/agent/canned-responses/{group_id}/{shortcut}")
    def delete_private_canned(group_id: str, shortcut: str, request: Request):
        user = agent(request)
        with store.connect() as db:
            if not db.execute("DELETE FROM private_canned WHERE agent_id=? AND group_id=? AND shortcut=?",
                              (user["id"], group_id, shortcut)).rowcount:
                fail(404, "Template pribadi tidak ditemukan")
        return {"ok": True}

    @app.post("/api/agent/canned-import")
    def import_canned(body: CannedImport, request: Request):
        user = admin(request) if body.scope == "shared" else agent(request)
        with store.connect() as db:
            db.begin_write()
            if not can_access(db, user, body.group_id):
                fail(403, "Template grup ini tidak dapat diakses")
            if not (body.group_id == GENERAL and body.scope == "shared") and not group_archive.is_active(
                    db, body.group_id):
                fail(404, "Grup tidak ditemukan")
            seen = set()
            for item in body.items:
                if set(item) != {"shortcut", "text"}:
                    fail(422, "Setiap template memerlukan shortcut dan text")
                shortcut, text = item["shortcut"], clean(item["text"], "Template")
                if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", shortcut) or shortcut in seen or len(text) > 4000:
                    fail(422, "Shortcut tidak valid/duplikat atau teks melebihi 4000 karakter")
                seen.add(shortcut)
                if body.scope == "shared":
                    if body.group_id == GENERAL:
                        db.execute("INSERT INTO general_canned_responses VALUES (?,?) ON CONFLICT(shortcut) "
                                   "DO UPDATE SET text=excluded.text", (shortcut, text))
                    else:
                        db.execute("INSERT INTO canned_responses VALUES (?,?,?) ON CONFLICT(group_id,shortcut) "
                                   "DO UPDATE SET text=excluded.text", (body.group_id, shortcut, text))
                else:
                    db.execute("INSERT INTO private_canned VALUES (?,?,?,?) ON CONFLICT(agent_id,group_id,shortcut) "
                               "DO UPDATE SET text=excluded.text", (user["id"], body.group_id, shortcut, text))
        return {"imported": len(seen)}

    @app.put("/api/admin/canned-responses/{group_id}/{shortcut}")
    def save_canned_response(group_id: str, shortcut: str, body: CannedResponse, request: Request):
        admin(request)
        try:
            store.save_canned_response(group_id, shortcut, body.text)
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.delete("/api/admin/canned-responses/{group_id}/{shortcut}")
    def delete_canned_response(group_id: str, shortcut: str, request: Request):
        admin(request)
        with store.connect() as db:
            deleted = (db.execute("DELETE FROM general_canned_responses WHERE shortcut=?", (shortcut,))
                       if group_id == GENERAL else db.execute(
                           "DELETE FROM canned_responses WHERE group_id=? AND shortcut=?", (group_id, shortcut)))
            if not deleted.rowcount:
                fail(404, "Template tidak ditemukan")
        return {"ok": True}

    @app.put("/api/admin/groups/{group_id}")
    def save_group(group_id: str, body: GroupSettings, request: Request):
        admin(request)
        try:
            store.save_group(group_id, body.name)
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.post("/api/admin/groups")
    def create_group(body: GroupDefinition, request: Request):
        admin(request)
        try:
            group_id = store.create_group(body.name, body.members)
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True, "id": group_id}

    @app.put("/api/admin/groups/{group_id}/definition")
    def update_group(group_id: str, body: GroupDefinition, request: Request):
        admin(request)
        try:
            store.update_group(group_id, body.name, body.members)
        except LookupError as exc:
            fail(404, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.delete("/api/admin/groups/{group_id}")
    def delete_group(group_id: str, request: Request):
        actor = admin(request)
        try:
            store.archive_group(group_id, actor["id"])
        except LookupError as exc:
            fail(404, str(exc))
        except ValueError as exc:
            fail(409, str(exc))
        except RuntimeError as exc:
            fail(503, str(exc))
        _LOGGER.info("Grup diarsipkan oleh admin actor=%s group=%s", actor["id"], group_id)
        return {"ok": True}

    @app.put("/api/admin/groups/{group_id}/logo")
    def save_group_logo(group_id: str, body: GroupLogoUpload, request: Request):
        admin(request)
        try:
            photo = base64.b64decode(body.photo, validate=True)
            store.save_group_logo(group_id, photo)
        except (ValueError, binascii.Error) as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.delete("/api/admin/groups/{group_id}/logo")
    def remove_group_logo(group_id: str, request: Request):
        admin(request)
        try:
            store.remove_group_logo(group_id)
        except ValueError as exc:
            fail(404, str(exc))
        return {"ok": True}

    @app.put("/api/admin/widgets/{widget_id}")
    def save_widget(widget_id: str, body: WidgetSettings, request: Request):
        admin(request)
        try:
            store.save_widget(widget_id, **body.model_dump())
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.post("/api/admin/agents")
    def create_agent(body: NewAgent, request: Request):
        admin(request)
        try:
            store.create_agent(body.name, body.password, groups=body.groups,
                               actor_token=request.cookies["agent_session"])
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.put("/api/admin/agents/{agent_id}")
    def configure_agent(agent_id: str, body: AgentPolicy, request: Request):
        admin(request)
        with store.connect() as db:
            target = db.execute("SELECT name FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not target:
            fail(404, "Agen tidak ditemukan")
        try:
            store.configure_agent(target["name"], role=None, groups=body.groups, chat_limit=body.chat_limit)
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.put("/api/admin/agents/{agent_id}/password")
    def reset_agent_password(agent_id: str, body: AgentPassword, request: Request):
        actor = admin(request)
        try:
            preserve_ai = store.reset_agent_password(agent_id, body.password, actor_id=actor["id"])
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True, **({"ai_session_preserved": True} if preserve_ai else {})}

    @app.delete("/api/admin/agents/{agent_id}/login-attempts")
    def reset_agent_login_attempts(agent_id: str, request: Request):
        actor = admin(request)
        try:
            cleared = store.reset_agent_login_attempts(request.cookies["agent_session"], agent_id)
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        _LOGGER.info("Reset percobaan login oleh admin actor=%s target=%s cleared=%d",
                     actor["id"], agent_id, cleared)
        return {"ok": True, "cleared_attempts": cleared}

    @app.put("/api/admin/agents/{agent_id}/role")
    def change_agent_role(agent_id: str, body: AgentRole, request: Request):
        admin(request)
        try:
            store.change_agent_role(request.cookies["agent_session"], agent_id, body.role)
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True}

    @app.put("/api/admin/agents/{agent_id}/profile")
    def update_agent_profile(agent_id: str, body: AgentProfile, request: Request):
        admin(request)
        try:
            photo = base64.b64decode(body.photo, validate=True) if body.photo is not None else None
            store.update_agent_profile(request.cookies["agent_session"], agent_id, body.display_name,
                                       photo=photo, remove_photo=body.remove_photo)
        except (ValueError, binascii.Error) as exc:
            fail(422, str(exc))
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        return {"ok": True}

    @app.put("/api/admin/agents/{agent_id}/suspension")
    def suspend_agent(agent_id: str, body: AgentSuspension, request: Request):
        admin(request)
        transferred = queued = 0
        try:
            with store.connect() as db:
                db.begin_write()
                store.set_agent_suspended(db, request.cookies["agent_session"], agent_id, body.suspended)
                if body.suspended:
                    for chat in db.execute("SELECT * FROM chats WHERE agent_id=? AND status IN ('active','inactive') "
                                           "ORDER BY created_at,id", (agent_id,)).fetchall():
                        waiting_human = bool(db.execute("SELECT 1 FROM handoff_waits WHERE thread_id=?",
                                                       (chat["current_thread_id"],)).fetchone())
                        timestamp = time.time()
                        target = available_agent(db, chat, timestamp, humans_only=waiting_human, prefer_ai=False)
                        if target:
                            assign(db, chat, target, timestamp,
                                   f"Agen sebelumnya disuspend; chat dipindahkan ke {target['name']}.")
                            transferred += 1
                        else:
                            db.execute("DELETE FROM handoff_waits WHERE thread_id=?", (chat["current_thread_id"],))
                            db.execute("UPDATE chats SET status='queued',agent_id=NULL,assigned_at=NULL,routing_humans_only=? WHERE id=?",
                                       (int(waiting_human), chat["id"]))
                            event(db, chat["id"], "Sistem", "system",
                                  "Agen sebelumnya disuspend; belum ada penerima yang tersedia. Chat masuk antrean.")
                            queued += 1
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(422, str(exc))
        return {"ok": True, "suspended": body.suspended, "transferred": transferred, "queued": queued}

    @app.put("/api/admin/agents/{agent_id}/status")
    def set_agent_status(agent_id: str, body: AgentStatus, request: Request, response: Response):
        actor = admin(request)
        try:
            with store.connect() as db:
                db.begin_write()
                owner_id = knowledge_base._settings(db)["owner_id"] if multi_ai_enabled else None
                roster = ai_roster._active(db, owner_id)[1] if owner_id else []
                if agent_id in roster:
                    if knowledge_base._admin(db, request.cookies["agent_session"]) != owner_id:
                        raise PermissionError("Hanya owner yang dapat mengatur ACC agen AI")
                    if body.status == "logged_out":
                        raise PermissionError("ACC AI tidak mencabut sesi atau menghentikan worker")
                    target = db.execute("SELECT suspended FROM agents WHERE id=?", (agent_id,)).fetchone()
                    if not target:
                        raise LookupError("Agen AI tidak ditemukan")
                    if target["suspended"]:
                        raise ValueError("Agen AI disuspend")
                    if body.status == "accepting":
                        if not db.execute("SELECT 1 FROM agent_groups WHERE agent_id=?", (agent_id,)).fetchone():
                            raise ValueError("Agen AI belum memiliki grup")
                        if (not worker_enabled(db, agent_id)
                                or not db.execute("SELECT 1 FROM machine_presence WHERE agent_id=?", (agent_id,)).fetchone()
                                or not online(db, agent_id)):
                            raise ValueError("Worker AI belum siap; aktifkan worker sebelum menyalakan ACC")
                    db.execute("UPDATE agents SET accepting=? WHERE id=?",
                               (int(body.status == "accepting"), agent_id))
                else:
                    store.set_agent_status(db, request.cookies["agent_session"], agent_id, body.status,
                                           online=online(db, agent_id))
        except LookupError as exc:
            fail(404, str(exc))
        except PermissionError as exc:
            fail(403, str(exc))
        except ValueError as exc:
            fail(409, str(exc))
        _LOGGER.info("Status agen diubah admin actor=%s target=%s status=%s", actor["id"], agent_id, body.status)
        if body.status == "logged_out" and agent_id == actor["id"]:
            response.delete_cookie("agent_session", path="/")
        if not routing_active:
            maintain()
        return {"ok": True, "status": body.status}

    def resolve_form(db, body: NewChat):
        name, category = clean(body.name, "Nama"), body.category.strip()
        login_id = clean(body.login_id, "ID / Username")
        if body.widget_id is not None:
            config = db.execute("SELECT * FROM widgets WHERE id=?", (body.widget_id,)).fetchone()
            if not config or not group_archive.is_active(db, config["group_id"]):
                fail(422, "Widget tidak ditemukan")
            if body.brand is not None:
                fail(422, "Tujuan chat ditentukan oleh konfigurasi widget, bukan brand")
            if config["select_group"]:
                if not db.execute("SELECT 1 FROM widget_groups WHERE widget_id=? AND group_id=?",
                                  (body.widget_id, body.group_id)).fetchone():
                    fail(422, "Pilih grup tujuan yang tersedia pada form")
                group_id = body.group_id
            else:
                group_id = config["group_id"]
                if body.group_id is not None and body.group_id != group_id:
                    fail(422, "Grup tujuan tidak sesuai konfigurasi widget")
            categories, required = json.loads(config["categories"]), config["category_required"]
        else:
            group_id = body.brand
            if not group_archive.is_active(db, group_id):
                fail(422, "Grup tidak dikenal")
            if body.group_id is not None:
                fail(422, "Gunakan widget_id untuk konfigurasi form")
            categories, required = DEFAULT_CATEGORIES, True
        if (required and not category) or (category and category not in categories):
            fail(422, "Keperluan tidak dikenal; pilih dari form yang tersedia")
        extra = db.execute("SELECT form_fields FROM widget_options WHERE widget_id=?", (body.widget_id,)).fetchone()
        try:
            form_answers(json.loads(extra["form_fields"]) if extra else [], body.answers)
        except ValueError as error:
            fail(422, str(error))
        return group_id, name, login_id, category

    def begin_thread(db, chat_id, body, values, request):
        _, name, login_id, category = values
        thread_id, timestamp = new_identifier(db, "thread"), now()
        sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM threads WHERE chat_id=?", (chat_id,)).fetchone()[0]
        db.execute("INSERT INTO threads (id,chat_id,sequence,created_at,customer_name,login_id,category) "
                   "VALUES (?,?,?,?,?,?,?)", (thread_id, chat_id, sequence, timestamp, name, login_id, category))
        db.execute("UPDATE chats SET current_thread_id=?,customer_name=?,login_id=?,category=?,widget_id=?,"
                   "status='queued',agent_id=NULL,assigned_at=NULL,first_response_at=NULL,last_message_at=? WHERE id=?",
                   (thread_id, name, login_id, category, body.widget_id, time.time(), chat_id))
        db.execute("DELETE FROM response_timeouts WHERE chat_id=?", (chat_id,))
        observe_visitor(db, chat_id, request, body.visit)
        db.execute("INSERT INTO routing_history(chat_id,thread_id,status,occurred_at) VALUES (?,?,'queued',?)",
                   (chat_id, thread_id, timestamp))
        if body.visitor_id:
            linked = db.execute("SELECT * FROM website_visitors WHERE id=?", (str(body.visitor_id),)).fetchone()
            if (not linked or linked["widget_id"] != body.widget_id or not body.visitor_token
                    or not hmac.compare_digest(linked["token_hash"], digest(body.visitor_token))):
                fail(422, "Identitas pengunjung tidak sesuai widget")
            db.execute("UPDATE website_visitors SET chat_id=?,invitation=NULL WHERE id=?",
                       (chat_id, linked["id"]))
        event(db, chat_id, "Sistem", "system", "Chat masuk ke antrean agen.")
        fields = [{"id": "login_id", "label": "ID / Username", "answer": login_id},
                  {"id": "category", "label": "Keperluan", "answer": category}]
        extra = db.execute("SELECT form_fields,welcome_message FROM widget_options WHERE widget_id=?", (body.widget_id,)).fetchone()
        fields.extend(form_answers(json.loads(extra["form_fields"]) if extra else [], body.answers))
        config = db.execute("SELECT title,categories,category_required FROM widgets WHERE id=?", (body.widget_id,)).fetchone()
        definition = [
            {"id": "login_id", "label": "ID / Username", "type": "text", "required": True, "options": []},
            {"id": "category", "label": "Keperluan", "type": "select",
             "required": bool(config["category_required"]) if config else True,
             "options": json.loads(config["categories"]) if config else DEFAULT_CATEGORIES},
            *(json.loads(extra["form_fields"]) if extra else []),
        ]
        available = any(person["accepting"] and online(db, person["id"], values[0])
                        for person in db.execute("SELECT a.id,a.accepting FROM agents a JOIN agent_groups ag "
                                                 "ON ag.agent_id=a.id WHERE ag.brand=?", (values[0],)))
        db.execute("INSERT INTO thread_report_context VALUES (?,?,?,?,?)",
                   (thread_id, body.widget_id, values[0], int(available), json.dumps(definition, ensure_ascii=False)))
        event(db, chat_id, name, "filled_form", json.dumps(fields, ensure_ascii=False))
        if extra and extra["welcome_message"]:
            event(db, chat_id, config["title"], "welcome", extra["welcome_message"])
        return thread_id

    def new_conversation(db, body, values, customer_id, token, request):
        group_id, name, login_id, category = values
        chat_id, timestamp = new_identifier(db, "chat"), now()
        db.execute("INSERT INTO chats (id,customer_token_hash,brand,customer_name,login_id,category,status,"
                   "created_at,updated_at,last_message_at,widget_id,customer_id) VALUES (?,?,?,?,?,?,'queued',?,?,?,?,?)",
                   (chat_id, digest(token), group_id, name, login_id, category, timestamp, timestamp,
                    time.time(), body.widget_id, customer_id))
        return chat_id, begin_thread(db, chat_id, body, values, request)

    @app.post("/api/customer/chats")
    def create_chat(body: NewChat, request: Request):
        with store.connect() as db:
            db.begin_write()
            values = resolve_form(db, body)
            scope = f"widget:{body.widget_id}" if body.widget_id else f"group:{values[0]}"
            token = request.headers.get("x-customer-session")
            if token is not None:
                profile = db.execute("SELECT * FROM customers WHERE token_hash=? AND scope=?",
                                     (digest(token), scope)).fetchone()
                if not profile:
                    fail(401, "Identitas pelanggan tidak sesuai widget ini")
                customer_id = profile["id"]
            else:
                token, customer_id = secrets.token_urlsafe(32), str(uuid.uuid4())
                db.execute("INSERT INTO customers VALUES (?,?,?,?)", (customer_id, scope, digest(token), now()))
            chat_id, thread_id = new_conversation(db, body, values, customer_id, token, request)
        maintain()
        return {"chat_id": chat_id, "token": token, "customer_id": customer_id, "thread_id": thread_id}

    @app.post("/api/customer/chats/{chat_id}/threads")
    def start_thread(chat_id: str, body: NewThread, request: Request):
        key = request_key(request)
        fingerprint_body = body.model_dump(mode="json")
        for field in ("answers", "visitor_id", "visitor_token"):
            if not fingerprint_body[field]:
                fingerprint_body.pop(field)
        fingerprint = digest(json.dumps(fingerprint_body, sort_keys=True))
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        with store.connect() as db:
            db.begin_write()
            chat = customer(db, chat_id, request, observe=False)
            previous_thread_id = resolve_identifier(db, "thread", body.previous_thread_id)
            previous = db.execute("SELECT * FROM thread_starts WHERE source_chat_id=? AND request_id=?",
                                  (chat_id, key)).fetchone()
            if previous:
                if previous["fingerprint"] != fingerprint:
                    legacy = db.execute(
                        "SELECT legacy_id FROM chat_identifier_aliases WHERE kind='thread' AND canonical_id=?",
                        (previous_thread_id,)).fetchone()
                    equivalent = {digest(json.dumps({**fingerprint_body, "previous_thread_id": identity},
                                                    sort_keys=True))
                                  for identity in {previous_thread_id, legacy[0] if legacy else previous_thread_id}}
                    if previous["fingerprint"] not in equivalent:
                        fail(409, "Idempotency-Key sudah digunakan untuk form yang berbeda")
                return {"chat_id": previous["chat_id"], "thread_id": previous["thread_id"],
                        "customer_id": chat["customer_id"], "token": token}
            if chat["status"] != "closed" or previous_thread_id != chat["current_thread_id"]:
                fail(409, "Hanya thread terbaru yang sudah ditutup dapat memulai kunjungan baru")
            if db.execute("SELECT 1 FROM thread_starts WHERE source_chat_id=? AND source_thread_id=?",
                          (chat_id, previous_thread_id)).fetchone():
                fail(409, "Kunjungan berikutnya sudah dimulai; muat ulang identitas percakapan")
            values = resolve_form(db, body)
            if body.widget_id != chat["widget_id"]:
                profile_scope = db.execute("SELECT scope FROM customers WHERE id=?", (chat["customer_id"],)).fetchone()[0]
                if (chat["widget_id"] is not None or body.widget_id is None or values[0] != chat["brand"]
                        or db.execute("SELECT select_group FROM widgets WHERE id=?", (body.widget_id,)).fetchone()[0]
                        or profile_scope not in {f"group:{chat['brand']}", f"widget:{body.widget_id}"}):
                    fail(422, "Sesi pelanggan tidak sesuai widget; riwayat lama tidak dipindahkan")
                db.execute("UPDATE customers SET scope=? WHERE id=?", (f"widget:{body.widget_id}", chat["customer_id"]))
            if values[0] == chat["brand"] and (len(chat_id) == 10 or not short_ids_enabled(db)):
                result_chat, result_thread = chat_id, begin_thread(db, chat_id, body, values, request)
            else:
                result_chat, result_thread = new_conversation(db, body, values, chat["customer_id"], token, request)
            db.execute("INSERT INTO thread_starts VALUES (?,?,?,?,?,?)",
                       (chat_id, key, previous_thread_id, fingerprint, result_chat, result_thread))
        maintain()
        return {"chat_id": result_chat, "thread_id": result_thread, "customer_id": chat["customer_id"], "token": token}

    @app.get("/api/customer/chats/{chat_id}")
    def get_customer_chat(chat_id: str, request: Request, thread_id: str | None = Query(default=None, max_length=36)):
        with store.connect() as db:
            return public_chat(db, customer(db, chat_id, request), False, thread_id)

    @app.post("/api/customer/chats/{chat_id}/ipv4", status_code=204)
    def customer_ipv4_probe(chat_id: str, request: Request):
        """Hanya lewat gateway IPv4: mencatat IPv4 publik asli pelanggan untuk pencocokan riwayat login panel."""
        if getattr(request.state, "ip_source", None) != "ipv4_edge":
            fail(404, "Tidak ditemukan")
        with store.connect() as db:
            customer(db, chat_id, request)
        return Response(status_code=204)

    @app.post("/api/customer/chats/{chat_id}/close")
    def customer_close(chat_id: str, request: Request):
        with store.connect() as db:
            db.begin_write()
            chat = customer(db, chat_id, request, observe=False)
            if request.headers.get("x-chat-thread") != chat["current_thread_id"]:
                fail(409, "Thread berubah atau X-Chat-Thread belum diberikan; muat ulang percakapan sebelum bertindak")
            if chat["status"] != "closed":
                finish_thread(db, chat)
                event(db, chat_id, "Sistem", "system", "Chat ditutup oleh pelanggan.")
        return {"ok": True}

    @app.post("/api/customer/chats/{chat_id}/messages")
    def customer_message(chat_id: str, body: Message, request: Request):
        text = clean(body.text, "Pesan")
        key, fingerprint = request_key(request), digest("message:" + text)
        with store.connect() as db:
            db.begin_write()
            chat = customer(db, chat_id, request)
            current_thread(db, chat, request)
            existing = previous_request(db, chat_id, "customer", key, fingerprint)
            if existing:
                return {"event_id": existing}
            if chat["status"] == "closed":
                fail(409, "Chat sudah ditutup")
            event_id = event(db, chat_id, chat["customer_name"], "message", text)
            remember_request(db, chat_id, "customer", key, fingerprint, event_id)
        return {"event_id": event_id}

    @app.post("/api/agent/login")
    def login(body: Login, response: Response, request: Request):
        try:
            token = store.login(body.name.strip(), body.password, request.client.host)
        except LoginLimited as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": "900"}) from exc
        if not token:
            fail(401, "Nama atau password salah")
        response.set_cookie("agent_session", token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", max_age=8 * 3600, path="/")
        return {"ok": True}

    @app.put("/api/agent/password")
    def change_password(body: OwnPassword, request: Request):
        user = agent(request)
        # Lewat login() agar tebakan password lama kena batas percobaan yang sama.
        try:
            verified = store.login(user["login_name"], body.current_password, request.client.host)
        except LoginLimited as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": "900"}) from exc
        # Bukan 401: dashboard menganggap 401 sebagai sesi berakhir.
        if not verified:
            fail(403, "Password lama salah")
        if body.password == body.current_password:
            fail(422, "Password baru harus berbeda dari password lama")
        try:
            store.change_own_password(request.cookies["agent_session"], body.password)
        except PermissionError as exc:
            fail(401, str(exc))
        return {"ok": True}

    @app.post("/api/agent/logout")
    def logout(request: Request, response: Response):
        user = agent(request)
        store.logout(request.cookies["agent_session"])
        response.delete_cookie("agent_session", path="/")
        return {"ok": True, "agent": user["name"]}

    @app.get("/api/machine/me")
    def machine_me(request: Request):
        with store.connect() as db:
            user = machine(request, db)
            return {**user, "ha_control": shared_control_enabled(db),
                    "lease_seconds": machine_lease_seconds(db),
                    "knowledge_document_enabled": knowledge_document_enabled,
                    "ai_settings_enabled": ai_config is not None}

    @app.get("/api/machine/knowledge")
    def machine_knowledge(request: Request):
        require_knowledge()
        with store.connect() as db:
            db.begin_read()
            user = machine(request, db)
            try:
                if multi_ai_enabled and user["id"] != knowledge_base._settings(db)["owner_id"]:
                    user, _ = worker_state_identity(db, request)
                return knowledge_base.read_machine(db, user, allow_roster=multi_ai_enabled)
            except PermissionError as exc:
                fail(403, str(exc))
            except ValueError as exc:
                fail(503, str(exc))

    @app.get("/api/machine/knowledge/document")
    def machine_knowledge_document(request: Request):
        require_knowledge_document()
        with store.connect() as db:
            db.begin_read()
            user = machine(request, db)
            try:
                if multi_ai_enabled and user["id"] != knowledge_base._settings(db)["owner_id"]:
                    user, _ = worker_state_identity(db, request)
                return knowledge_base.read_document_machine(db, user, allow_roster=multi_ai_enabled)
            except PermissionError as exc:
                fail(403, str(exc))
            except ValueError as exc:
                fail(503, str(exc))

    def worker_state_identity(db, request):
        user = machine(request, db)
        if not {"employee:run", "presence:write"} <= set(user["scopes"]):
            fail(403, "State worker memerlukan scope employee:run dan presence:write")
        worker_lease(db, user, request.headers.get("x-worker-id", ""))
        groups_json = json.dumps(sorted(user["groups"]), separators=(",", ":"))
        return user, groups_json

    @app.get("/api/machine/ai-settings")
    def machine_ai_settings(request: Request, response: Response):
        config = require_ai_config()
        response.headers["Cache-Control"] = "no-store"
        with store.connect() as db:
            db.begin_read()
            user, _ = worker_state_identity(db, request)
            try:
                if multi_ai_enabled and user["id"] != knowledge_base._settings(db)["owner_id"]:
                    return ai_agent_settings.AgentAISettings(config).read_machine(db, user)
                return config.read_machine(db, user)
            except PermissionError as exc:
                fail(403, str(exc))
            except ValueError as exc:
                fail(503, str(exc))

    @app.get("/api/machine/harness")
    def machine_harness(request: Request, response: Response):
        service = require_harness()
        response.headers["Cache-Control"] = "no-store"
        with store.connect() as db:
            db.begin_read()
            worker_state_identity(db, request)
            try:
                return {"tools": service.machine_tools(db)}
            except ValueError as exc:
                fail(503, str(exc))

    @app.post("/api/machine/harness/{name}")
    async def machine_harness_run(name: str, body: HarnessRun, request: Request):
        service = require_harness()
        key = request_key(request)

        def reserve():
            with store.connect() as db:
                db.begin_write()
                user, _ = worker_state_identity(db, request)
                chat = db.execute("SELECT * FROM chats WHERE id=?", (body.chat_id,)).fetchone()
                if not chat or chat["brand"] not in user["groups"]:
                    fail(404, "Chat tidak ditemukan")
                if request.headers.get("x-chat-thread") != chat["current_thread_id"]:
                    machine_conflict("thread_changed", "Thread berubah atau X-Chat-Thread belum diberikan")
                if chat["status"] not in {"active", "inactive"} or chat["agent_id"] != user["id"]:
                    machine_conflict("owner_changed", "Chat harus aktif dan menjadi tanggung jawab bot ini")
                if db.execute("SELECT 1 FROM handoff_waits WHERE thread_id=?",
                              (chat["current_thread_id"],)).fetchone():
                    machine_conflict("handoff_pending", "Chat sedang menunggu CS manusia")
                return harness_call(service.prepare_run, db, user, chat, name, body.arguments, body.consent, key)

        plan = await run_in_threadpool(reserve)
        if "replay" in plan:
            return plan["replay"]
        status, http_status, result = await harness.execute(plan, transport=harness_transport)

        def finish():
            with store.connect() as db:
                db.begin_write()
                service.finish_run(db, plan["run_id"], status, http_status, result)
        await run_in_threadpool(finish)
        return {**result, "run_status": status}

    def worker_state_access(db, request, name):
        if name not in WORKER_STATE_NAMES:
            fail(404, "Nama state worker tidak dikenal")
        user, groups_json = worker_state_identity(db, request)
        row = db.execute(
            "SELECT groups_json,payload,revision FROM machine_worker_state WHERE agent_id=? AND name=?",
            (user["id"], name)).fetchone()
        if row and row["groups_json"] != groups_json:
            machine_conflict("state_groups", "Grup state tidak cocok; periksa migrasi grant worker")
        return user, groups_json, row

    @app.get("/api/machine/worker-state/{name}")
    def machine_worker_state(name: str, request: Request):
        with store.connect() as db:
            db.begin_read()
            _, _, row = worker_state_access(db, request, name)
            if row is None:
                fail(404, "State worker belum diinisialisasi")
            return {"revision": row["revision"], "payload": row["payload"]}

    @app.post("/api/machine/worker-state/{name}")
    def save_machine_worker_state(name: str, body: WorkerStateUpdate, request: Request):
        try:
            if len(body.payload.encode("utf-8")) > 2 * 1024 * 1024:
                fail(422, "State worker terlalu besar")
            payload = json.loads(body.payload)
        except (ValueError, RecursionError, UnicodeEncodeError):
            fail(422, "State worker harus berupa objek JSON valid")
        if not isinstance(payload, dict):
            fail(422, "State worker harus berupa objek JSON")
        with store.connect() as db:
            db.begin_write()
            user, groups_json, row = worker_state_access(db, request, name)
            current = row["revision"] if row else 0
            if current != body.revision:
                machine_conflict("state_revision", "State worker berubah; jangan menimpa data baru")
            revision = current + 1
            db.execute(
                "INSERT INTO machine_worker_state(agent_id,name,groups_json,payload,revision) VALUES (?,?,?,?,?) "
                "ON CONFLICT(agent_id,name) DO UPDATE SET payload=excluded.payload,revision=excluded.revision",
                (user["id"], name, groups_json, body.payload, revision))
        return {"revision": revision}

    def journal_key(entry):
        action = entry.action
        if entry.kind == "auxiliary":
            return digest(f"auxiliary:{action.request_id}")
        return digest(f"{action.chat_id}:{action.thread_id}:{action.revision}")

    @app.get("/api/machine/worker-journal/pending")
    def pending_worker_journal(request: Request):
        with store.connect() as db:
            db.begin_read()
            user, groups_json = worker_state_identity(db, request)
            rows = db.execute(
                "SELECT groups_json,payload FROM machine_worker_journal "
                "WHERE agent_id=? AND status='pending' ORDER BY journal_key LIMIT 100",
                (user["id"],)).fetchall()
            if any(row["groups_json"] != groups_json for row in rows):
                machine_conflict("state_groups", "Grup jurnal tidak cocok dengan grant worker")
            return {"entries": [json.loads(row["payload"]) for row in rows]}

    @app.get("/api/machine/worker-journal/{key}")
    def get_worker_journal(key: str, request: Request):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            fail(404, "Jurnal tidak ditemukan")
        with store.connect() as db:
            db.begin_read()
            user, groups_json = worker_state_identity(db, request)
            row = db.execute("SELECT groups_json,status,payload FROM machine_worker_journal "
                             "WHERE agent_id=? AND journal_key=?", (user["id"], key)).fetchone()
            if row is None:
                fail(404, "Jurnal tidak ditemukan")
            if row["groups_json"] != groups_json:
                machine_conflict("state_groups", "Grup jurnal tidak cocok dengan grant worker")
            return {"status": row["status"], "entry": json.loads(row["payload"])}

    @app.post("/api/machine/worker-journal")
    def create_worker_journal(body: WorkerJournalEntry, request: Request):
        value = body.model_dump(mode="json")
        if body.action.handoff_template is None:
            del value["action"]["handoff_template"]
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
        key = journal_key(body)
        action = body.action
        with store.connect() as db:
            db.begin_write()
            user, groups_json = worker_state_identity(db, request)
            if action.actor_id != user["id"] or action.group_id not in user["groups"]:
                fail(403, "Jurnal di luar akun atau grup worker")
            validate_handoff_template(action)
            if action.origin.rstrip("/") != str(request.base_url).rstrip("/"):
                fail(422, "Origin jurnal tidak cocok dengan API lokal")
            if body.kind == "auxiliary" and action.action not in {"reply", "hold"}:
                fail(422, "Aksi tambahan hanya mendukung reply atau hold")
            previous = db.execute(
                "SELECT groups_json,payload,status FROM machine_worker_journal "
                "WHERE agent_id=? AND journal_key=?", (user["id"], key)).fetchone()
            if previous:
                if previous["groups_json"] != groups_json:
                    machine_conflict("state_groups", "Grup jurnal tidak cocok dengan grant worker")
                if previous["payload"] != payload:
                    machine_conflict("journal_changed", "Jurnal keputusan sudah ada dengan isi berbeda")
                return {"key": key, "status": previous["status"]}
            db.execute("INSERT INTO machine_worker_journal VALUES (?,?,?,?,'pending')",
                       (user["id"], key, groups_json, payload))
        return {"key": key, "status": "pending"}

    @app.post("/api/machine/worker-journal/{key}/finish")
    def finish_worker_journal(key: str, body: WorkerJournalFinish, request: Request):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            fail(404, "Jurnal tidak ditemukan")
        with store.connect() as db:
            db.begin_write()
            user, groups_json = worker_state_identity(db, request)
            row = db.execute("SELECT groups_json,status FROM machine_worker_journal "
                             "WHERE agent_id=? AND journal_key=?", (user["id"], key)).fetchone()
            if row is None:
                fail(404, "Jurnal tidak ditemukan")
            if row["groups_json"] != groups_json:
                machine_conflict("state_groups", "Grup jurnal tidak cocok dengan grant worker")
            if row["status"] not in {"pending", body.status}:
                machine_conflict("journal_changed", "Hasil jurnal sudah berbeda")
            db.execute("UPDATE machine_worker_journal SET status=? WHERE agent_id=? AND journal_key=?",
                       (body.status, user["id"], key))
        return {"status": body.status}

    def renew_presence(request, body):
        """Perpanjangan lease oleh pemegang yang sama tanpa lock tulis global. Hanya bila sisa lease masih
        minimal setengah: ambil-alih butuh lease habis penuh, jadi keduanya tidak mungkin sama-sama lolos.
        Selain itu (release, accepting, AI Off, lease menipis/milik lain) memakai jalur berlock."""
        if body.release or body.accepting is not None:
            return None
        with store.connect() as db:
            user = machine(request, db)
            if "presence:write" not in user["scopes"] or not worker_enabled(db, user["id"]):
                return None
            timestamp = time.time()
            renewed = db.execute(
                "UPDATE machine_presence SET last_seen=? WHERE agent_id=? AND worker_id=? AND token_id=? "
                "AND last_seen>? AND EXISTS (SELECT 1 FROM machine_presence_grants g WHERE g.agent_id=? "
                "AND g.token_id=? AND g.expires_at>?)",
                (timestamp, user["id"], str(body.worker_id), user["token_id"],
                 timestamp - machine_lease_seconds(db) / 2, user["id"], user["token_id"], timestamp)).rowcount
        return user if renewed == 1 else None

    def claim_presence(body, request):
        with store.connect() as db:
            db.begin_write()
            user = machine(request, db)
            if "presence:write" not in user["scopes"]:
                fail(403, "Token mesin tidak memiliki scope presence:write")
            if not body.release and not worker_enabled(db, user["id"]):
                machine_conflict("worker_off", "AI dimatikan operator")
            if multi_ai_enabled and body.accepting is True and "employee:run" in user["scopes"]:
                try:
                    settings = knowledge_base._settings(db)
                    _, roster = ai_roster._active(db, settings["owner_id"])
                    if user["id"] not in roster:
                        raise PermissionError("Akun mesin bukan agen AI yang disetujui.")
                    if user["id"] != settings["owner_id"]:
                        ai_agent_settings.AgentAISettings(require_ai_config()).read_machine(db, user)
                except PermissionError as exc:
                    fail(403, str(exc))
                except ValueError as exc:
                    machine_conflict("agent_config", str(exc))
            previous = db.execute("SELECT * FROM machine_presence WHERE agent_id=?", (user["id"],)).fetchone()
            same = previous and previous["worker_id"] == str(body.worker_id) and previous["token_id"] == user["token_id"]
            if body.release:
                if not same:
                    machine_conflict("worker_lease", "Hanya pemegang lease yang dapat melepas presence")
                if body.accepting is not None:
                    fail(422, "Release tidak menerima accepting")
            elif previous and online(db, user["id"]) and not same:
                machine_conflict("worker_lease", "Akun bot sudah dijalankan oleh worker lain")
            if body.accepting is not None:
                db.execute("UPDATE agents SET accepting=? WHERE id=?", (body.accepting, user["id"]))
            if body.release:
                db.execute("UPDATE machine_presence SET last_seen=0 WHERE agent_id=?", (user["id"],))
                db.execute("UPDATE agents SET accepting=0 WHERE id=?", (user["id"],))
            else:
                db.execute(
                    "INSERT INTO machine_presence VALUES (?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                    "token_id=excluded.token_id,worker_id=excluded.worker_id,last_seen=excluded.last_seen",
                    (user["id"], user["token_id"], str(body.worker_id), time.time()))
        return user

    @app.post("/api/machine/presence")
    def machine_presence(body: MachinePresence, request: Request):
        user = renew_presence(request, body) or claim_presence(body, request)
        maintain()
        with store.connect() as db:
            db.begin_read()
            account = db.execute("SELECT accepting,chat_limit FROM agents WHERE id=?", (user["id"],)).fetchone()
            count = db.execute("SELECT COUNT(*) FROM chats WHERE agent_id=? AND status='active'",
                               (user["id"],)).fetchone()[0]
            return {**user, "worker_id": str(body.worker_id), "online": online(db, user["id"]),
                    "accepting": bool(account["accepting"]), "chat_limit": account["chat_limit"],
                    "active_chats": count}

    @app.get("/api/machine/chats")
    def machine_chats(request: Request, after: ChatIdentifier | None = None):
        with store.connect() as db:
            db.begin_read()
            user = machine(request, db)
            if "presence:write" not in user["scopes"]:
                fail(403, "Discovery worker memerlukan presence:write")
            worker_lease(db, user, request.headers.get("x-worker-id", ""))
            employee = "employee:run" in user["scopes"]
            kinds = "'message','file','filled_form'" if employee else "'message','file'"
            needs_turn = (
                f"(SELECT e.sender_role FROM events e WHERE e.thread_id=c.current_thread_id AND e.private=0 "
                f"AND e.kind IN ({kinds}) ORDER BY e.rowid DESC LIMIT 1)='customer'"
            )
            if employee:
                needs_turn = (
                    "(" + needs_turn + " AND NOT EXISTS (SELECT 1 FROM machine_turns m "
                    "WHERE m.thread_id=c.current_thread_id AND m.agent_id=c.agent_id AND m.source_event_id="
                    "(SELECT e.id FROM events e WHERE e.thread_id=c.current_thread_id AND e.private=0 "
                    "AND e.sender_role='customer' AND e.kind IN ('message','file','filled_form') "
                    "ORDER BY e.rowid DESC LIMIT 1))) OR EXISTS "
                    "(SELECT 1 FROM machine_turns m WHERE m.thread_id=c.current_thread_id "
                    "AND m.agent_id=c.agent_id AND m.next_review_at<=? AND ("
                    "(SELECT e.sender_role FROM events e WHERE e.thread_id=c.current_thread_id AND e.private=0 "
                    "AND e.kind IN ('message','file','filled_form') ORDER BY e.rowid DESC LIMIT 1)='customer' OR "
                    "(SELECT e.author_id FROM events e WHERE e.thread_id=c.current_thread_id AND e.private=0 "
                    "AND e.kind IN ('message','file','filled_form') ORDER BY e.rowid DESC LIMIT 1)=c.agent_id "
                    "AND EXISTS (SELECT 1 FROM requests r WHERE r.principal='machine:'||c.agent_id AND r.event_id="
                    "(SELECT e.id FROM events e WHERE e.thread_id=c.current_thread_id AND e.private=0 "
                    "AND e.kind IN ('message','file','filled_form') ORDER BY e.rowid DESC LIMIT 1))))"
                )
            limits = chat_timeouts.load(db)
            rows = db.execute(
                "SELECT c.id,c.current_thread_id,c.brand AS group_id FROM chats c "
                "JOIN threads t ON t.id=c.current_thread_id "
                "WHERE c.agent_id=? AND c.status IN ('active','inactive') AND t.legacy=0 AND c.id>? "
                "AND c.last_message_at>? AND (c.first_response_at IS NOT NULL OR c.assigned_at>? "
                "OR EXISTS (SELECT 1 FROM machine_turns m WHERE m.thread_id=c.current_thread_id "
                "AND m.agent_id=c.agent_id) OR (" + LIVE_MACHINE_CUSTOMER_CLOCK.format(chat="c") + ")) "
                "AND NOT EXISTS (SELECT 1 FROM handoff_waits h WHERE h.thread_id=c.current_thread_id) "
                "AND EXISTS (SELECT 1 FROM machine_token_groups g WHERE g.token_id=? AND g.group_id=c.brand) "
                "AND (" + needs_turn + ") "
                "ORDER BY c.id LIMIT 101",
                (user["id"], str(after) if after else "", time.time() - limits.machine_close,
                 time.time() - limits.machine_first_response,
                 *customer_clock_params(db, time.time(), limits.machine_first_response), user["token_id"],
                 *((time.time(),) if employee else ())),
            ).fetchall()
            return {"items": [dict(row) for row in rows[:100]],
                    "next_cursor": rows[99]["id"] if len(rows) > 100 else None}

    @app.get("/api/machine/chats/{chat_id}")
    def machine_chat(chat_id: str, request: Request):
        with store.connect() as db:
            db.begin_read()
            user = machine(request, db)
            chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if not chat or chat["brand"] not in user["groups"]:
                fail(404, "Chat tidak ditemukan")
            result = public_chat(db, chat, False)
            del result["conversations"], result["continuation"]
            employee = "employee:run" in user["scopes"] and chat["agent_id"] == user["id"]
            if employee:
                worker_lease(db, user, request.headers.get("x-worker-id", ""))
                visit = db.execute("SELECT ip,ip_scope FROM chat_visits WHERE thread_id=?",
                                   (chat["current_thread_id"],)).fetchone()
                turn = db.execute("SELECT * FROM machine_turns WHERE thread_id=? AND agent_id=?",
                                  (chat["current_thread_id"], user["id"])).fetchone()
                result["employee_context"] = {
                    "customer_ip": visit["ip"] if visit and visit["ip_scope"] == "public" else None,
                    "review_due": bool(turn and turn["next_review_at"] <= time.time()),
                    "knowledge_enabled": knowledge_enabled,
                    "knowledge_document_enabled": knowledge_document_enabled,
                    "close_allowed": bool(turn and turn["next_review_at"] <= time.time()
                                          and (chat["last_message_at"] <= time.time() - INACTIVE_SECONDS
                                               or (chat["last_message_at"] <= time.time() - 180
                                                   and machine_closing_prompt_is_latest(db, chat, user["id"])))),
                }
                if request.headers.get("x-closing-protocol") == "v1":
                    latest = db.execute(
                        "SELECT id,sender_role FROM events WHERE thread_id=? AND private=0 "
                        "AND kind IN ('message','file','filled_form') ORDER BY rowid DESC LIMIT 1",
                        (chat["current_thread_id"],)).fetchone()
                    result["employee_context"].update(
                        closing_protocol="v1",
                        closing_prompt_pending=machine_closing_prompt_is_latest(db, chat, user["id"]),
                        closing_customer_reviewed=bool(
                            turn and latest and latest["sender_role"] == "customer"
                            and turn["source_event_id"] == latest["id"]))
            for item in result["thread"]["events"]:
                if employee:
                    item["machine_authored"] = bool(db.execute(
                        "SELECT 1 FROM requests WHERE event_id=? AND principal=?",
                        (item["id"], "machine:" + user["id"])).fetchone())
                if item["type"] == "file":
                    if employee:
                        item["download_path"] = f"/api/machine/chats/{chat_id}/files/{item['id']}"
                    else:
                        del item["download_path"]
            result["revision"] = machine_revision(db, chat)
            return result

    @app.post("/api/machine/chats/{chat_id}/actions")
    def machine_action(chat_id: str, body: MachineAction, request: Request):
        key = request_key(request)
        payload = body.model_dump(exclude={"note", "service_state", "handoff_template"})
        if body.note:
            payload["note"] = body.note
        if body.service_state is not None:
            payload["service_state"] = body.service_state
        if body.handoff_template is not None:
            payload["handoff_template"] = body.handoff_template
        fingerprint = digest(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        with store.connect() as db:
            db.begin_write()
            user = machine(request, db)
            scope = ("messages:send" if body.action in {"reply", "hold"} else
                     "chats:handoff" if body.action == "handoff" else "employee:run")
            if scope not in user["scopes"]:
                fail(403, f"Token mesin tidak memiliki scope {scope}")
            employee = "employee:run" in user["scopes"]
            if not employee and (body.action not in {"reply", "handoff"} or body.note
                                 or body.service_state is not None or body.handoff_template is not None):
                fail(403, "Keputusan AI karyawan memerlukan employee:run")
            validate_handoff_template(body)
            if db.execute("SELECT 1 FROM machine_presence WHERE agent_id=?", (user["id"],)).fetchone():
                worker_lease(db, user, request.headers.get("x-worker-id", ""))
            chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if not chat or chat["brand"] not in user["groups"]:
                fail(404, "Chat tidak ditemukan")
            if request.headers.get("x-chat-thread") != chat["current_thread_id"]:
                machine_conflict("thread_changed", "Thread berubah atau X-Chat-Thread belum diberikan")
            principal = "machine:" + user["id"]
            existing = previous_request(db, chat_id, principal, key, fingerprint)
            if existing:
                result = {"action": body.action, "event_id": existing}
                if body.handoff_template is not None:
                    result["delivered_text"] = db.execute(
                        "SELECT content FROM events WHERE id=? AND chat_id=? AND private=0",
                        (existing, chat_id)).fetchone()["content"]
                return result
            if chat["status"] not in {"active", "inactive"} or chat["agent_id"] != user["id"]:
                machine_conflict("owner_changed", "Chat harus aktif dan menjadi tanggung jawab bot ini")
            if db.execute("SELECT 1 FROM handoff_waits WHERE thread_id=?",
                          (chat["current_thread_id"],)).fetchone():
                machine_conflict("handoff_pending", "Chat sedang menunggu CS manusia; jangan membuat keputusan AI baru")
            if body.revision != machine_revision(db, chat):
                machine_conflict("snapshot_changed", "Percakapan berubah; keputusan lama tidak boleh dikirim")
            thread = db.execute("SELECT legacy FROM threads WHERE id=?", (chat["current_thread_id"],)).fetchone()
            timestamp = time.time()
            turn = db.execute("SELECT * FROM machine_turns WHERE thread_id=? AND agent_id=?",
                              (chat["current_thread_id"], user["id"])).fetchone()
            limits = chat_timeouts.load(db)
            if (thread["legacy"] or chat["assigned_at"] is None
                    or chat["last_message_at"] <= timestamp - limits.machine_close
                    or (chat["first_response_at"] is None
                        and chat["assigned_at"] <= timestamp - limits.machine_first_response and not turn
                        and not db.execute(
                            "SELECT 1 FROM chats WHERE id=? AND " + LIVE_MACHINE_CUSTOMER_CLOCK.format(chat="chats"),
                            (chat_id, *customer_clock_params(db, timestamp, limits.machine_first_response)),
                        ).fetchone())):
                machine_conflict("deadline", "Thread legacy atau batas waktu respons/penutupan sudah terlewati")
            last = db.execute(
                "SELECT id,sender_role,author_id FROM events WHERE thread_id=? AND private=0 "
                "AND kind IN ('message','file','filled_form') ORDER BY rowid DESC LIMIT 1",
                (chat["current_thread_id"],),
            ).fetchone()
            if not last or (last["sender_role"] != "customer" and not (
                    employee and last["author_id"] == user["id"] and db.execute(
                        "SELECT 1 FROM requests WHERE event_id=? AND principal=?",
                        (last["id"], principal)).fetchone())):
                machine_conflict("answered", "Tidak ada pesan pelanggan yang belum ditanggapi")
            if not employee and last["sender_role"] == "customer":
                public = db.execute(
                    "SELECT kind FROM events WHERE thread_id=? AND private=0 "
                    "AND kind IN ('message','file','filled_form') ORDER BY rowid DESC LIMIT 1",
                    (chat["current_thread_id"],)).fetchone()
                if public["kind"] == "filled_form":
                    machine_conflict("answered", "Mode fixture menunggu pesan pelanggan")
            closing_prompt = body.action == "reply" and body.note == CLOSING_PROMPT_NOTE
            if closing_prompt and (
                    not employee or body.service_state not in {"resolved", "waiting_customer"}
                    or not turn or turn["next_review_at"] > timestamp
                    or chat["last_message_at"] > timestamp - 120
                    or not (last["author_id"] == user["id"] or
                            last["sender_role"] == "customer" and turn["source_event_id"] == last["id"])
                    or machine_closing_prompt_is_latest(db, chat, user["id"])):
                machine_conflict("closing_not_due", "Pertanyaan penutup memerlukan evaluasi idle tanpa kebutuhan aktif")
            if body.action in {"reply", "hold"}:
                event_id = event(db, chat_id, user["name"], "message", clean(body.text, "Pesan"),
                                 agent_response=True)
                if closing_prompt:
                    event(db, chat_id, "Sistem", "system", CLOSING_PROMPT_MARKER + event_id, private=True)
            elif body.action == "silent":
                if body.text or body.note:
                    fail(422, "Keputusan silent tidak boleh mengirim teks")
                event_id = event(db, chat_id, "Sistem", "system", "AI menunggu sesuai rencana pelayanan.", private=True)
            elif body.action == "close":
                if (body.text or body.note or body.service_state not in {"resolved", "waiting_customer"}
                        or not turn or turn["next_review_at"] > timestamp
                        or (chat["last_message_at"] > timestamp - INACTIVE_SECONDS
                            and (chat["last_message_at"] > timestamp - 180
                                 or not machine_closing_prompt_is_latest(db, chat, user["id"])))):
                    machine_conflict("close_not_due", "Penutupan AI memerlukan evaluasi idle tanpa kebutuhan aktif")
                finish_thread(db, chat)
                event_id = event(db, chat_id, "Sistem", "system", "Percakapan ditutup setelah evaluasi AI.")
            else:
                if body.text and not employee:
                    fail(422, "Handoff tahap ini tidak mengirim pesan pengantar")
                target = available_agent(db, chat, timestamp, humans_only=True)
                handoff_text = body.text
                if body.handoff_template is not None and target:
                    handoff_text = body.handoff_template.replace("{nama}", target["name"])
                message_event_id = None
                if handoff_text:
                    if len(handoff_text) > 4000:
                        fail(422, "Pesan handoff melebihi 4000 karakter")
                    message_event_id = event(db, chat_id, user["name"], "message",
                                             clean(handoff_text, "Pesan"), agent_response=True)
                if body.note:
                    event(db, chat_id, user["name"], "message", clean(body.note, "Catatan"), private=True)
                if not target:
                    event_id = event(db, chat_id, "Sistem", "system",
                        "Permintaan Anda memerlukan bantuan CS manusia. Saat ini belum ada CS yang tersedia; "
                        "Anda sedang menunggu bantuan manusia. Belum ada konfirmasi bahwa tindakan yang diminta selesai.")
                    db.execute("INSERT INTO handoff_waits VALUES (?,?,?)",
                               (chat["current_thread_id"], user["id"], event_id))
                else:
                    event_id = assign(db, chat, target, timestamp, f"Chat ditransfer ke {target['name']}.")
                    if body.handoff_template is not None:
                        event_id = message_event_id
            if body.action in {"reply", "hold"} or body.action == "handoff" and handoff_text:
                db.execute("INSERT INTO thread_tags VALUES (?,?,?) ON CONFLICT DO NOTHING",
                           (chat["current_thread_id"], chat_id, "ai"))
            if employee and body.action in {"reply", "silent"}:
                source = db.execute(
                    "SELECT id FROM events WHERE thread_id=? AND private=0 AND sender_role='customer' "
                    "AND kind IN ('message','file','filled_form') ORDER BY rowid DESC LIMIT 1",
                    (chat["current_thread_id"],)).fetchone()
                db.execute(
                    "INSERT INTO machine_turns VALUES (?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET "
                    "agent_id=excluded.agent_id,source_event_id=excluded.source_event_id,"
                    "next_review_at=excluded.next_review_at",
                    (chat["current_thread_id"], user["id"], source["id"],
                     time.time() + 180 if closing_prompt else timestamp + 120))
            remember_request(db, chat_id, principal, key, fingerprint, event_id)
            result = {"action": body.action, "event_id": event_id}
            if body.handoff_template is not None:
                result["delivered_text"] = db.execute(
                    "SELECT content FROM events WHERE id=? AND chat_id=? AND private=0",
                    (event_id, chat_id)).fetchone()["content"]
        return result

    @app.get("/api/machine/chats/{chat_id}/files/{event_id}")
    def machine_file(chat_id: str, event_id: str, request: Request):
        with store.connect() as db:
            user = machine(request, db)
            if "employee:run" not in user["scopes"]:
                fail(403, "Pembacaan gambar memerlukan employee:run")
            worker_lease(db, user, request.headers.get("x-worker-id", ""))
            chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if (not chat or chat["brand"] not in user["groups"] or chat["agent_id"] != user["id"]
                    or chat["status"] not in {"active", "inactive"}):
                fail(404, "Chat tidak ditemukan")
            row = db.execute(
                "SELECT f.mime,f.data FROM files f JOIN events e ON e.id=f.event_id "
                "WHERE e.id=? AND e.thread_id=? AND e.private=0 AND e.sender_role='customer'",
                (event_id, chat["current_thread_id"])).fetchone()
            if not row:
                fail(404, "Gambar pelanggan tidak ditemukan")
            return Response(row["data"], media_type=row["mime"])

    @app.get("/api/agent/me")
    def me(request: Request):
        user = agent(request)
        store.heartbeat(request.cookies["agent_session"])
        catalog = [group for group in public_groups() if user["role"] == "admin" or group["id"] in user["groups"]]
        return {**user, "visible_groups": [group["id"] for group in catalog], "group_catalog": catalog}

    @app.post("/api/agent/routing")
    def routing(body: Routing, request: Request):
        user = agent(request)
        if body.accepting and not user["groups"]:
            fail(422, "Tentukan minimal satu grup akun ini lewat Pengaturan atau configure-agent sebelum menerima otomatis")
        store.heartbeat(request.cookies["agent_session"])
        with store.connect() as db:
            db.execute("UPDATE agents SET accepting=? WHERE id=?", (body.accepting, user["id"]))
        if not routing_active:
            maintain()
        return {"accepting": body.accepting}

    @app.get("/api/agent/agents")
    def agents(request: Request):
        user = agent(request)
        with store.connect() as db:
            owner = (db.execute("SELECT owner_id FROM employee_knowledge_settings WHERE id=1").fetchone()
                     if knowledge_enabled else None)
            roster = set(ai_roster._active(db, owner["owner_id"])[1]) if multi_ai_enabled and owner else set()
            return [{**dict(row), "is_owner": bool(owner and owner["owner_id"] == row["id"]),
                     "is_ai": bool(row["ai_identity"]), "ai_roster": row["id"] in roster, "online": online(db, row["id"]), "groups": [
                group["brand"] for group in db.execute(
                    "SELECT brand FROM agent_groups WHERE agent_id=? ORDER BY brand", (row["id"],))
            ]} for row in db.execute(
                "SELECT a.id, COALESCE(NULLIF(a.display_name,''),a.name) AS name, a.name AS login_name, "
                "a.photo_version, a.suspended, a.role, a.accepting, a.chat_limit, a.ai_identity, "
                "EXISTS(SELECT 1 FROM agent_photos p WHERE p.agent_id=a.id) AS has_photo, "
                "(SELECT COUNT(*) FROM chats WHERE agent_id=a.id AND status='active') AS active_chats "
                "FROM agents a WHERE ?='admin' OR a.role='admin' OR EXISTS "
                "(SELECT 1 FROM agent_groups mine JOIN agent_groups theirs ON mine.brand=theirs.brand "
                "WHERE mine.agent_id=? AND theirs.agent_id=a.id) ORDER BY ascii_lower(a.name)",
                (user["role"], user["id"]),
            )]

    @app.get("/api/agent/agents/{agent_id}/photo")
    def agent_photo(agent_id: str, request: Request):
        user = agent(request)
        with store.connect() as db:
            row = db.execute(
                "SELECT p.mime,p.data FROM agent_photos p JOIN agents a ON a.id=p.agent_id "
                "WHERE a.id=? AND (?='admin' OR a.role='admin' OR EXISTS "
                "(SELECT 1 FROM agent_groups mine JOIN agent_groups theirs ON mine.brand=theirs.brand "
                "WHERE mine.agent_id=? AND theirs.agent_id=a.id))",
                (agent_id, user["role"], user["id"]),
            ).fetchone()
            if not row:
                fail(404, "Foto agen tidak ditemukan")
            return Response(row["data"], media_type=row["mime"])

    @app.get("/api/customer/chats/{chat_id}/agent-photo/{agent_id}")
    def customer_agent_photo(chat_id: str, agent_id: str, request: Request):
        with store.connect() as db:
            chat = customer(db, chat_id, request)
            if chat["agent_id"] != agent_id:
                fail(404, "Foto agen tidak ditemukan")
            row = db.execute("SELECT mime,data FROM agent_photos WHERE agent_id=?",
                             (agent_id,)).fetchone()
            if not row:
                fail(404, "Foto agen tidak ditemukan")
            return Response(row["data"], media_type=row["mime"])

    @app.get("/api/agent/chats")
    def chats(request: Request):
        user = agent(request)
        with store.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT chats.id, brand, customer_name, category, status, agent_id, "
                "COALESCE(NULLIF(agents.display_name,''),agents.name) AS agent_name, updated_at FROM chats "
                "LEFT JOIN agents ON chats.agent_id=agents.id WHERE ?='admin' OR EXISTS "
                "(SELECT 1 FROM agent_groups WHERE agent_id=? AND brand=chats.brand) "
                "ORDER BY chats.updated_at DESC, chats.id", (user["role"], user["id"]))]

    @app.get("/api/agent/inbox")
    def inbox(
        request: Request,
        view: Literal["open", "closed"] = "open",
        status: Literal["", "queued", "active", "inactive"] = "",
        brand: str = "",
        owner: str = "",
        scope: Literal["", "supervise"] = "",
        q: str = Query(default="", max_length=100),
        tag: str = Query(default="", max_length=70),
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        sort: Literal["newest", "oldest"] = "newest",
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=30, ge=1, le=100),
        pagination: Literal["offset", "cursor"] = "offset",
        page_id: str = Query(default="", max_length=2048),
        archive_visits: bool = False,
        untagged: bool = False,
    ):
        user = agent(request)
        if untagged and (view != "closed" or tag.strip()):
            fail(422, "Filter not tagged hanya untuk arsip dan tidak dapat digabung dengan tag")
        if brand and brand not in {group["id"] for group in store.groups()}:
            fail(422, "Grup tidak dikenal")
        if any(value is not None and value.utcoffset() is None for value in (date_from, date_to)):
            fail(422, "Batas tanggal harus menyertakan zona waktu")
        if date_from is not None and date_to is not None and date_from >= date_to:
            fail(422, "Tanggal awal harus sebelum batas akhir")
        with store.connect() as db:
            db.begin_read()
            try:
                data, etag = inbox_page(
                    db, user, CHAT_SCOPE, view=view, status=status, brand=brand, owner=owner, scope=scope,
                    q=q, tag=tag, date_from=date_from, date_to=date_to, sort=sort, offset=offset, limit=limit,
                    pagination=pagination, page_id=page_id, if_none_match=request.headers.get("if-none-match"),
                    archive_visits=archive_visits, untagged=untagged)
            except InvalidInboxCursor as error:
                fail(422, str(error))
        headers = {"ETag": etag, "Cache-Control": "no-store"}
        if data is None:
            return Response(status_code=304, headers=headers)
        return Response(content=json.dumps(data), media_type="application/json", headers=headers)

    def read_report(request, date_from, date_to, tz, brand, owner, *, raw_forms=False, with_revision=False):
        user = agent(request)
        if any(value.utcoffset() is None for value in (date_from, date_to)):
            fail(422, "Batas tanggal harus menyertakan zona waktu")
        if date_from >= date_to or (date_to - date_from).total_seconds() > 366 * 86400:
            fail(422, "Periode laporan harus lebih dari nol dan maksimal 366 hari")
        if brand and brand not in {group["id"] for group in store.groups()}:
            fail(422, "Grup tidak dikenal")
        try:
            zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            fail(422, "Zona waktu tidak dikenal")
        with store.connect() as db:
            db.begin_read()
            try:
                result = build_report(db, user=user, chat_scope=CHAT_SCOPE, date_from=date_from,
                                      date_to=date_to, zone=zone, brand=brand, owner=owner, raw_forms=raw_forms)
                if with_revision:
                    return result, db.execute("SELECT generation FROM inbox_clock WHERE id=1").fetchone()[0]
                return result
            except ReportLimitExceeded as error:
                fail(422, str(error))

    @app.get("/api/agent/reports")
    def reports(
        request: Request, date_from: datetime, date_to: datetime,
        tz: str = Query(default="UTC", max_length=100), brand: str = "", owner: str = "",
    ):
        return read_report(request, date_from, date_to, tz, brand, owner)

    @app.get("/api/agent/reports/visits")
    def report_visits(
        request: Request, date_from: datetime, date_to: datetime,
        tz: str = Query(default="UTC", max_length=100), brand: str = "", owner: str = "",
        metric: Literal["total", "closed", "tagged", "untagged", "tag", "missed",
                        "online", "offline", "unknown", "duration", "response"] = "total",
        report_tag: str = Query(default="", max_length=70),
        tag: str = Query(default="", max_length=70), q: str = Query(default="", max_length=100),
        untagged: bool = False,
        hour: int | None = Query(default=None, ge=0, le=23),
        sort: Literal["newest", "oldest"] = "newest",
        offset: int = Query(default=0, ge=0), limit: int = Query(default=30, ge=1, le=100),
        expected_revision: int | None = Query(default=None, ge=0),
    ):
        report, revision = read_report(request, date_from, date_to, tz, brand, owner, with_revision=True)
        if expected_revision is not None and revision != expected_revision:
            fail(409, "Data laporan berubah saat memuat halaman. Muat ulang hasil laporan.")
        if metric == "tag" and not report_tag.strip():
            fail(422, "Tag laporan wajib diisi")
        if untagged and tag.strip():
            fail(422, "Filter not tagged tidak dapat digabung dengan tag")
        zone = ZoneInfo(tz)
        tag = " ".join(tag.split()).casefold()
        report_tag = " ".join(report_tag.split()).casefold()
        records = []
        for row in report["rows"]:
            available = row["available_at_start"]
            matches = {
                "total": True,
                "closed": bool(row["closed_at"]),
                "tagged": bool(row["tags"]),
                "untagged": not row["tags"],
                "tag": report_tag in row["tags"],
                "missed": row["missed"],
                "online": available is not None and bool(available),
                "offline": available is not None and not bool(available),
                "unknown": available is None,
                "duration": row["duration_seconds"] is not None,
                "response": row["first_response_seconds"] is not None,
            }
            if (matches[metric] and (not tag or tag in row["tags"]) and (not untagged or not row["tags"]) and
                    (hour is None or datetime.fromisoformat(row["created_at"]).astimezone(zone).hour == hour)):
                records.append(row)
        if q.strip() and records:
            pattern = "%" + q.strip().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            with store.connect() as db:
                db.begin_read()
                if db.execute("SELECT generation FROM inbox_clock WHERE id=1").fetchone()[0] != revision:
                    fail(409, "Data laporan berubah saat pencarian. Muat ulang hasil laporan.")
                matching = {row[0] for row in db.execute(
                    "SELECT t.id FROM threads t WHERE t.id IN (SELECT value FROM json_each(?)) AND "
                    "(lower(t.customer_name || ' ' || t.login_id || ' ' || t.category || ' ' || t.chat_id) "
                    "LIKE lower(?) ESCAPE '!' OR EXISTS (SELECT 1 FROM events e WHERE e.thread_id=t.id "
                    "AND lower(e.content) LIKE lower(?) ESCAPE '!') OR EXISTS "
                    "(SELECT 1 FROM thread_tags tt WHERE tt.thread_id=t.id AND lower(tt.tag) LIKE lower(?) ESCAPE '!'))",
                    (json.dumps([row["thread_id"] for row in records]), pattern, pattern, pattern))}
            records = [row for row in records if row["thread_id"] in matching]
        records.sort(key=lambda row: (datetime.fromisoformat(row["created_at"]).timestamp(), row["thread_id"]),
                     reverse=sort == "newest")
        items = [{
            "id": row["chat_id"], "thread_id": row["thread_id"], "customer_id": row["customer_id"],
            "brand": row["brand"], "customer_name": row["customer_name"], "group_name": row["group_name"],
            "agent_id": row["agent_id"], "agent_name": row["agent_name"],
            "status": "closed" if row["closed_at"] else row["current_status"],
            "created_at": row["created_at"], "started_at": row["created_at"],
            "updated_at": row["created_at"], "preview": "",
        } for row in records[offset:offset + limit]]
        return {"items": items, "total": len(records), "offset": offset, "limit": limit, "revision": revision}

    @app.get("/api/agent/reports/export")
    def report_download(
        request: Request, date_from: datetime, date_to: datetime,
        tz: str = Query(default="UTC", max_length=100), brand: str = "", owner: str = "",
        source: Literal["chats", "tags", "activity", "forms"] = "chats",
        format: Literal["csv", "xlsx"] = "csv",
        form_id: str = Query(default="", max_length=40),
    ):
        if agent(request)["role"] != "admin":
            fail(403, "Hanya admin yang dapat mengekspor data mentah laporan")
        report = read_report(request, date_from, date_to, tz, brand, owner, raw_forms=source == "forms")
        if form_id and (source != "forms" or not any(form["id"] == form_id for form in report["forms"])):
            fail(404, "Form tidak ditemukan sesuai filter laporan")
        try:
            content, media_type = export_report(report, source, format, form_id)
        except ReportLimitExceeded as error:
            fail(422, str(error))
        filename = f"reports-{source}-{report['daily'][0]['date']}-{report['daily'][-1]['date']}.{format}"
        return Response(content, media_type=media_type, headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        })

    @app.get("/api/agent/updates")
    def updates(request: Request, after: int = Query(default=-1, ge=-1)):
        user = agent(request)
        with store.connect() as db:
            db.begin_read()
            cursor = db.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()[0]
            if after == -1:
                return {"cursor": cursor, "events": []}
            assignment = (
                "e.kind='system' AND c.agent_id=? "
                "AND (e.content LIKE 'Chat ditugaskan%' OR e.content LIKE 'Chat ditransfer%') "
                "AND e.rowid=(SELECT MAX(a.rowid) FROM events a WHERE a.thread_id=c.current_thread_id "
                "AND a.kind='system' AND a.private=0 "
                "AND (a.content LIKE 'Chat ditugaskan%' OR a.content LIKE 'Chat ditransfer%')) "
                "AND EXISTS (SELECT 1 FROM routing_history r WHERE r.agent_id=c.agent_id AND r.id="
                "(SELECT MAX(h.id) FROM routing_history h WHERE h.thread_id=c.current_thread_id "
                "AND h.occurred_at<=e.created_at) "
                "AND NOT EXISTS (SELECT 1 FROM routing_history duplicate WHERE duplicate.thread_id=r.thread_id "
                "AND duplicate.occurred_at=r.occurred_at AND duplicate.id!=r.id))"
            )
            rows = db.execute(
                "SELECT e.rowid AS sequence, e.id, e.chat_id, e.kind, c.customer_name, c.brand, c.brand AS group_id, "
                "CASE WHEN " + assignment + " THEN 'assignment' "
                "WHEN e.rowid=(SELECT MIN(rowid) FROM events WHERE thread_id=c.current_thread_id) "
                "AND c.agent_id IS NULL THEN 'queue' "
                "WHEN e.kind IN ('message','file') THEN 'message' ELSE 'activity' END AS category "
                "FROM events e JOIN chats c ON c.id=e.chat_id WHERE " + CHAT_SCOPE +
                " AND e.rowid>? AND e.rowid<=? AND e.private=0 AND c.status!='closed' "
                "AND (c.agent_id IS NULL OR c.agent_id=?) "
                "AND e.thread_id=c.current_thread_id AND e.kind!='filled_form' "
                "AND (e.sender_role='customer' OR (c.agent_id IS NULL AND e.rowid="
                "(SELECT MIN(rowid) FROM events WHERE thread_id=c.current_thread_id)) OR (" + assignment + ")) "
                "ORDER BY e.rowid LIMIT 100",
                (user["id"], user["role"], user["id"], after, cursor, user["id"], user["id"]),
            ).fetchall()
            return {"cursor": rows[-1]["sequence"] if len(rows) == 100 else cursor,
                    "events": [dict(row) for row in rows]}

    @app.get("/api/agent/chats/{chat_id}")
    def get_agent_chat(chat_id: str, request: Request, thread_id: str | None = Query(default=None, max_length=36)):
        user = agent(request)
        with store.connect() as db:
            return public_chat(db, chat_for_agent(db, chat_id, user), True, thread_id, user["id"])

    @app.get("/api/agent/whisper-updates")
    def whisper_updates(request: Request, after: int = Query(default=-1, ge=-1)):
        user = agent(request)
        with store.connect() as db:
            cursor = db.execute("SELECT COALESCE(MAX(rowid),0) FROM whispers").fetchone()[0]
            if after == -1:
                return {"cursor": cursor, "events": []}
            rows = db.execute(
                "SELECT w.rowid AS sequence,w.id,w.chat_id,c.customer_name,c.brand,'whisper' AS kind,"
                "'whisper' AS category FROM whispers w JOIN chats c ON c.id=w.chat_id "
                "WHERE w.recipient_id=? AND w.rowid>? AND w.rowid<=? AND " + CHAT_SCOPE +
                " ORDER BY w.rowid LIMIT 100", (user["id"], after, cursor, user["role"], user["id"])).fetchall()
            return {"cursor": rows[-1]["sequence"] if len(rows) == 100 else cursor,
                    "events": [dict(row) for row in rows]}

    @app.put("/api/agent/chats/{chat_id}/tags")
    def change_tag(chat_id: str, body: TagChange, request: Request):
        user = agent(request)
        try:
            tag, _ = normalize_tag(body.tag)
        except ValueError as error:
            fail(422, str(error))
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            thread_id = request.headers.get("x-chat-thread", chat["current_thread_id"])
            thread = db.execute("SELECT agent_id FROM threads WHERE id=? AND chat_id=?",
                                (thread_id, chat_id)).fetchone()
            if not thread:
                fail(404, "Kunjungan tidak ditemukan")
            owner = chat["agent_id"] if thread_id == chat["current_thread_id"] else thread["agent_id"]
            if user["role"] != "admin" and user["id"] != owner:
                fail(403, "Hanya penanggung jawab atau admin yang dapat mengubah tag")
            if body.active:
                available = tag_available(db, chat["brand"], tag)
                if user["role"] != "admin" and not available:
                    fail(403, "Agen hanya dapat memakai tag yang tersedia pada grup ini")
                if db.execute("SELECT COUNT(*) FROM thread_tags WHERE thread_id=?", (thread_id,)).fetchone()[0] >= 30:
                    if not db.execute("SELECT 1 FROM thread_tags WHERE thread_id=? AND tag=?", (thread_id, tag)).fetchone():
                        fail(422, "Maksimal 30 tag per kunjungan")
                if user["role"] == "admin" and not available:
                    register_tag(db, chat["brand"], body.tag, user["id"], now())
                db.execute("INSERT INTO thread_tags VALUES (?,?,?) ON CONFLICT DO NOTHING", (thread_id, chat_id, tag))
            else:
                db.execute("DELETE FROM thread_tags WHERE thread_id=? AND tag=?", (thread_id, tag))
        return {"ok": True}

    @app.post("/api/agent/chats/{chat_id}/whispers")
    def send_whisper(chat_id: str, body: Whisper, request: Request):
        user, key = agent(request), request_key(request)
        text, recipient = clean(body.text, "Whisper"), str(body.recipient_id)
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            previous = db.execute("SELECT * FROM whispers WHERE id=?", (key,)).fetchone()
            if previous:
                if (previous["sender_id"], previous["chat_id"], previous["thread_id"], previous["recipient_id"], previous["text"]) != (
                        user["id"], chat_id, chat["current_thread_id"], recipient, text):
                    fail(409, "Idempotency-Key sudah digunakan untuk whisper berbeda")
                return {"id": key}
            target = db.execute("SELECT id,role FROM agents WHERE id=?", (recipient,)).fetchone()
            if (chat["status"] not in {"active", "inactive"} or not target or recipient == user["id"]
                    or not can_access(db, target, chat["brand"])
                    or chat["agent_id"] not in {user["id"], recipient}):
                fail(409, "Whisper hanya antara penanggung jawab dan agen lain yang memiliki akses grup")
            db.execute("INSERT INTO whispers VALUES (?,?,?,?,?,?,?)",
                       (key, chat_id, chat["current_thread_id"], user["id"], recipient, text, now()))
        return {"id": key}

    def visitor_page(db, visitor_id, context):
        url = redacted_url(context.page_url)
        if not url:
            fail(422, "URL halaman diperlukan untuk traffic")
        previous = db.execute("SELECT url FROM website_pages WHERE visitor_id=? ORDER BY id DESC LIMIT 1",
                              (visitor_id,)).fetchone()
        if not previous or previous["url"] != url:
            db.execute("INSERT INTO website_pages(visitor_id,url,visited_at) VALUES (?,?,?)",
                       (visitor_id, url, time.time()))
            db.execute("DELETE FROM website_pages WHERE visitor_id=? AND id NOT IN "
                       "(SELECT id FROM website_pages WHERE visitor_id=? ORDER BY id DESC LIMIT 100)",
                       (visitor_id, visitor_id))

    @app.post("/api/widgets/{widget_id}/visitors")
    def register_visitor(widget_id: str, body: VisitorRegistration, request: Request):
        if not store.widget(widget_id):
            fail(404, "Widget tidak ditemukan")
        address, _, user_agent = connection_info(request)
        identity, token, timestamp = str(uuid.uuid4()), secrets.token_urlsafe(32), time.time()
        with store.connect() as db:
            db.begin_write()
            if db.execute("SELECT COUNT(*) FROM website_visitors WHERE ip=? AND first_seen>?",
                          (address, timestamp - 60)).fetchone()[0] >= 30:
                fail(429, "Terlalu banyak kunjungan baru; coba lagi setelah satu menit")
            expired_before = timestamp - 7 * 86400
            db.execute("DELETE FROM website_pages WHERE visitor_id IN "
                       "(SELECT id FROM website_visitors WHERE last_seen<?)", (expired_before,))
            db.execute("DELETE FROM website_visitors WHERE last_seen<?", (expired_before,))
            db.execute("INSERT INTO website_visitors(id,widget_id,token_hash,ip,user_agent,first_seen,last_seen) "
                       "VALUES (?,?,?,?,?,?,?)", (identity, widget_id, digest(token), address, user_agent, timestamp, timestamp))
            visitor_page(db, identity, body.visit)
        return {"id": identity, "token": token}

    @app.post("/api/visitors/{visitor_id}/visit")
    def update_visitor(visitor_id: str, body: VisitorUpdate, request: Request):
        with store.connect() as db:
            # Heartbeat pengunjung (tiap 15s per tab) hanya mengubah baris pengunjung itu sendiri;
            # lock tulis global tidak dipakai agar trafik website tidak menahan chat.
            visitor = db.execute("SELECT * FROM website_visitors WHERE id=?", (visitor_id,)).fetchone()
            if not visitor or not hmac.compare_digest(visitor["token_hash"], digest(body.token)):
                fail(404, "Identitas kunjungan tidak ditemukan atau kedaluwarsa")
            if time.time() - visitor["last_seen"] < 2:
                fail(429, "Pembaruan kunjungan terlalu cepat; tunggu dua detik")
            active_chat = False
            if body.chat_id:
                chat = customer(db, resolve_identifier(db, "chat", str(body.chat_id)), request, observe=False)
                if chat["widget_id"] != visitor["widget_id"]:
                    fail(422, "Chat pengunjung tidak sesuai widget")
                active_chat = chat["status"] != "closed"
                db.execute("UPDATE website_visitors SET chat_id=?,invitation=CASE WHEN ? THEN NULL ELSE invitation END WHERE id=?",
                           (chat["id"], active_chat, visitor_id))
            visitor_page(db, visitor_id, body.visit)
            db.execute("UPDATE website_visitors SET last_seen=? WHERE id=?", (time.time(), visitor_id))
            if active_chat or body.dismiss_invitation or (visitor["invited_at"] or 0) < time.time() - 300:
                db.execute("UPDATE website_visitors SET invitation=NULL WHERE id=?", (visitor_id,))
                invitation = None
            else:
                invitation = visitor["invitation"]
        return {"invitation": invitation}

    @app.get("/api/agent/traffic")
    def traffic(request: Request):
        user = agent(request)
        with store.connect() as db:
            rows = db.execute(
                "SELECT v.id,v.widget_id,v.user_agent,v.first_seen,v.last_seen,v.chat_id,"
                "v.invitation,w.title,w.group_id FROM website_visitors v JOIN widgets w ON w.id=v.widget_id "
                "WHERE v.last_seen>? AND (?='admin' OR EXISTS "
                "(SELECT 1 FROM agent_groups a WHERE a.agent_id=? AND "
                "((w.select_group=0 AND a.brand=w.group_id) OR "
                "(w.select_group=1 AND a.brand IN (SELECT group_id FROM widget_groups WHERE widget_id=w.id))))) "
                "ORDER BY v.last_seen DESC LIMIT 200", (time.time() - 45, user["role"], user["id"])).fetchall()
            return [{**dict(row), "pages": [dict(page) for page in db.execute(
                "SELECT url,visited_at FROM website_pages WHERE visitor_id=? ORDER BY id DESC LIMIT 100", (row["id"],))]}
                    for row in rows]

    @app.post("/api/agent/traffic/{visitor_id}/invite")
    def invite_visitor(visitor_id: str, body: Message, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_write()
            visitor = db.execute("SELECT * FROM website_visitors WHERE id=?", (visitor_id,)).fetchone()
            config = store.widget(visitor["widget_id"]) if visitor else None
            if not config or visitor["last_seen"] <= time.time() - 45:
                fail(404, "Pengunjung sudah tidak online")
            groups = config["allowed_groups"] if config["select_group"] else [config["group_id"]]
            if not any(can_access(db, user, group) for group in groups):
                fail(404, "Pengunjung tidak ditemukan")
            if visitor["chat_id"] and db.execute("SELECT status FROM chats WHERE id=?", (visitor["chat_id"],)).fetchone()[0] != "closed":
                fail(409, "Pengunjung sudah memiliki chat berjalan")
            if (visitor["invited_at"] or 0) > time.time() - 60:
                fail(429, "Undangan sebelumnya masih baru; tunggu satu menit")
            db.execute("UPDATE website_visitors SET invitation=?,invited_by=?,invited_at=? WHERE id=?",
                       (clean(body.text, "Undangan"), user["id"], time.time(), visitor_id))
        return {"ok": True}

    def interaction_context(db, chat_id, request, role):
        user = agent(request) if role == "agent" else None
        chat = chat_for_agent(db, chat_id, user) if user else customer(db, chat_id, request, observe=False)
        current_thread(db, chat, request)
        return chat, user["id"] if user else chat["customer_id"], user

    @app.post("/api/{role}/chats/{chat_id}/typing")
    def typing_state(role: Literal["agent", "customer"], chat_id: str, body: TypingState, request: Request):
        if role == "agent" and body.text:
            fail(422, "Isi draf agen tidak boleh dibagikan")
        # Typing efemeral (TTL 8s, upsert per aktor) tidak memakai lock tulis global: tiap ketikan
        # pelanggan tidak boleh mengantrekan kirim/tag/close agen di belakang commit sinkron. Akibatnya
        # urutan lock bisa terbalik dengan penulis (kirim: events -> chat_revisions -> chat_typing;
        # typing: chat_typing -> chat_revisions). Typing mengalah lewat lock_timeout pendek lalu diulang
        # setelah penulis commit, sehingga kirim tidak menunggu deteksi deadlock ~1 detik lalu gagal.
        for attempt in range(TYPING_LOCK_ATTEMPTS):
            try:
                with store.connect() as db:
                    db.yield_locks(TYPING_LOCK_TIMEOUT_MS)
                    chat, actor, user = interaction_context(db, chat_id, request, role)
                    if body.active:
                        if user:
                            owned(chat, user)
                        elif chat["status"] == "closed":
                            fail(409, "Chat sudah ditutup")
                        db.execute(
                            "INSERT INTO chat_typing (thread_id,actor_id,chat_id,role,updated_at,text) "
                            "VALUES (?,?,?,?,?,?) ON CONFLICT(thread_id,actor_id) "
                            "DO UPDATE SET updated_at=excluded.updated_at,text=excluded.text "
                            "WHERE excluded.updated_at-chat_typing.updated_at>=2 OR chat_typing.text!=excluded.text",
                            (chat["current_thread_id"], actor, chat_id, role, time.time(), body.text))
                    else:
                        db.execute("DELETE FROM chat_typing WHERE thread_id=? AND actor_id=?",
                                   (chat["current_thread_id"], actor))
                return {"ok": True}
            except LockUnavailable:
                if attempt + 1 == TYPING_LOCK_ATTEMPTS:
                    fail(503, "Status mengetik sedang bentrok dengan perubahan chat; coba lagi")

    @app.post("/api/{role}/chats/{chat_id}/read")
    def read_state(role: Literal["agent", "customer"], chat_id: str, body: ReadState, request: Request):
        with store.connect() as db:
            db.begin_write()
            chat, actor, user = interaction_context(db, chat_id, request, role)
            if user and chat["agent_id"] != actor:
                fail(409, "Hanya penanggung jawab chat yang dapat menandai pesan pelanggan dibaca")
            target = db.execute(
                "SELECT rowid,sender_role FROM events WHERE id=? AND thread_id=? AND private=0 "
                "AND kind IN ('message','file')", (str(body.event_id), chat["current_thread_id"])).fetchone()
            peer_roles = {"customer"} if role == "agent" else {"agent", "bot"}
            if not target or target["sender_role"] not in peer_roles:
                fail(422, "Penanda baca harus menunjuk pesan publik dari lawan bicara pada kunjungan ini")
            db.execute(
                "INSERT INTO chat_reads VALUES (?,?,?,?,?) ON CONFLICT(thread_id,actor_id) "
                "DO UPDATE SET event_id=excluded.event_id WHERE "
                "(SELECT rowid FROM events WHERE id=excluded.event_id)>"
                "(SELECT rowid FROM events WHERE id=chat_reads.event_id)",
                (chat["current_thread_id"], actor, chat_id, role, str(body.event_id)))
        return {"ok": True}

    @app.put("/api/{role}/chats/{chat_id}/reactions/{event_id}")
    def react(role: Literal["agent", "customer"], chat_id: str, event_id: uuid.UUID,
              body: ReactionState, request: Request):
        if body.emoji not in REACTION_EMOJIS:
            fail(422, "Emoji reaksi tidak didukung")
        with store.connect() as db:
            db.begin_write()
            chat, actor, user = interaction_context(db, chat_id, request, role)
            if user:
                owned(chat, user)
            elif chat["status"] == "closed":
                fail(409, "Chat sudah ditutup")
            target = db.execute(
                "SELECT private FROM events WHERE id=? AND thread_id=? AND kind IN ('message','file')",
                (str(event_id), chat["current_thread_id"])).fetchone()
            if not target or target["private"] and role == "customer":
                fail(404, "Pesan tidak ditemukan")
            if body.active:
                db.execute("INSERT INTO chat_reactions VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                           (str(event_id), actor, chat_id, body.emoji))
            else:
                db.execute("DELETE FROM chat_reactions WHERE event_id=? AND actor_id=? AND emoji=?",
                           (str(event_id), actor, body.emoji))
        return {"ok": True}

    def stream_signature(db, role, request, chat_id):
        if role == "customer":
            chat = customer(db, chat_id, request, observe=False)
            rows = db.execute("SELECT revision FROM chat_revisions WHERE chat_id=?", (chat["id"],)).fetchall()
        else:
            user = agent(request)
            rows = db.execute(
                "SELECT c.id,r.revision FROM chats c LEFT JOIN chat_revisions r ON r.chat_id=c.id WHERE "
                + CHAT_SCOPE + " ORDER BY c.id", (user["role"], user["id"])).fetchall()
        return digest(json.dumps([list(row) for row in rows]))

    @app.get("/api/agent/stream")
    @app.get("/api/customer/chats/{chat_id}/stream")
    def stream(request: Request, chat_id: str | None = None):
        role = "customer" if chat_id is not None else "agent"
        def read_signature():
            with store.connect() as db:
                return stream_signature(db, role, request, chat_id)
        def read_change(previous):
            with store.connect() as db:
                signature = stream_signature(db, role, request, chat_id)
                if role != "customer" or signature == previous:
                    return signature, "{}"
                # Snapshot sama dengan GET /api/customer/chats/{id}, dikirim langsung agar browser
                # tidak menunggu satu perjalanan jaringan lagi. Snapshot besar tetap memakai GET
                # karena klien membatasi buffer stream 64 KB.
                payload = json.dumps({"chat": public_chat(db, customer(db, chat_id, request, observe=False), False)},
                                     separators=(",", ":"))
                return signature, payload if len(payload) <= STREAM_SNAPSHOT_LIMIT else "{}"
        initial = read_signature()
        if role == "customer":
            with store.connect() as db:
                own = customer(db, chat_id, request, observe=False)["id"]
            relevant = lambda changed: own in changed
        else:
            user = agent(request)
            groups = set(user["groups"])
            relevant = lambda changed: user["role"] == "admin" or any(groups & brands for brands in changed.values())

        async def generate():
            previous = initial
            subscription = change_feed.subscribe(relevant) if change_feed else None
            last_change = 0.0
            try:
                yield "event: ready\ndata: {}\n\n"
                heartbeat = time.monotonic()
                while not await request.is_disconnected():
                    if subscription is not None and change_feed.healthy:
                        # Bangun seketika saat chat relevan berubah (NOTIFY); 5 detik hanya pemeriksaan cadangan.
                        try:
                            await asyncio.wait_for(subscription.event.wait(), 5)
                        except TimeoutError:
                            pass
                        # Rentetan perubahan (mis. typing saat ramai) digabung: paling cepat tiap 0,3 detik,
                        # karena tiap event memicu refresh penuh di browser.
                        await asyncio.sleep(max(0.0, 0.3 - (time.monotonic() - last_change)))
                        subscription.event.clear()
                    else:
                        await asyncio.sleep(.5)
                    try:
                        signature, payload = await asyncio.to_thread(read_change, previous)
                    except HTTPException as error:
                        yield "event: denied\ndata: " + json.dumps({"detail": error.detail}) + "\n\n"
                        return
                    if signature != previous:
                        previous, last_change = signature, time.monotonic()
                        yield "event: changed\ndata: " + payload + "\n\n"
                    if time.monotonic() - heartbeat >= 15:
                        heartbeat = time.monotonic()
                        if role == "agent":
                            await asyncio.to_thread(store.heartbeat, request.cookies.get("agent_session", ""))
                        yield ": heartbeat\n\n"
            finally:
                if subscription is not None:
                    change_feed.unsubscribe(subscription)

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})

    @app.post("/api/agent/chats/{chat_id}/claim")
    def claim(chat_id: str, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            if chat["status"] != "queued":
                fail(409, "Chat sudah diambil atau ditutup")
            if chat["routing_humans_only"] and (
                    user["role"] == "bot" or db.execute("SELECT ai_identity FROM agents WHERE id=?", (user["id"],)).fetchone()[0]):
                fail(409, "Chat ini menunggu CS manusia, bukan akun AI")
            inactive = chat_timeouts.load(db).inactive
            if (not inactive or time.time() - chat["last_message_at"] < inactive) and not has_capacity(db, user):
                fail(409, "Kapasitas chat aktif sudah penuh")
            assign(db, chat, user, time.time(), f"Chat diterima oleh {user['name']}.")
        return {"ok": True}

    @app.post("/api/agent/chats/{chat_id}/takeover")
    def takeover(chat_id: str, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            if chat["status"] not in {"active", "inactive"} or chat["agent_id"] == user["id"]:
                fail(409, "Hanya chat milik agen lain yang offline dapat diambil alih")
            if online(db, chat["agent_id"], chat["brand"]):
                fail(409, "Pemilik chat masih online; gunakan transfer")
            if chat["status"] == "active" and not has_capacity(db, user):
                fail(409, "Kapasitas chat aktif sudah penuh")
            previous = db.execute("SELECT COALESCE(NULLIF(display_name,''),name) AS name FROM agents WHERE id=?", (chat["agent_id"],)).fetchone()
            db.execute("UPDATE chats SET agent_id=?, assigned_at=? WHERE id=?",
                       (user["id"], time.time(), chat_id))
            db.execute("UPDATE agents SET last_assigned_at=? WHERE id=?", (time.time(), user["id"]))
            event(db, chat_id, "Sistem", "system",
                  f"Chat diambil alih oleh {user['name']}; pemilik sebelumnya {previous['name']} offline.",
                  private=True)
        return {"ok": True}

    @app.post("/api/agent/chats/{chat_id}/supervise-takeover")
    def supervise_takeover(chat_id: str, body: SuperviseTakeover, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            if request.headers.get("x-chat-thread") != chat["current_thread_id"]:
                fail(409, "Thread supervisi berubah atau belum diberikan; muat ulang percakapan")
            if (chat["status"] not in {"active", "inactive"} or not chat["agent_id"]
                    or chat["agent_id"] == user["id"] or chat["agent_id"] != body.owner_id):
                fail(409, "Penanggung jawab atau status chat berubah; muat ulang sebelum mengambil alih")
            if chat["status"] == "active" and not has_capacity(db, user):
                fail(409, "Kapasitas chat aktif sudah penuh")
            previous = db.execute("SELECT COALESCE(NULLIF(display_name,''),name) AS name FROM agents WHERE id=?",
                                  (chat["agent_id"],)).fetchone()
            db.execute("UPDATE chats SET agent_id=?, assigned_at=? WHERE id=?", (user["id"], time.time(), chat_id))
            db.execute("UPDATE agents SET last_assigned_at=? WHERE id=?", (time.time(), user["id"]))
            db.execute("DELETE FROM chat_typing WHERE thread_id=?", (chat["current_thread_id"],))
            db.execute("DELETE FROM handoff_waits WHERE thread_id=?", (chat["current_thread_id"],))
            event(db, chat_id, "Sistem", "system",
                  f"Chat diambil alih oleh {user['name']}; pemilik sebelumnya {previous['name']}.", private=True)
        return {"ok": True}

    @app.post("/api/agent/chats/{chat_id}/messages")
    def agent_message(chat_id: str, body: Message, request: Request, private: bool = False):
        user, text = agent(request), clean(body.text, "Pesan")
        key, fingerprint = request_key(request), digest(f"message:{private}:{text}")
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            existing = previous_request(db, chat_id, user["id"], key, fingerprint)
            if existing:
                return {"event_id": existing}
            if not private or chat["agent_id"] == user["id"]:
                owned(chat, user)
            elif chat["status"] not in {"active", "inactive"} or not chat["agent_id"]:
                fail(409, "Catatan supervisi hanya untuk chat aktif yang ditangani agen")
            elif request.headers.get("x-chat-thread") != chat["current_thread_id"]:
                fail(409, "Thread supervisi berubah atau belum diberikan; muat ulang percakapan")
            event_id = event(db, chat_id, user["name"], "message", text, private,
                             agent_response=not private, author_id=user["id"])
            remember_request(db, chat_id, user["id"], key, fingerprint, event_id)
        return {"event_id": event_id}

    @app.post("/api/agent/chats/{chat_id}/transfer")
    def transfer(chat_id: str, body: Transfer, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            if body.owner_id is None:
                owned(chat, user)
            else:
                if request.headers.get("x-chat-thread") != chat["current_thread_id"]:
                    fail(409, "Thread supervisi berubah atau belum diberikan; muat ulang percakapan")
                if (chat["status"] not in {"active", "inactive"} or not chat["agent_id"]
                        or chat["agent_id"] == user["id"] or chat["agent_id"] != body.owner_id):
                    fail(409, "Penanggung jawab atau status chat berubah; muat ulang sebelum transfer")
            group_id = body.group_id or chat["brand"]
            if not group_archive.is_active(db, group_id) or not can_access(db, user, group_id):
                fail(422, "Grup tujuan tidak tersedia untuk akun Anda")
            if not body.agent_id:
                if group_id == chat["brand"]:
                    fail(422, "Pilih agen tujuan atau grup berbeda")
                if body.note.strip():
                    event(db, chat_id, user["name"], "message", body.note.strip(), private=True, author_id=user["id"])
                if body.owner_id is not None:
                    event(db, chat_id, "Sistem", "system",
                          f"Transfer melalui supervisi oleh {user['name']}.", private=True, author_id=user["id"])
                db.execute("DELETE FROM chat_typing WHERE thread_id=?", (chat["current_thread_id"],))
                db.execute("DELETE FROM handoff_waits WHERE thread_id=?", (chat["current_thread_id"],))
                db.execute("DELETE FROM response_timeouts WHERE chat_id=?", (chat_id,))
                db.execute("UPDATE chats SET brand=?,status='queued',agent_id=NULL,assigned_at=NULL,"
                           "first_response_at=NULL,last_message_at=? WHERE id=?", (group_id, time.time(), chat_id))
                event(db, chat_id, "Sistem", "system", f"Chat ditransfer ke grup {group_id}.")
                return {"ok": True}
            target = db.execute("SELECT id, COALESCE(NULLIF(display_name,''),name) AS name, role, chat_limit FROM agents WHERE id=?",
                                (body.agent_id,)).fetchone()
            if not target or target["id"] in {user["id"], chat["agent_id"]}:
                fail(422, "Pilih agen lain yang terdaftar")
            if not can_access(db, target, group_id):
                fail(422, "Agen tujuan tidak memiliki akses ke grup chat ini")
            if not online(db, target["id"], group_id):
                fail(409, "Agen tujuan offline; chat tetap menjadi tanggung jawab Anda")
            if chat["status"] == "active" and not has_capacity(db, target):
                fail(409, "Kapasitas chat aktif agen tujuan sudah penuh")
            if body.note.strip():
                event(db, chat_id, user["name"], "message", body.note.strip(), private=True, author_id=user["id"])
            if body.owner_id is not None:
                event(db, chat_id, "Sistem", "system",
                      f"Transfer melalui supervisi oleh {user['name']}.", private=True, author_id=user["id"])
            if group_id != chat["brand"]:
                db.execute("UPDATE chats SET brand=? WHERE id=?", (group_id, chat_id))
                chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            assign(db, chat, target, time.time(), f"Chat ditransfer ke {target['name']}.")
        return {"ok": True}

    @app.post("/api/agent/chats/{chat_id}/close")
    def close(chat_id: str, request: Request):
        user = agent(request)
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user)
            current_thread(db, chat, request)
            owned(chat, user)
            finish_thread(db, chat)
            event(db, chat_id, "Sistem", "system", "Chat telah ditutup.")
        return {"ok": True}

    def save_upload(chat_id: str, request: Request, is_agent: bool, key: str, data: bytes):
        mime = attachment_type(data, allow_video=not is_agent)
        fingerprint = hashlib.sha256(b"file:" + data).hexdigest()
        user = agent(request) if is_agent else None
        with store.connect() as db:
            db.begin_write()
            chat = chat_for_agent(db, chat_id, user) if is_agent else customer(db, chat_id, request)
            current_thread(db, chat, request)
            principal = user["id"] if user else "customer"
            existing = previous_request(db, chat_id, principal, key, fingerprint)
            if existing:
                return {"event_id": existing}
            if is_agent:
                owned(chat, user)
            elif chat["status"] == "closed":
                fail(409, "Chat sudah ditutup")
            label = "Video" if mime.startswith("video/") else "Dokumen PDF" if mime == "application/pdf" else "Gambar"
            event_id = event(db, chat_id, user["name"] if user else chat["customer_name"],
                             "file", label, agent_response=is_agent)
            db.execute("INSERT INTO files VALUES (?, ?, ?)", (event_id, mime, bytes(data)))
            remember_request(db, chat_id, principal, key, fingerprint, event_id)
        return {"event_id": event_id}

    async def upload(chat_id, request, is_agent):
        key = request_key(request)
        if request.headers.get("content-length", "").isdigit() and int(request.headers["content-length"]) > MAX_ATTACHMENT:
            fail(413, "Lampiran terlalu besar (maksimal 10 MB)")
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > MAX_ATTACHMENT:
                fail(413, "Lampiran terlalu besar (maksimal 10 MB)")
        return await run_in_threadpool(save_upload, chat_id, request, is_agent, key, bytes(data))

    @app.post("/api/customer/chats/{chat_id}/files")
    async def customer_upload(chat_id: str, request: Request):
        return await upload(chat_id, request, False)

    @app.post("/api/agent/chats/{chat_id}/files")
    async def agent_upload(chat_id: str, request: Request):
        return await upload(chat_id, request, True)

    def download(chat_id, event_id, request, is_agent):
        with store.connect() as db:
            if is_agent:
                user = agent(request)
                chat_for_agent(db, chat_id, user)
            else:
                customer(db, chat_id, request)
            row = db.execute(
                "SELECT files.mime, length(files.data) AS size, "
                "CASE WHEN files.mime LIKE 'video/%' THEN NULL ELSE files.data END AS data "
                "FROM files JOIN events ON events.id=files.event_id "
                "WHERE events.id=? AND events.chat_id=? AND events.private=0", (event_id, chat_id)
            ).fetchone()
            if not row:
                fail(404, "Gambar tidak ditemukan")
            headers = {}
            video = row["mime"].startswith("video/")
            if video:
                headers["Accept-Ranges"] = "bytes"
            if row["mime"] == "application/pdf":
                headers["Content-Disposition"] = 'attachment; filename="document.pdf"'
            if request.method == "HEAD":
                headers["Content-Length"] = str(row["size"])
                return Response(media_type=row["mime"], headers=headers)
            if not video:
                return Response(row["data"], media_type=row["mime"], headers=headers)
            size = row["size"]
            start, end, status = 0, size - 1, 200
            byte_range = request.headers.get("range", "")
            if byte_range.startswith("bytes=") and "if-range" not in request.headers:
                match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", byte_range)
                if match and len(request.headers.getlist("range")) == 1 and any(match.groups()):
                    first, last = match.groups()
                    if first:
                        start = int(first)
                        end = min(int(last), size - 1) if last else size - 1
                    else:
                        start, end = max(0, size - int(last)), size - 1
                    valid = start <= end and start < size
                else:
                    valid = False
                if not valid:
                    raise HTTPException(status_code=416, detail="Rentang video tidak valid",
                                        headers={"Content-Range": f"bytes */{size}", **headers})
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            part = db.execute(
                "SELECT substr(files.data,?,?) AS data FROM files JOIN events ON events.id=files.event_id "
                "WHERE events.id=? AND events.chat_id=? AND events.private=0",
                (start + 1, end - start + 1, event_id, chat_id)).fetchone()
            if not part:
                fail(404, "Gambar tidak ditemukan")
            return Response(part["data"], status_code=status, media_type=row["mime"], headers=headers)

    @app.api_route("/api/customer/chats/{chat_id}/files/{event_id}", methods=["GET", "HEAD"])
    def customer_file(chat_id: str, event_id: str, request: Request):
        return download(chat_id, event_id, request, False)

    @app.api_route("/api/agent/chats/{chat_id}/files/{event_id}", methods=["GET", "HEAD"])
    def agent_file(chat_id: str, event_id: str, request: Request):
        return download(chat_id, event_id, request, True)

    return app


app = create_app(
    Path(os.environ.get("CHAT_DATABASE", ROOT / "data" / "chat.sqlite3")),
    media_only=os.environ.get("CHAT_MEDIA_ONLY") == "1",
    postgres_config=Path(os.environ["CHAT_POSTGRES_CONFIG"]) if "CHAT_POSTGRES_CONFIG" in os.environ else None,
    knowledge_enabled=os.environ.get("CHAT_KNOWLEDGE_ENABLED") == "1",
    knowledge_document_enabled=os.environ.get("CHAT_KNOWLEDGE_DOCUMENT_ENABLED") == "1",
    ai_settings_key=ai_settings.load_key(Path(os.environ["CHAT_AI_SETTINGS_KEY_FILE"]))
    if "CHAT_AI_SETTINGS_KEY_FILE" in os.environ else None,
    ai_settings_admin_enabled=os.environ.get("CHAT_AI_SETTINGS_ADMIN_ENABLED", "1") == "1",
    ai_vault_enabled=os.environ.get("CHAT_AI_VAULT_ENABLED") == "1",
    harness_enabled=os.environ.get("CHAT_HARNESS_ENABLED") == "1",
    ai_qwen_owner_enabled=os.environ.get("CHAT_AI_QWEN_OWNER_ENABLED") == "1",
    ai_qwen_enabled=os.environ.get("CHAT_AI_QWEN_ENABLED") == "1",
    employee_hybrid_key=ai_settings.load_provider_key(Path(os.environ["CHAT_EMPLOYEE_HYBRID_KEY_FILE"]))
    if "CHAT_EMPLOYEE_HYBRID_KEY_FILE" in os.environ else None,
    multi_ai_enabled=os.environ.get("CHAT_MULTI_AI_ENABLED") == "1",
    ai_legacy_models=dict(item.split(":", 1) for item in os.environ["CHAT_AI_LEGACY_MODELS"].split(","))
    if os.environ.get("CHAT_AI_LEGACY_MODELS") else None,
    ai_legacy_keys={provider: ai_settings.load_provider_key(Path(os.environ[variable]))
                    for provider, variable in (("gemini", "CHAT_AI_LEGACY_GEMINI_KEY_FILE"),
                                               ("openai", "CHAT_AI_LEGACY_OPENAI_KEY_FILE"))
                    if variable in os.environ},
    knowledge_source=Path(os.environ["CHAT_KNOWLEDGE_SOURCE"]) if os.environ.get("CHAT_KNOWLEDGE_SOURCE") else None,
    knowledge_source_family=os.environ.get("CHAT_KNOWLEDGE_SOURCE_FAMILY") or None,
    public_origin=os.environ.get("CHAT_PUBLIC_ORIGIN"),
    public_customers=os.environ.get("CHAT_PUBLIC_CUSTOMERS") == "1",
    trusted_proxy_ips=tuple(value.strip() for value in os.environ["CHAT_TRUSTED_PROXY_IPS"].split(","))
    if os.environ.get("CHAT_TRUSTED_PROXY_IPS") else (),
    ipv4_edge_origin=os.environ.get("CHAT_IPV4_EDGE_ORIGIN"),
    ipv4_edge_key=os.environ.get("CHAT_IPV4_EDGE_KEY", ""),
    customer_alias_origins=tuple(value.strip() for value in os.environ["CHAT_CUSTOMER_ALIAS_ORIGINS"].split(","))
    if "CHAT_CUSTOMER_ALIAS_ORIGINS" in os.environ else (),
    allowed_ips=tuple(value.strip() for value in os.environ["CHAT_ALLOWED_IPS"].split(","))
    if "CHAT_ALLOWED_IPS" in os.environ else (),
    monitor_ip=os.environ.get("CHAT_MONITOR_IP"),
    office_issuer_key=load_issuer_key(),
    monitor_backup_marker=Path(os.environ["CHAT_MONITOR_BACKUP_MARKER"])
    if "CHAT_MONITOR_BACKUP_MARKER" in os.environ else None,
    access_cloudflare=Cloudflare(
        os.environ.get("CHAT_CF_API_TOKEN"), os.environ.get("CHAT_CF_ZONE_ID"),
        os.environ.get("CHAT_CF_RULESET_ID"), os.environ.get("CHAT_CF_RULE_ID"),
    ) if os.environ.get("CHAT_AGENT_IP_RESTRICTIONS") == "1" else None,
)


def create_media_app() -> FastAPI:
    if not app.state.media_only:
        raise RuntimeError("Entrypoint media memerlukan CHAT_MEDIA_ONLY=1")
    return app
