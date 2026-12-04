"""SQLite access: one connection per operation, explicit transactions."""

import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    body_hash TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    possible_duplicate_of TEXT REFERENCES orders(id),
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    items TEXT NOT NULL,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('new', 'paid', 'failed')),
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_fingerprint ON orders(fingerprint, created_at);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    body_hash TEXT NOT NULL,
    result TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL DEFAULT 'telegram' CHECK (channel IN ('telegram', 'sheets')),
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER NOT NULL
);
"""


@contextmanager
def connect(path):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(path):
    """Write transaction: the lock is taken at the start, so check + insert is atomic."""
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def init(path):
    with connect(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(outbox)")]
        if "channel" not in columns:  # databases made before the Sheets channel
            conn.execute(
                "ALTER TABLE outbox ADD COLUMN channel TEXT NOT NULL DEFAULT 'telegram' "
                "CHECK (channel IN ('telegram', 'sheets'))"
            )
