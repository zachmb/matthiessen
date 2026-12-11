"""SQLite storage. One connection per thread; every write happens under `DB.lock`.

All SQL in the arena uses `?` parameters. Nothing is ever formatted into a statement.
"""
from __future__ import annotations

import secrets
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,              -- lower case, [a-z0-9_]
    display_name TEXT NOT NULL,
    display_key TEXT NOT NULL UNIQUE,           -- display name folded, for uniqueness
    pw_hash TEXT NOT NULL,                      -- scrypt$n$r$p$salt_hex$hash_hex
    role TEXT NOT NULL DEFAULT 'user',          -- 'user' or 'admin'
    disabled INTEGER NOT NULL DEFAULT 0,
    invite_id INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,                -- sha256 of the cookie value
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    max_uses INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    revoked INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS challenges (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'replay',
    seed TEXT NOT NULL,                         -- secret until the challenge ends
    reveal TEXT NOT NULL,                       -- JSON: how the paths were made; secret until the end
    days INTEGER NOT NULL,
    seconds_per_day REAL NOT NULL,
    start_ts REAL NOT NULL,
    starting_cash REAL NOT NULL,
    max_leverage REAL NOT NULL,
    max_position REAL NOT NULL,                 -- one name, as a fraction of equity
    commission_bps REAL NOT NULL,
    half_spread_bps REAL NOT NULL,
    min_trades INTEGER NOT NULL,
    min_active_days INTEGER NOT NULL,
    processed_index INTEGER NOT NULL DEFAULT -1,
    finalized INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bars (
    challenge_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    idx INTEGER NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
    PRIMARY KEY (challenge_id, symbol, idx)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    challenge_id INTEGER NOT NULL REFERENCES challenges(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    cash REAL NOT NULL,
    joined_index INTEGER NOT NULL,
    busted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    UNIQUE (challenge_id, user_id)
);

CREATE TABLE IF NOT EXISTS positions (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    symbol TEXT NOT NULL,
    qty INTEGER NOT NULL,
    avg_cost REAL NOT NULL,
    PRIMARY KEY (account_id, symbol)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    challenge_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,                         -- 'buy' or 'sell'
    qty INTEGER NOT NULL,
    type TEXT NOT NULL,                         -- 'market' or 'limit'
    limit_price REAL,
    status TEXT NOT NULL,                       -- open, filled, rejected, cancelled
    reason TEXT NOT NULL DEFAULT '',
    placed_index INTEGER NOT NULL,
    placed_at REAL NOT NULL,
    done_index INTEGER
);
CREATE INDEX IF NOT EXISTS orders_open ON orders(challenge_id, status);
CREATE INDEX IF NOT EXISTS orders_account ON orders(account_id, id);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY,
    order_id INTEGER,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price REAL NOT NULL,
    commission REAL NOT NULL,
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'order'          -- 'order' or 'liquidation'
);
CREATE INDEX IF NOT EXISTS fills_account ON fills(account_id, id);

CREATE TABLE IF NOT EXISTS equity (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    idx INTEGER NOT NULL,
    equity REAL NOT NULL,
    cash REAL NOT NULL,
    gross REAL NOT NULL,
    PRIMARY KEY (account_id, idx)
) WITHOUT ROWID;
"""


class DB:
    """Thread-local connections to one SQLite file, plus the write lock."""

    def __init__(self, path: str):
        self.path = str(path)
        self.lock = threading.RLock()
        self._local = threading.local()
        self._all: set = set()
        self._all_lock = threading.Lock()
        with self.lock:
            c = self.conn()
            c.executescript(SCHEMA)
            c.commit()

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            # check_same_thread is off only so close() can shut every thread's connection; each
            # connection is still used by the one thread that made it.
            c = sqlite3.connect(self.path, timeout=15, isolation_level="DEFERRED", check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=15000")
            self._local.conn = c
            with self._all_lock:
                self._all.add(c)
        return c

    def q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self.conn().execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, params).fetchone()

    def secret(self) -> bytes:
        """The server's HMAC key (for CSRF tokens). Made once and kept in the database."""
        row = self.one("SELECT value FROM meta WHERE key = ?", ("server_secret",))
        if row:
            return bytes(row["value"])
        with self.lock:
            c = self.conn()
            c.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", ("server_secret", secrets.token_bytes(32)))
            c.commit()
        return bytes(self.one("SELECT value FROM meta WHERE key = ?", ("server_secret",))["value"])

    def close_thread(self) -> None:
        """Close the calling thread's connection (request threads call this when they finish)."""
        c = getattr(self._local, "conn", None)
        if c is not None:
            self._local.conn = None
            with self._all_lock:
                self._all.discard(c)
            c.close()

    def close(self) -> None:
        """Close every connection. Only when nothing else is running."""
        with self._all_lock:
            conns, self._all = list(self._all), set()
        for c in conns:
            c.close()
        self._local = threading.local()
