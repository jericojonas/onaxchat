"""Event-driven wake-up for SSE streams via PostgreSQL LISTEN/NOTIFY (no per-stream database polling)."""

import asyncio
import logging
import select
import threading

import pg8000.dbapi

from database import DatabaseUnavailable, listen_postgres

_LOGGER = logging.getLogger(__name__)
# Tanpa notifikasi selama ini, koneksi LISTEN tetap diuji agar putus/failover terdeteksi.
_KEEPALIVE_SECONDS = 1.0


class Subscription:
    def __init__(self, relevant):
        self.relevant = relevant
        self.event = asyncio.Event()


class ChangeFeed:
    """One LISTEN connection per API process; wakes only streams whose chats changed."""

    def __init__(self, store):
        self.store = store
        self.healthy = False
        self._loop = None
        self._subscriptions = set()
        self._revisions = {}
        self._stop = threading.Event()
        self._thread = None

    def start(self, loop):
        self._loop = loop
        self._thread = threading.Thread(target=self._run, name="chat-change-feed", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def subscribe(self, relevant):
        subscription = Subscription(relevant)
        self._subscriptions.add(subscription)
        return subscription

    def unsubscribe(self, subscription):
        self._subscriptions.discard(subscription)

    def _wake(self, changed):
        for subscription in list(self._subscriptions):
            if changed is None or subscription.relevant(changed):
                subscription.event.set()

    def _publish(self, changed):
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake, changed)

    def _snapshot(self):
        with self.store.connect() as db:
            rows = db.execute("SELECT r.chat_id,r.revision,c.brand FROM chat_revisions r "
                              "JOIN chats c ON c.id=r.chat_id").fetchall()
        return {row[0]: (row[1], row[2]) for row in rows}

    def _run(self):
        backoff = 0.5
        while not self._stop.is_set():
            connection = None
            try:
                connection = listen_postgres(self.store.postgres_config)
                self._revisions = self._snapshot()
                self.healthy, backoff = True, 0.5
                self._publish(None)  # resinkron setelah (re)connect: perubahan selama putus tidak hilang
                while not self._stop.is_set():
                    select.select([connection._usock], [], [], _KEEPALIVE_SECONDS)
                    connection.cursor().execute("SELECT 1")  # membaca NotificationResponse yang tertunda
                    if not connection.notifications:
                        continue
                    connection.notifications.clear()
                    current = self._snapshot()
                    # Grup lama ikut disertakan agar agen grup asal melihat chat yang dipindahkan.
                    changed = {chat_id: {brand, self._revisions.get(chat_id, (None, brand))[1]}
                               for chat_id, (revision, brand) in current.items()
                               if self._revisions.get(chat_id, (None, None))[0] != revision}
                    self._revisions = current
                    if changed:
                        self._publish(changed)
            except (pg8000.dbapi.Error, OSError, DatabaseUnavailable, ValueError):
                _LOGGER.exception("Listener perubahan chat terputus; stream memakai pemeriksaan cadangan.")
            finally:
                self.healthy = False
                self._publish(None)
                if connection is not None:
                    try:
                        connection.close()
                    except (pg8000.dbapi.Error, OSError):
                        _LOGGER.warning("Koneksi listener perubahan chat gagal ditutup.")
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 10)
