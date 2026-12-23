"""Short-lived adapter state. Business receipts belong to the owner API."""

from contextlib import contextmanager
from secrets import token_urlsafe
import sqlite3
from time import time


_RECEIPT_SECONDS = 48 * 60 * 60
_BUTTON_SECONDS = 10 * 60
_RECEIPT_LIMIT = 4096
_BUTTON_LIMIT = 128
_ATTEMPT_LIMIT = 3


class StoreFull(Exception):
    pass


class Store:
    def __init__(self, path, *, clock=time):
        self._path = path
        self._clock = clock

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self._path, timeout=1)
        try:
            with db:
                db.execute("PRAGMA secure_delete = ON")
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def _ensure_delivery_preferences(db):
        db.execute("""
            CREATE TABLE IF NOT EXISTS notification_preferences (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
            )
        """)

    def enabled(self) -> bool:
        with self._transaction() as db:
            self._ensure_delivery_preferences(db)
            row = db.execute("SELECT enabled FROM notification_preferences WHERE id = 1").fetchone()
        return row is not None and row[0] == 1

    def set_enabled(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ValueError("Notification preference must be a boolean")
        with self._transaction() as db:
            self._ensure_delivery_preferences(db)
            db.execute("""
                INSERT INTO notification_preferences (id, enabled) VALUES (1, ?)
                ON CONFLICT (id) DO UPDATE SET enabled = excluded.enabled
            """, (int(enabled),))

    @staticmethod
    def _ensure_buttons(db):
        db.execute("""
            CREATE TABLE IF NOT EXISTS buttons (
                token TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
                issued_by INTEGER NOT NULL, message_id INTEGER, expires REAL NOT NULL, intent TEXT NOT NULL,
                button_group TEXT
            )
        """)
        if not any(column[1] == "button_group" for column in db.execute("PRAGMA table_info(buttons)")):
            db.execute("ALTER TABLE buttons ADD COLUMN button_group TEXT")

    def begin(self, key, *, message_id, callback):
        owner, chat, _ = key
        now = self._clock()
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS update_receipts (
                    owner INTEGER NOT NULL, chat INTEGER NOT NULL, update_id INTEGER NOT NULL,
                    message_id INTEGER, callback TEXT, expires REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0,
                    intent TEXT, attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (owner, chat, update_id)
                )
            """)
            if not any(column[1] == "attempts" for column in db.execute("PRAGMA table_info(update_receipts)")):
                db.execute("ALTER TABLE update_receipts ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            self._ensure_buttons(db)
            db.execute("DELETE FROM buttons WHERE expires <= ?", (now,))
            db.execute("DELETE FROM update_receipts WHERE expires <= ?", (now,))
            previous = db.execute("""
                SELECT message_id, callback, done, intent, attempts FROM update_receipts
                WHERE owner = ? AND chat = ? AND update_id = ?
            """, key).fetchone()
            if previous is not None:
                saved_message, saved_callback, done, intent, attempts = previous
                if (saved_message, saved_callback) != (message_id, callback):
                    return "stale", None, False
                if done:
                    return "duplicate", None, False
                if attempts >= _ATTEMPT_LIMIT:
                    # The last attempt started before a crash. Its effect is unknown.
                    self._finish(db, key)
                    return "uncertain", None, False
                db.execute("""
                    UPDATE update_receipts SET attempts = attempts + 1
                    WHERE owner = ? AND chat = ? AND update_id = ?
                """, key)
                return "pending", intent, attempts + 1 == _ATTEMPT_LIMIT

            if db.execute("SELECT COUNT(*) FROM update_receipts").fetchone()[0] >= _RECEIPT_LIMIT:
                raise StoreFull("Telegram state is full")
            intent = None
            if callback is not None:
                button = db.execute("""
                    SELECT intent, button_group FROM buttons
                    WHERE token = ? AND owner = ? AND chat = ? AND message_id = ?
                """, (callback, owner, chat, message_id)).fetchone()
                if button is None:
                    return "stale", None, False
                intent, group = button
                if group is None:
                    db.execute("DELETE FROM buttons WHERE token = ?", (callback,))
                else:
                    self._invalidate(db, owner, chat, group)
            db.execute("""
                INSERT INTO update_receipts (owner, chat, update_id, message_id, callback, expires, intent, attempts)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            """, (*key, message_id, callback, now + _RECEIPT_SECONDS, intent))
            return "pending", intent, False

    def record_intent(self, key, intent: str, *, replaces: str | None = None) -> None:
        with self._transaction() as db:
            changed = db.execute("""
                UPDATE update_receipts SET intent = ? WHERE owner = ? AND chat = ? AND update_id = ?
                AND done = 0 AND intent IS ?
            """, (intent, *key, replaces)).rowcount
            if changed != 1:
                raise ValueError("An intent already exists for this update")

    def finish(self, key) -> None:
        with self._transaction() as db:
            self._finish(db, key)

    @staticmethod
    def _finish(db, key) -> None:
        db.execute("""
            UPDATE update_receipts SET done = 1, intent = NULL WHERE owner = ? AND chat = ? AND update_id = ?
        """, key)

    def issue(self, key, intent: str, *, group: str | None = None) -> str:
        token = token_urlsafe(24)
        now = self._clock()
        with self._transaction() as db:
            db.execute("DELETE FROM buttons WHERE expires <= ?", (now,))
            if db.execute("SELECT COUNT(*) FROM buttons").fetchone()[0] >= _BUTTON_LIMIT:
                raise StoreFull("Telegram confirmation state is full")
            db.execute("""
                INSERT INTO buttons (token, owner, chat, issued_by, expires, intent, button_group)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (token, *key, now + _BUTTON_SECONDS, intent, group))
        return token

    def invalidate(self, key, group: str) -> None:
        owner, chat, _ = key
        with self._transaction() as db:
            self._invalidate(db, owner, chat, group)

    @staticmethod
    def _invalidate(db, owner: int, chat: int, group: str) -> None:
        db.execute("DELETE FROM buttons WHERE owner = ? AND chat = ? AND button_group = ?", (owner, chat, group))

    def bind(self, key, token: str, message_id: int) -> None:
        with self._transaction() as db:
            changed = db.execute("""
                UPDATE buttons SET message_id = ? WHERE token = ? AND owner = ? AND chat = ? AND issued_by = ?
                AND message_id IS NULL AND expires > ?
            """, (message_id, token, *key, self._clock())).rowcount
            if changed != 1:
                raise ValueError("Telegram button cannot be bound")
