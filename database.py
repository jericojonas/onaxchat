"""Connections shared by the existing SQLite deployment and the opt-in PostgreSQL cluster."""

import ipaddress
import json
import logging
from pathlib import Path
import re
import socket
import sqlite3
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from threading import Lock

import pg8000.dbapi


pg8000.dbapi.paramstyle = "qmark"
INTEGRITY_ERRORS = (sqlite3.IntegrityError, pg8000.dbapi.IntegrityError)
WRITE_LOCK = 529373296369
# Lock terpisah untuk riwayat status agen: heartbeat observed_until tidak menahan lock tulis global.
STATUS_LOCK = 529373296370
_PREFERRED_HOSTS: dict[tuple[tuple[str, ...], int, str, str], str] = {}
_ConnectionKey = tuple[str, int, str, str, str, int]
_IDLE_CONNECTIONS: list[tuple[_ConnectionKey, pg8000.dbapi.Connection]] = []
_PRIVATE_IPV4_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
)))
# Stream inbox/widget membaca tiap 0,5 detik; batas 4 membuat koneksi berlebih ditutup lalu dibuat ulang
# (login SCRAM) berulang-ulang dan menghabiskan CPU host 2 core pada jam sibuk (terukur 2 Desember 2026).
_IDLE_LIMIT = 16
_CONNECTION_LOCK = Lock()
_LOGGER = logging.getLogger(__name__)
# Tabel yang menaikkan chat_revisions (trigger chat_ha_signal); tulisan ke tabel ini memberi tahu stream
# lewat NOTIFY saat commit, sehingga stream tidak perlu polling database.
CHANGE_CHANNEL = "chat_ha_changes"
_CHAT_WRITE = re.compile(
    r"\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(events|chat_typing|chat_reads|chat_reactions|thread_tags"
    r"|whispers|chats|threads)\b", re.IGNORECASE)
_ANY_WRITE = re.compile(r"\s*(?:INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
# Diisi middleware per request: daftar yang bertambah setiap transaksi tulis ter-commit. Objek list dibagi ke
# thread pool sehingga exception handler tahu apakah request sudah menyimpan sebagian perubahan.
COMMITTED_WRITES: ContextVar[list | None] = ContextVar("committed_writes", default=None)
# remote_apply dengan quorum strict ANY 2: bila satu replika hilang mendadak, COMMIT menunggu sampai Patroni
# mengeluarkannya dari quorum (terukur 17–26 detik, 9 Desember 2026). Saat itu transaksi sudah ter-commit di
# primary, sehingga socket timeout biasa (maks. 10 detik) hanya menghasilkan error ambigu atas tulisan yang
# sebenarnya tersimpan. Batas lebih panjang ini hanya berlaku selama COMMIT.
COMMIT_WAIT_SECONDS = 35.0


def _take_connection(key: _ConnectionKey):
    with _CONNECTION_LOCK:
        for index in range(len(_IDLE_CONNECTIONS) - 1, -1, -1):
            if _IDLE_CONNECTIONS[index][0] == key:
                return _IDLE_CONNECTIONS.pop(index)[1]
    return None


def _discard_connection(connection):
    try:
        connection.close()
    except (pg8000.dbapi.InterfaceError, OSError):
        _LOGGER.warning("Koneksi PostgreSQL terputus saat dibuang dari cache.")


def _commit(connection) -> None:
    sock = getattr(connection, "_usock", None)
    previous = sock.gettimeout() if isinstance(sock, socket.socket) else None
    if previous is None or previous >= COMMIT_WAIT_SECONDS:
        connection.commit()
        return
    sock.settimeout(COMMIT_WAIT_SECONDS)
    try:
        connection.commit()
    finally:
        if sock.fileno() != -1:
            sock.settimeout(previous)


class DatabaseUnavailable(RuntimeError):
    pass


class LockUnavailable(pg8000.dbapi.OperationalError):
    """Transaksi yang memakai yield_locks melewati lock_timeout karena bentrok dengan transaksi lain."""


DATABASE_ERRORS = (sqlite3.Error, pg8000.dbapi.Error, DatabaseUnavailable)


@contextmanager
def postgres_errors():
    try:
        yield
    except pg8000.dbapi.DatabaseError as error:
        details = error.args[0] if error.args else {}
        code = details.get("C", "") if isinstance(details, dict) else ""
        if isinstance(code, str) and code.startswith("23"):
            raise pg8000.dbapi.IntegrityError(*error.args) from error
        if code == "55P03":
            raise LockUnavailable(*error.args) from error
        raise


class SQLiteConnection(sqlite3.Connection):
    def begin_write(self) -> None:
        self.execute("BEGIN IMMEDIATE")

    def begin_read(self) -> None:
        self.execute("BEGIN")

    def yield_locks(self, milliseconds: int) -> None:
        # SQLite menyerialkan penulis per database, sehingga tidak ada siklus lock baris.
        pass

    def lock_status(self) -> None:
        if not self.in_transaction:
            self.execute("BEGIN IMMEDIATE")


def ascii_lower(value: str | None) -> str | None:
    return None if value is None else value.translate(
        str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))


