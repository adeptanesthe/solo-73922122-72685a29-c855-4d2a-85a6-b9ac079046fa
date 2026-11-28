"""FX forward termination optimizer — offline API.

Workflow:
  1. create a batch (delivery date + currency pair + base currency, <= 28 contracts)
  2. record contracts (both parties and the currency/amount each party pays)
  3. run a trial: pick the terminable group that cuts the base-currency gross
     delivery amount the most, keeping every institution's net receivable in
     both currencies unchanged
  4. confirm the trial sheet to terminate the whole group and get a receipt

While a trial is being solved, contracts can still be delivered by contract
number.  Confirmation re-validates the sheet: if any listed contract has been
delivered or terminated since the trial, the whole sheet is rejected; changes
outside the list do not matter.  Re-confirming a confirmed sheet replays its
original receipt.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import db
from .models import (
    BatchCreate,
    BatchOut,
    ContractCreate,
    ContractOut,
    LegOut,
    ReceiptOut,
    TrialOut,
)
from .seed import insert_demo_batch, seed_if_empty
from .solver import MAX_BATCH_CONTRACTS, ContractLegs, solve


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if os.environ.get("SEED_DEMO", "true").strip().lower() in ("1", "true", "yes", "on"):
        seed_if_empty()
    yield


app = FastAPI(
    title="FX Forward Termination Optimizer",
    version="1.0.0",
    summary="Find and terminate net-neutral groups of FX forwards before delivery.",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _err(status: int, code: str, message: str, **extra) -> HTTPException:
    detail = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _contract_view(row: sqlite3.Row) -> dict:
    return {
        "contract_no": row["contract_no"],
        "batch_id": row["batch_id"],
        "party_a": row["party_a"],
        "party_b": row["party_b"],
        "legs": [
            {"party": row["party_a"], "currency": row["pay_ccy_a"], "amount": row["pay_amt_a"]},
            {"party": row["party_b"], "currency": row["pay_ccy_b"], "amount": row["pay_amt_b"]},
        ],
        "state": row["state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _batch_view(conn: sqlite3.Connection, row: sqlite3.Row, with_contracts: bool) -> dict:
    view = {
        "batch_id": row["batch_id"],
        "delivery_date": row["delivery_date"],
        "ccy1": row["ccy1"],
        "ccy2": row["ccy2"],
        "base_ccy": row["base_ccy"],
        "created_at": row["created_at"],
        "contract_count": 0,
        "contracts": [],
    }
    if with_contracts:
        rows = conn.execute(
            "SELECT * FROM contracts WHERE batch_id = ? ORDER BY contract_no",
            (row["batch_id"],),
        ).fetchall()
        view["contracts"] = [_contract_view(r) for r in rows]
        view["contract_count"] = len(rows)
    return view


def _trial_view(row: sqlite3.Row) -> dict:
    return {
        "trial_id": row["trial_id"],
        "batch_id": row["batch_id"],
        "status": row["status"],
        "base_ccy": row["base_ccy"],
        "quote_ccy": row["quote_ccy"],
        "base_reduction": row["base_reduction"],
        "quote_reduction": row["quote_reduction"],
        "contract_nos": json.loads(row["contract_nos"]),
        "reject_reason": row["reject_reason"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
    }


def _receipt_view(row: sqlite3.Row) -> dict:
    return {
        "receipt_id": row["receipt_id"],
        "trial_id": row["trial_id"],
        "batch_id": row["batch_id"],
        "status": "TERMINATED",
        "base_ccy": row["base_ccy"],
        "quote_ccy": row["quote_ccy"],
        "base_reduction": row["base_reduction"],
        "quote_reduction": row["quote_reduction"],
        "contract_nos": json.loads(row["contract_nos"]),
        "terminated_at": row["terminated_at"],
    }


def _get_batch_or_404(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        raise _err(404, "BATCH_NOT_FOUND", f"batch {batch_id} does not exist")
    return row


# --------------------------------------------------------------------------- #
# meta
# --------------------------------------------------------------------------- #

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok"}


# --------------------------------------------------------------------------- #
# batches & contracts
# --------------------------------------------------------------------------- #

@app.post("/batches", status_code=201, response_model=BatchOut, tags=["batches"])
def create_batch(body: BatchCreate):
    """Create a batch: one delivery date, one currency pair, one base currency."""
    batch_id = body.batch_id or _new_id("B")
    with db.locked(), db.txn() as conn:
        if conn.execute("SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)).fetchone():
            raise _err(409, "BATCH_EXISTS", f"batch {batch_id} already exists")
        conn.execute(
            "INSERT INTO batches (batch_id, delivery_date, ccy1, ccy2, base_ccy, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (batch_id, body.delivery_date.isoformat(), body.ccy1, body.ccy2, body.base_ccy, db.utcnow()),
        )
        row = _get_batch_or_404(conn, batch_id)
        return _batch_view(conn, row, with_contracts=True)


@app.get("/batches", response_model=list[BatchOut], tags=["batches"])
def list_batches():
    with db.locked():
        conn = db.get_conn()
        rows = conn.execute("SELECT * FROM batches ORDER BY created_at, batch_id").fetchall()
        views = []
        for row in rows:
            view = _batch_view(conn, row, with_contracts=False)
            view["contract_count"] = conn.execute(
                "SELECT COUNT(*) AS c FROM contracts WHERE batch_id = ?", (row["batch_id"],)
            ).fetchone()["c"]
            views.append(view)
        return views


@app.get("/batches/{batch_id}", response_model=BatchOut, tags=["batches"])
def get_batch(batch_id: str):
    with db.locked():
        conn = db.get_conn()
        row = _get_batch_or_404(conn, batch_id)
        return _batch_view(conn, row, with_contracts=True)


@app.post(
    "/batches/{batch_id}/contracts",
    status_code=201,
    response_model=ContractOut,
    tags=["contracts"],
)
def add_contract(batch_id: str, body: ContractCreate):
    """Record a contract: both parties and the currency/amount each party pays."""
    with db.locked(), db.txn() as conn:
        batch = _get_batch_or_404(conn, batch_id)
        pair = {batch["ccy1"], batch["ccy2"]}
        if {body.pay_ccy_a, body.pay_ccy_b} != pair:
            raise _err(
                400,
                "LEG_CURRENCY_MISMATCH",
                f"legs must be one {batch['ccy1']} leg and one {batch['ccy2']} leg",
            )
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM contracts WHERE batch_id = ?", (batch_id,)
        ).fetchone()["c"]
        if count >= MAX_BATCH_CONTRACTS:
            raise _err(400, "BATCH_FULL", f"a batch holds at most {MAX_BATCH_CONTRACTS} contracts")
        if conn.execute(
            "SELECT 1 FROM contracts WHERE contract_no = ?", (body.contract_no,)
        ).fetchone():
            raise _err(409, "CONTRACT_EXISTS", f"contract {body.contract_no} already exists")
        now = db.utcnow()
        conn.execute(
            "INSERT INTO contracts (contract_no, batch_id, party_a, party_b,"
            " pay_ccy_a, pay_amt_a, pay_ccy_b, pay_amt_b, state, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
            (
                body.contract_no, batch_id, body.party_a, body.party_b,
                body.pay_ccy_a, body.pay_amt_a, body.pay_ccy_b, body.pay_amt_b,
                now, now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM contracts WHERE contract_no = ?", (body.contract_no,)
        ).fetchone()
        return _contract_view(row)


@app.get("/contracts/{contract_no}", response_model=ContractOut, tags=["contracts"])
def get_contract(contract_no: str):
    with db.locked():
        row = db.get_conn().execute(
            "SELECT * FROM contracts WHERE contract_no = ?", (contract_no,)
        ).fetchone()
        if row is None:
            raise _err(404, "CONTRACT_NOT_FOUND", f"contract {contract_no} does not exist")
        return _contract_view(row)


@app.post("/contracts/{contract_no}/deliver", response_model=ContractOut, tags=["contracts"])
def deliver_contract(contract_no: str):
    """Send a contract to delivery by contract number.

    Only ACTIVE contracts can be delivered; a terminated contract can never
    be delivered.
    """
    with db.locked(), db.txn() as conn:
        row = conn.execute(
            "SELECT * FROM contracts WHERE contract_no = ?", (contract_no,)
        ).fetchone()
        if row is None:
            raise _err(404, "CONTRACT_NOT_FOUND", f"contract {contract_no} does not exist")
        if row["state"] == "TERMINATED":
            raise _err(409, "CONTRACT_TERMINATED", f"contract {contract_no} is terminated and cannot be delivered")
        if row["state"] == "DELIVERED":
            raise _err(409, "CONTRACT_ALREADY_DELIVERED", f"contract {contract_no} was already delivered")
        conn.execute(
            "UPDATE contracts SET state = 'DELIVERED', updated_at = ? WHERE contract_no = ?",
            (db.utcnow(), contract_no),
        )
        row = conn.execute(
            "SELECT * FROM contracts WHERE contract_no = ?", (contract_no,)
        ).fetchone()
        return _contract_view(row)


# --------------------------------------------------------------------------- #
# trials & confirmation
# --------------------------------------------------------------------------- #

@app.post("/batches/{batch_id}/trials", status_code=201, response_model=TrialOut, tags=["trials"])
def create_trial(batch_id: str):
    """Run a trial over the contracts that are ACTIVE at this point in time.

    Returns the group whose termination cuts the base-currency gross delivery
    amount the most while leaving every institution's net receivable in both
    currencies unchanged; an empty list means no terminable group exists.
    """
    with db.locked():
        conn = db.get_conn()
        batch = _get_batch_or_404(conn, batch_id)
        rows = conn.execute(
            "SELECT * FROM contracts WHERE batch_id = ? AND state = 'ACTIVE' ORDER BY contract_no",
            (batch_id,),
        ).fetchall()
        snapshot = [
            ContractLegs(
                contract_no=r["contract_no"], party_a=r["party_a"], party_b=r["party_b"],
                pay_ccy_a=r["pay_ccy_a"], pay_amt_a=r["pay_amt_a"],
                pay_ccy_b=r["pay_ccy_b"], pay_amt_b=r["pay_amt_b"],
            )
            for r in rows
        ]
        base_ccy = batch["base_ccy"]
        quote_ccy = batch["ccy1"] if batch["ccy2"] == base_ccy else batch["ccy2"]

    # Solve on the snapshot WITHOUT holding the DB lock: deliveries and other
    # state changes keep working while the search runs.  Confirmation later
    # re-validates the picked list against current state.
    solution = solve(snapshot, base_ccy, quote_ccy)

    trial_id = _new_id("T")
    with db.locked(), db.txn() as conn:
        conn.execute(
            "INSERT INTO trials (trial_id, batch_id, status, base_ccy, quote_ccy,"
            " base_reduction, quote_reduction, contract_nos, created_at)"
            " VALUES (?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)",
            (
                trial_id, batch_id, base_ccy, quote_ccy,
                solution.base_reduction, solution.quote_reduction,
                json.dumps(list(solution.contract_nos)), db.utcnow(),
            ),
        )
        conn.executemany(
            "INSERT INTO trial_items (trial_id, contract_no) VALUES (?, ?)",
            [(trial_id, no) for no in solution.contract_nos],
        )
        row = conn.execute("SELECT * FROM trials WHERE trial_id = ?", (trial_id,)).fetchone()
        return _trial_view(row)


@app.get("/trials/{trial_id}", response_model=TrialOut, tags=["trials"])
def get_trial(trial_id: str):
    with db.locked():
        row = db.get_conn().execute("SELECT * FROM trials WHERE trial_id = ?", (trial_id,)).fetchone()
        if row is None:
            raise _err(404, "TRIAL_NOT_FOUND", f"trial {trial_id} does not exist")
        return _trial_view(row)


@app.post("/trials/{trial_id}/confirm", response_model=ReceiptOut, tags=["trials"])
def confirm_trial(trial_id: str):
    """Confirm a trial sheet: terminate every listed contract as one group.

    If any listed contract has been delivered or terminated since the trial,
    the whole sheet is rejected and nothing changes.  Re-confirming an already
    confirmed sheet returns its original receipt.
    """
    with db.locked():
        outcome: tuple[str, dict]
        with db.txn() as conn:
            trial = conn.execute("SELECT * FROM trials WHERE trial_id = ?", (trial_id,)).fetchone()
            if trial is None:
                raise _err(404, "TRIAL_NOT_FOUND", f"trial {trial_id} does not exist")

            if trial["status"] == "CONFIRMED":
                # Idempotent replay: hand back the original receipt.
                receipt = conn.execute(
                    "SELECT * FROM receipts WHERE trial_id = ?", (trial_id,)
                ).fetchone()
                outcome = ("receipt", _receipt_view(receipt))
            elif trial["status"] == "REJECTED":
                outcome = ("rejected", {
                    "code": "TRIAL_REJECTED",
                    "message": trial["reject_reason"],
                    "trial_id": trial_id,
                })
            else:
                items = conn.execute(
                    "SELECT contract_no FROM trial_items WHERE trial_id = ? ORDER BY contract_no",
                    (trial_id,),
                ).fetchall()
                stale = []
                for item in items:
                    state = conn.execute(
                        "SELECT state FROM contracts WHERE contract_no = ?", (item["contract_no"],)
                    ).fetchone()["state"]
                    if state != "ACTIVE":
                        stale.append({"contract_no": item["contract_no"], "state": state})
                if stale:
                    reason = (
                        "trial sheet rejected: "
                        + ", ".join(f"{s['contract_no']} is {s['state']}" for s in stale)
                    )
                    conn.execute(
                        "UPDATE trials SET status = 'REJECTED', reject_reason = ?, decided_at = ?"
                        " WHERE trial_id = ?",
                        (reason, db.utcnow(), trial_id),
                    )
                    outcome = ("rejected", {
                        "code": "TRIAL_STALE",
                        "message": reason,
                        "trial_id": trial_id,
                        "stale_contracts": stale,
                    })
                else:
                    now = db.utcnow()
                    conn.executemany(
                        "UPDATE contracts SET state = 'TERMINATED', updated_at = ?"
                        " WHERE contract_no = ?",
                        [(now, item["contract_no"]) for item in items],
                    )
                    receipt_id = _new_id("R")
                    conn.execute(
                        "INSERT INTO receipts (receipt_id, trial_id, batch_id, base_ccy, quote_ccy,"
                        " base_reduction, quote_reduction, contract_nos, terminated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            receipt_id, trial_id, trial["batch_id"],
                            trial["base_ccy"], trial["quote_ccy"],
                            trial["base_reduction"], trial["quote_reduction"],
                            trial["contract_nos"], now,
                        ),
                    )
                    conn.execute(
                        "UPDATE trials SET status = 'CONFIRMED', decided_at = ? WHERE trial_id = ?",
                        (now, trial_id),
                    )
                    receipt = conn.execute(
                        "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
                    ).fetchone()
                    outcome = ("receipt", _receipt_view(receipt))

    kind, payload = outcome
    if kind == "rejected":
        raise HTTPException(status_code=409, detail=payload)
    return payload


@app.get("/receipts/{receipt_id}", response_model=ReceiptOut, tags=["trials"])
def get_receipt(receipt_id: str):
    with db.locked():
        row = db.get_conn().execute(
            "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        if row is None:
            raise _err(404, "RECEIPT_NOT_FOUND", f"receipt {receipt_id} does not exist")
        return _receipt_view(row)


# --------------------------------------------------------------------------- #
# demo
# --------------------------------------------------------------------------- #

@app.post("/demo/seed", status_code=201, response_model=BatchOut, tags=["demo"])
def demo_seed():
    """Load a synthetic USD/CNY batch (9 contracts) for the /docs walkthrough."""
    with db.locked(), db.txn() as conn:
        batch_id = "B-DEMO-0001"
        suffix = 1
        while conn.execute("SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)).fetchone():
            suffix += 1
            batch_id = f"B-DEMO-{suffix:04d}"
        # contract numbers are globally unique: tag re-seeded batches
        contract_suffix = "" if suffix == 1 else f"-S{suffix}"
        insert_demo_batch(conn, batch_id, contract_suffix)
        row = _get_batch_or_404(conn, batch_id)
        return _batch_view(conn, row, with_contracts=True)
