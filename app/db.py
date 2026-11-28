"""SQLite persistence: contract state, trial sheets and termination receipts.

A single connection is shared across FastAPI's thread pool and guarded by a
re-entrant lock.  Short critical sections only: the trial solver runs on an
in-memory snapshot outside the lock, so deliveries are never blocked by
solving.  Multi-statement writes use BEGIN IMMEDIATE transactions.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.environ.get("APP_DB_PATH", "./data/app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id      TEXT PRIMARY KEY,
    delivery_date TEXT NOT NULL,
    ccy1          TEXT NOT NULL,
    ccy2          TEXT NOT NULL,
    base_ccy      TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contracts (
    contract_no TEXT PRIMARY KEY,
    batch_id    TEXT NOT NULL REFERENCES batches(batch_id),
    party_a     TEXT NOT NULL,
    party_b     TEXT NOT NULL,
    pay_ccy_a   TEXT NOT NULL,
    pay_amt_a   INTEGER NOT NULL CHECK (pay_amt_a > 0),
    pay_ccy_b   TEXT NOT NULL,
    pay_amt_b   INTEGER NOT NULL CHECK (pay_amt_b > 0),
    state       TEXT NOT NULL DEFAULT 'ACTIVE'
                CHECK (state IN ('ACTIVE', 'DELIVERED', 'TERMINATED')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    created_by_transfer TEXT  -- original contract number when split off by a transfer
);
CREATE INDEX IF NOT EXISTS idx_contracts_batch_state ON contracts(batch_id, state);

CREATE TABLE IF NOT EXISTS trials (
    trial_id        TEXT PRIMARY KEY,
    batch_id        TEXT NOT NULL REFERENCES batches(batch_id),
    status          TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK (status IN ('PENDING', 'CONFIRMED', 'REJECTED')),
    base_ccy        TEXT NOT NULL,
    quote_ccy       TEXT NOT NULL,
    base_reduction  INTEGER NOT NULL,
    quote_reduction INTEGER NOT NULL,
    contract_nos    TEXT NOT NULL,  -- JSON array snapshot of the pick
    reject_reason   TEXT,
    created_at      TEXT NOT NULL,
    decided_at      TEXT
);

CREATE TABLE IF NOT EXISTS trial_items (
    trial_id    TEXT NOT NULL REFERENCES trials(trial_id),
    contract_no TEXT NOT NULL REFERENCES contracts(contract_no),
    PRIMARY KEY (trial_id, contract_no)
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id      TEXT PRIMARY KEY,
    trial_id        TEXT NOT NULL UNIQUE REFERENCES trials(trial_id),
    batch_id        TEXT NOT NULL,
    base_ccy        TEXT NOT NULL,
    quote_ccy       TEXT NOT NULL,
    base_reduction  INTEGER NOT NULL,
    quote_reduction INTEGER NOT NULL,
    contract_nos    TEXT NOT NULL,  -- JSON array
    terminated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contract_transfers (
    transfer_id           TEXT PRIMARY KEY,
    transfer_no           TEXT NOT NULL UNIQUE,
    contract_no           TEXT NOT NULL REFERENCES contracts(contract_no),
    batch_id              TEXT NOT NULL,
    from_party            TEXT NOT NULL,
    to_party              TEXT NOT NULL,
    base_ccy              TEXT NOT NULL,
    quote_ccy             TEXT NOT NULL,
    base_amount           INTEGER NOT NULL CHECK (base_amount > 0),
    quote_amount          INTEGER NOT NULL CHECK (quote_amount > 0),
    new_contract_no       TEXT NOT NULL UNIQUE,
    residual_contract_no  TEXT NOT NULL,
    new_base_amount       INTEGER NOT NULL CHECK (new_base_amount > 0),
    new_quote_amount      INTEGER NOT NULL CHECK (new_quote_amount > 0),
    residual_base_amount  INTEGER NOT NULL CHECK (residual_base_amount > 0),
    residual_quote_amount INTEGER NOT NULL CHECK (residual_quote_amount > 0),
    request_hash          TEXT NOT NULL,
    created_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfers_contract ON contract_transfers(contract_no);
"""

# Additive migrations for databases created by earlier versions.  Columns are
# nullable so existing rows and old pending trials keep working unchanged.
MIGRATIONS = [
    ("contracts", "created_by_transfer", "TEXT"),
    ("trial_items", "terms_hash", "TEXT"),
]

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        directory = os.path.dirname(os.path.abspath(DB_PATH))
        os.makedirs(directory, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.execute("PRAGMA busy_timeout=5000")
    return _conn


def init_db() -> None:
    with _lock:
        conn = get_conn()
        conn.executescript(SCHEMA)
        for table, column, decl in MIGRATIONS:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def reset_db() -> None:
    """Drop the database file and recreate the schema (used by tests)."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None
        for suffix in ("", "-wal", "-shm"):
            path = DB_PATH + suffix
            if os.path.exists(path):
                os.remove(path)
        init_db()


@contextmanager
def locked():
    """Serialize access to the shared connection."""
    with _lock:
        yield


@contextmanager
def txn():
    """Atomic multi-statement write (single-writer BEGIN IMMEDIATE)."""
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