class Row:
    def __init__(self, names: Sequence[str], values: Sequence[object]):
        self.names = tuple(names)
        self.values = tuple(
            int(value) if isinstance(value, bool) or (
                isinstance(value, Decimal) and value == value.to_integral_value()) else value
            for value in values)

    def __getitem__(self, key: str | int):
        return self.values[key if isinstance(key, int) else self.names.index(key)]

    def __iter__(self):
        return iter(self.values)

    def __len__(self) -> int:
        return len(self.values)

    def keys(self):
        return self.names


class PostgresCursor:
    def __init__(self, cursor):
        self.cursor = cursor

    @property
    def rowcount(self):
        return self.cursor.rowcount

    @property
    def description(self):
        return self.cursor.description

    def fetchone(self):
        values = self.cursor.fetchone()
        return None if values is None else Row([column[0] for column in self.description], values)

    def fetchall(self):
        names = [column[0] for column in self.description]
        return [Row(names, values) for values in self.cursor.fetchall()]

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row


class PostgresConnection:
    def __init__(self, connection, reuse_key: _ConnectionKey | None = None):
        self._connection = connection
        self._reuse_key = reuse_key
        self._closed = False
        self._chat_changed = False
        self._wrote = False
        self.write_wait_ms: int | None = None

    @property
    def connection(self):
        if self._closed:
            raise pg8000.dbapi.InterfaceError("Connection is closed")
        return self._connection

    def execute(self, query: str, parameters: Sequence[object] = ()):
        if not self._chat_changed and _CHAT_WRITE.match(query):
            self._chat_changed = True
        if not self._wrote and _ANY_WRITE.match(query):
            self._wrote = True
        cursor = self.connection.cursor()
        with postgres_errors():
            cursor.execute(query, tuple(int(value) if isinstance(value, bool) else value
                                        for value in parameters))
        return PostgresCursor(cursor)

    def executemany(self, query: str, parameters):
        cursor = self.connection.cursor()
        with postgres_errors():
            cursor.executemany(query, [tuple(int(value) if isinstance(value, bool) else value
                                            for value in values) for values in parameters])
        return PostgresCursor(cursor)

    def begin_write(self) -> None:
        self._advisory(WRITE_LOCK)

    def lock_status(self) -> None:
        """Serialkan penulis agent_status_history; urutan selalu WRITE_LOCK lalu STATUS_LOCK."""
        self._advisory(STATUS_LOCK)

    def _advisory(self, key: int) -> None:
        if self.write_wait_ms is None:
            self.execute("SELECT pg_advisory_xact_lock(?)", (key,))
            return
        # Antrean lock dibatasi di bawah socket timeout: PostgreSQL membatalkan dengan 55P03 sehingga transaksi
        # pasti tidak ter-commit dan koneksi tetap sehat, bukan timeout socket yang hasilnya ambigu.
        self.execute(f"SET LOCAL lock_timeout = '{int(self.write_wait_ms)}ms'")
        self.execute("SELECT pg_advisory_xact_lock(?)", (key,))
        self.execute("SET LOCAL lock_timeout TO DEFAULT")

    def begin_read(self) -> None:
        self.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

    def yield_locks(self, milliseconds: int) -> None:
        """Transaksi tanpa lock tulis global mengalah ke penulis: gagal LockUnavailable sebelum
        deadlock_timeout, sehingga penulis yang menunggu barisnya tidak tertahan deteksi deadlock."""
        self.execute(f"SET LOCAL lock_timeout = '{int(milliseconds)}ms'")

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        changed, self._chat_changed = self._chat_changed, False
        wrote, self._wrote = self._wrote, False
        with postgres_errors():
            if exception_type is None:
                if changed:
                    # NOTIFY bersifat transaksional: terkirim hanya bila commit berhasil.
                    self.connection.cursor().execute("SELECT pg_notify(?, '')", (CHANGE_CHANNEL,))
                _commit(self.connection)
                if wrote and (commits := COMMITTED_WRITES.get()) is not None:
                    commits.append(True)
            else:
                self.connection.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        connection = self._connection
        if self._reuse_key is None:
            connection.close()
            return
        try:
            connection.rollback()
            connection.autocommit = True
            try:
                # Reset role, search_path and other session state before another borrower.
                connection.cursor().execute("DISCARD ALL")
            finally:
                connection.autocommit = False
        except (pg8000.dbapi.Error, OSError):
            _discard_connection(connection)
            raise
        with _CONNECTION_LOCK:
            if len(_IDLE_CONNECTIONS) < _IDLE_LIMIT:
                _IDLE_CONNECTIONS.append((self._reuse_key, connection))
                return
        _discard_connection(connection)

    def rollback(self) -> None:
        self._chat_changed = False
        self._wrote = False
        self.connection.rollback()

    def backup(self, destination: sqlite3.Connection) -> None:
        self.connection.rollback()
        self.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        metadata = self.execute("SELECT schema_json FROM chat_ha_schema WHERE id=1").fetchone()
        if metadata is None:
            raise ValueError("Metadata ekspor SQLite tidak tersedia.")
        schema = json.loads(metadata[0])
        for table in schema["tables"]:
            destination.execute(table["sql"])
        for table in schema["tables"]:
            names = table["columns"]
            if table["name"] in {"events", "whispers"}:
                names = ["rowid", *names]
            columns = ",".join(quote_identifier(name) for name in names)
            self.execute(
                f"DECLARE chat_ha_export NO SCROLL CURSOR FOR "
                f"SELECT {columns} FROM {quote_identifier(table['name'])}")
            batch_size = 1 if "BLOB" in table["types"].values() else 128
            try:
                while rows := self.execute(f"FETCH FORWARD {batch_size} FROM chat_ha_export").fetchall():
                    destination.executemany(
                        f"INSERT INTO {quote_identifier(table['name'])} ({columns}) "
                        f"VALUES ({','.join('?' for _ in names)})", [tuple(row) for row in rows])
            finally:
                self.execute("CLOSE chat_ha_export")
        for statement in schema["indexes"]:
            destination.execute(statement)
        for statement in schema["views"]:
            destination.execute(statement)
        for statement in schema["triggers"]:
            destination.execute(statement)
        destination.commit()


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def validate_private_hosts(hosts: Sequence[str]) -> None:
    try:
        addresses = [ipaddress.IPv4Address(host) for host in hosts]
    except ipaddress.AddressValueError as error:
        raise ValueError("Host database harus berupa alamat IPv4 privat.") from error
    if any(not any(address in network for network in _PRIVATE_IPV4_NETWORKS) for address in addresses):
        raise ValueError("Host database harus berada dalam jaringan IPv4 privat.")


