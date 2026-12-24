"""Users, login sessions and the usage ledger, in one SQLite file shared by both servers and scripts/users.py."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

USERNAME = re.compile(r"[A-Za-z0-9._-]{2,32}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,                -- what jobs and usage refer to; a name can be changed or reused
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    monthly_usd REAL,                   -- NULL: the default, FANNOTATE_USER_MONTHLY_USD
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,        -- the token itself is only in the user's cookie
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (      -- rows outlive their user, so deleting one doesn't reset the total
    day TEXT NOT NULL,                  -- UTC, YYYY-MM-DD
    user_id TEXT NOT NULL,
    service TEXT NOT NULL,              -- claude | speech | job | generation
    amount REAL NOT NULL,               -- requests, minutes, or a count
    usd REAL NOT NULL,
    PRIMARY KEY (day, user_id, service)
);
"""


@dataclass(frozen=True)
class User:
    id: str
    username: str
    enabled: bool
    monthly_usd: float | None
    created: float


_USER = "u.id, u.username, u.enabled, u.monthly_usd, u.created"


def _user(row) -> User | None:
    return User(row[0], row[1], bool(row[2]), row[3], row[4]) if row else None


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Database:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        path = data_dir / "fannotate.db"
        # Created owner-only before SQLite opens it; its -wal and -shm files take the same mode.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _run(self, sql: str, *args) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    def _one(self, sql: str, *args):
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, *args) -> list:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # --- users -----------------------------------------------------------
    def add_user(self, username: str, password_hash: str, monthly_usd: float | None = None) -> User:
        if not USERNAME.fullmatch(username):
            raise ValueError("A username is 2-32 letters, digits, dots, dashes or underscores.")
        user_id = uuid.uuid4().hex
        try:
            self._run("INSERT INTO users (id, username, password_hash, monthly_usd, created) VALUES (?, ?, ?, ?, ?)",
                      user_id, username, password_hash, monthly_usd, time.time())
        except sqlite3.IntegrityError as e:
            raise ValueError(f"There is already a user named {username!r}.") from e
        return self.user(user_id)

    def user(self, user_id: str) -> User | None:
        return _user(self._one(f"SELECT {_USER} FROM users u WHERE id = ?", user_id))

    def user_named(self, username: str) -> User | None:
        return _user(self._one(f"SELECT {_USER} FROM users u WHERE username = ?", username))

    def users(self) -> list[User]:
        return [_user(r) for r in self._all(f"SELECT {_USER} FROM users u ORDER BY username")]

    def password_hash(self, username: str) -> tuple[str, str] | None:
        """(user id, password hash) of an enabled user."""
        return self._one("SELECT id, password_hash FROM users WHERE username = ? AND enabled = 1", username)

    def rename(self, user_id: str, username: str) -> None:
        if not USERNAME.fullmatch(username):
            raise ValueError("A username is 2-32 letters, digits, dots, dashes or underscores.")
        try:
            self._run("UPDATE users SET username = ? WHERE id = ?", username, user_id)
        except sqlite3.IntegrityError as e:
            raise ValueError(f"There is already a user named {username!r}.") from e

    def set_password(self, user_id: str, password_hash: str) -> None:
        self._run("UPDATE users SET password_hash = ? WHERE id = ?", password_hash, user_id)
        self.end_sessions(user_id)

    def set_enabled(self, user_id: str, enabled: bool) -> None:
        self._run("UPDATE users SET enabled = ? WHERE id = ?", int(enabled), user_id)
        if not enabled:
            self.end_sessions(user_id)

    def set_budget(self, user_id: str, monthly_usd: float | None) -> None:
        self._run("UPDATE users SET monthly_usd = ? WHERE id = ?", monthly_usd, user_id)

    def delete_user(self, user_id: str) -> None:
        self._run("DELETE FROM users WHERE id = ?", user_id)

    # --- sessions --------------------------------------------------------
    def start_session(self, user_id: str, seconds: float) -> str:
        now = time.time()
        self._run("DELETE FROM sessions WHERE expires < ?", now)
        token = secrets.token_urlsafe(32)
        self._run("INSERT INTO sessions VALUES (?, ?, ?)", _token_hash(token), user_id, now + seconds)
        return token

    def session_user(self, token: str) -> User | None:
        return _user(self._one(
            f"SELECT {_USER} FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires > ? AND u.enabled = 1", _token_hash(token), time.time()))

    def end_session(self, token: str) -> None:
        self._run("DELETE FROM sessions WHERE token_hash = ?", _token_hash(token))

    def end_sessions(self, user_id: str) -> None:
        self._run("DELETE FROM sessions WHERE user_id = ?", user_id)

    # --- usage -----------------------------------------------------------
    def add_usage(self, user_id: str, service: str, amount: float, usd: float = 0.0) -> None:
        self._run("INSERT INTO usage VALUES (?, ?, ?, ?, ?) ON CONFLICT (day, user_id, service) "
                  "DO UPDATE SET amount = amount + excluded.amount, usd = usd + excluded.usd",
                  today(), user_id, service, amount, usd)

    def spent(self, period: str, user_id: str | None = None) -> float:
        """US dollars spent in a day ("2026-12-23") or month ("2026-12"), by one user or everyone."""
        sql, args = "SELECT COALESCE(SUM(usd), 0) FROM usage WHERE day >= ? AND day <= ?", [period, period + "~"]
        if user_id is not None:
            sql, args = sql + " AND user_id = ?", [*args, user_id]
        return self._one(sql, *args)[0]

    def count_today(self, service: str, user_id: str | None = None) -> float:
        sql, args = "SELECT COALESCE(SUM(amount), 0) FROM usage WHERE day = ? AND service = ?", [today(), service]
        if user_id is not None:
            sql, args = sql + " AND user_id = ?", [*args, user_id]
        return self._one(sql, *args)[0]
