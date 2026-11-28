"""Synthetic demo batch used for the /docs walkthrough.

Nine USD/CNY forwards (base USD, delivery 2026-12-01) across five
institutions.  Eight of them form zero-net cycles and can be terminated
together; FXD-0006 is unmatched (EPSILON appears nowhere else) and can never
be part of a terminable group.

Optimal pick: FXD-0001..0005 + FXD-0007..0009
  USD gross reduction: 3*1_000_000 + 2*500_000 + 3*750_000 = 6_250_000
  CNY gross reduction: 3*7_100_000 + 2*3_550_000 + 3*5_325_000 = 44_375_000
"""

from __future__ import annotations

import sqlite3

from . import db

DEMO_BATCH_ID = "B-DEMO-0001"
DEMO_DELIVERY_DATE = "2026-12-01"
DEMO_CCY1 = "USD"
DEMO_CCY2 = "CNY"
DEMO_BASE_CCY = "USD"

# (contract_no, party_a, pay_ccy_a, pay_amt_a, party_b, pay_ccy_b, pay_amt_b)
DEMO_CONTRACTS = [
    ("FXD-0001", "ALPHA", "USD", 1_000_000, "BETA", "CNY", 7_100_000),
    ("FXD-0002", "BETA", "USD", 1_000_000, "GAMMA", "CNY", 7_100_000),
    ("FXD-0003", "GAMMA", "USD", 1_000_000, "ALPHA", "CNY", 7_100_000),
    ("FXD-0004", "ALPHA", "USD", 500_000, "DELTA", "CNY", 3_550_000),
    ("FXD-0005", "DELTA", "USD", 500_000, "ALPHA", "CNY", 3_550_000),
    ("FXD-0006", "EPSILON", "USD", 2_000_000, "BETA", "CNY", 14_200_000),  # unmatched
    ("FXD-0007", "GAMMA", "USD", 750_000, "DELTA", "CNY", 5_325_000),
    ("FXD-0008", "DELTA", "USD", 750_000, "BETA", "CNY", 5_325_000),
    ("FXD-0009", "BETA", "USD", 750_000, "GAMMA", "CNY", 5_325_000),
]


def insert_demo_batch(conn: sqlite3.Connection, batch_id: str, contract_suffix: str = "") -> None:
    """Insert the synthetic batch and its contracts inside an open txn."""
    now = db.utcnow()
    conn.execute(
        "INSERT INTO batches (batch_id, delivery_date, ccy1, ccy2, base_ccy, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (batch_id, DEMO_DELIVERY_DATE, DEMO_CCY1, DEMO_CCY2, DEMO_BASE_CCY, now),
    )
    conn.executemany(
        "INSERT INTO contracts (contract_no, batch_id, party_a, party_b,"
        " pay_ccy_a, pay_amt_a, pay_ccy_b, pay_amt_b, state, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
        [
            (no + contract_suffix, batch_id, pa, pb, ca, aa, cb, ab, now, now)
            for (no, pa, ca, aa, pb, cb, ab) in DEMO_CONTRACTS
        ],
    )


def seed_if_empty() -> str | None:
    """Seed the demo batch at startup when the database has no batches."""
    with db.locked(), db.txn() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM batches").fetchone()
        if row["c"] > 0:
            return None
        insert_demo_batch(conn, DEMO_BATCH_ID)
    return DEMO_BATCH_ID