def postgres_config(path: Path) -> dict:
    data = json.loads(path.read_text())
    if (not isinstance(data, dict) or set(data) != {
            "hosts", "port", "database", "user", "password", "timeout"}
            or not isinstance(data["hosts"], list) or not data["hosts"]
            or any(not isinstance(value, str) or not value for value in
                   (data["database"], data["user"], data["password"]))
            or type(data["port"]) is not int or data["port"] != 5440
            or type(data["timeout"]) is not int or not 1 <= data["timeout"] <= 10):
        raise ValueError("Konfigurasi PostgreSQL HA tidak valid.")
    validate_private_hosts(data["hosts"])
    return data


def connect_postgres(path: Path, *, bounded_writes: bool = False) -> PostgresConnection:
    config = postgres_config(path)
    key = (tuple(config["hosts"]), config["port"], config["database"], config["user"])
    preferred = _PREFERRED_HOSTS.get(key)
    hosts = ([preferred] + [host for host in config["hosts"] if host != preferred]
             if preferred in config["hosts"] else config["hosts"])
    failures = []
    for host in hosts:
        reuse_key = (host, config["port"], config["database"], config["user"],
                     config["password"], config["timeout"])
        cached = _take_connection(reuse_key)
        for borrowed in (cached, None) if cached is not None else (None,):
            connection = borrowed
            if connection is None:
                try:
                    # Server HA menolak SSL; lalu lintas berada di mesh WireGuard. Dengan ssl_context=None pg8000
                    # tetap memuat seluruh CA sistem setiap koneksi sebelum jatuh ke koneksi biasa.
                    connection = pg8000.dbapi.connect(
                        host=host, port=config["port"], database=config["database"],
                        user=config["user"], password=config["password"], timeout=config["timeout"],
                        ssl_context=False)
                except pg8000.dbapi.DatabaseError as error:
                    details = error.args[0] if error.args else {}
                    code = details.get("C") if isinstance(details, dict) else None
                    if code in {"28P01", "28000", "3D000"}:
                        raise DatabaseUnavailable("Akses database HA ditolak; periksa konfigurasi privat.") from error
                    if code not in {"57P03", "57P01", "53300"}:
                        raise
                    failures.append(host)
                    continue
                except (pg8000.dbapi.InterfaceError, OSError):
                    failures.append(host)
                    continue
            selected = False
            try:
                cursor = connection.cursor()
                cursor.execute(
                    "SELECT pg_is_in_recovery() OR current_setting('transaction_read_only')::boolean, "
                    "current_setting('synchronous_commit')='remote_apply' "
                    "AND current_setting('synchronous_standby_names')<>''")
                standby, synchronous = cursor.fetchone()
                connection.rollback()
                if not standby and synchronous:
                    selected = True
                    _PREFERRED_HOSTS[key] = host
                    result = PostgresConnection(connection, reuse_key)
                    if bounded_writes:
                        result.write_wait_ms = max(500, config["timeout"] * 1000 - 1000)
                    return result
                failures.append(host)
                break
            except (pg8000.dbapi.InterfaceError, OSError):
                failures.append(host)
                if borrowed is not None:
                    _LOGGER.warning("Koneksi PostgreSQL tersimpan terputus; memeriksa koneksi baru.")
            finally:
                if not selected:
                    _discard_connection(connection)
    raise DatabaseUnavailable("Tidak ada primary PostgreSQL HA yang dapat diakses: " + ", ".join(failures))


def listen_postgres(path: Path):
    """Dedicated (never pooled) autocommit connection on the current primary, subscribed to chat changes."""
    wrapper = connect_postgres(path)
    wrapper._reuse_key = None
    connection = wrapper.connection
    try:
        connection.rollback()
        connection.autocommit = True
        connection.cursor().execute(f"LISTEN {CHANGE_CHANNEL}")
    except (pg8000.dbapi.Error, OSError):
        wrapper.close()
        raise
    return connection
