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

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import RedirectResponse

from . import db
from .models import (
    BatchCreate,
    BatchOut,
    ContractCreate,
    ContractOut,
    LegOut,
    ReceiptOut,
    TransferCreate,
    TransferReceiptOut,
    TrialOut,
)
from .seed import insert_demo_batch, seed_if_empty
from .solver import MAX_BATCH_CONTRACTS, ContractLegs, solve
from .terms import row_terms_hash
from .transfer import TransferAmountError, transfer_amounts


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
        "created_by_transfer": row["created_by_transfer"],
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


def _transfer_view(row: sqlite3.Row) -> dict:
    return {
        "transfer_id": row["transfer_id"],
        "transfer_no": row["transfer_no"],
        "batch_id": row["batch_id"],
        "contract_no": row["contract_no"],
        "from_party": row["from_party"],
        "to_party": row["to_party"],
        "base_ccy": row["base_ccy"],
        "quote_ccy": row["quote_ccy"],
        "base_amount": row["base_amount"],
        "quote_amount": row["quote_amount"],
        "contracts": [
            {
                "contract_no": row["new_contract_no"],
                "base_ccy": row["base_ccy"],
                "base_amount": row["new_base_amount"],
                "quote_ccy": row["quote_ccy"],
                "quote_amount": row["new_quote_amount"],
            },
            {
                "contract_no": row["residual_contract_no"],
                "base_ccy": row["base_ccy"],
                "base_amount": row["residual_base_amount"],
                "quote_ccy": row["quote_ccy"],
                "quote_amount": row["residual_quote_amount"],
            },
        ],
        "created_at": row["created_at"],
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


# --------------------------------------------------------------------------- #
# share transfers
# --------------------------------------------------------------------------- #

@app.post(
    "/transfers",
    status_code=201,
    response_model=TransferReceiptOut,
    tags=["transfers"],
    responses={200: {"description": "Idempotent replay of an existing transfer"}},
)
def create_transfer(body: TransferCreate, response: Response):
    """Novate part of an original contract to a third institution.

    Only an originally recorded contract that is still ACTIVE (not delivered,
    not terminated) can be transferred, and it can be transferred repeatedly:
    each transfer splits off a new contract (under a generated number) for the
    receiving party and leaves a positive residual under the original number.

    The base-currency share is taken from the request; the other leg is
    derived from the original contract's initial two-currency ratio on a
    cumulative basis (floor division) minus what was already moved.

    Re-posting the same ``transfer_no`` with the same content replays the
    original receipt; reusing the number with different content is rejected.
    A failed validation leaves every balance unchanged.
    """
    request_hash = hashlib.sha256(
        json.dumps(
            [
                body.transfer_no, body.contract_no, body.from_party,
                body.to_party, body.base_amount,
            ],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    with db.locked(), db.txn() as conn:
        existing = conn.execute(
            "SELECT * FROM contract_transfers WHERE transfer_no = ?", (body.transfer_no,)
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise _err(
                    409,
                    "TRANSFER_NO_CONFLICT",
                    f"transfer {body.transfer_no} already exists with different content",
                )
            response.status_code = 200  # replay, not a fresh creation
            return _transfer_view(existing)

        contract = conn.execute(
            "SELECT * FROM contracts WHERE contract_no = ?", (body.contract_no,)
        ).fetchone()
        if contract is None:
            raise _err(404, "CONTRACT_NOT_FOUND", f"contract {body.contract_no} does not exist")
        if contract["created_by_transfer"] is not None:
            raise _err(
                409,
                "TRANSFER_CONTRACT_NOT_ORIGINAL",
                f"contract {body.contract_no} was created by a transfer and is not an"
                " original contract; transfer its original instead",
            )
        if contract["state"] == "TERMINATED":
            raise _err(
                409,
                "CONTRACT_TERMINATED",
                f"contract {body.contract_no} is terminated and cannot be transferred",
            )
        if contract["state"] != "ACTIVE":
            raise _err(
                409,
                "CONTRACT_NOT_ACTIVE",
                f"contract {body.contract_no} is {contract['state']} and cannot be transferred",
            )

        batch = _get_batch_or_404(conn, contract["batch_id"])
        base_ccy = batch["base_ccy"]
        quote_ccy = batch["ccy1"] if batch["ccy2"] == base_ccy else batch["ccy2"]

        from_party = body.from_party
        if from_party not in (contract["party_a"], contract["party_b"]):
            raise _err(
                400,
                "TRANSFER_PARTY_NOT_ON_CONTRACT",
                f"{from_party} is not a party to contract {body.contract_no}",
            )
        if body.to_party in (contract["party_a"], contract["party_b"]):
            raise _err(
                400,
                "TRANSFER_TO_CONTRACT_PARTY",
                f"{body.to_party} is already a party to contract {body.contract_no}",
            )

        # Reconstruct the original contract's initial legs from its current
        # residual plus every share already split off under this number.
        children = conn.execute(
            "SELECT * FROM contracts WHERE created_by_transfer = ?",
            (body.contract_no,),
        ).fetchall()

        def split_legs(row: sqlite3.Row) -> tuple[int, int]:
            if row["pay_ccy_a"] == base_ccy:
                return row["pay_amt_a"], row["pay_amt_b"]
            return row["pay_amt_b"], row["pay_amt_a"]

        orig_base, orig_quote = split_legs(contract)
        moved_base = moved_quote = 0
        for child in children:
            child_base, child_quote = split_legs(child)
            orig_base += child_base
            orig_quote += child_quote
            moved_base += child_base
            moved_quote += child_quote

        try:
            base_share, quote_share = transfer_amounts(
                orig_base, orig_quote, moved_base, moved_quote, body.base_amount
            )
        except TransferAmountError as exc:
            raise _err(400, exc.code, exc.message) from exc

        if conn.execute(
            "SELECT 1 FROM contracts WHERE contract_no = ?", (body.transfer_no,)
        ).fetchone():
            raise _err(
                409,
                "CONTRACT_EXISTS",
                f"contract {body.transfer_no} already exists",
            )

        count = conn.execute(
            "SELECT COUNT(*) AS c FROM contracts WHERE batch_id = ?", (batch["batch_id"],)
        ).fetchone()["c"]
        if count + 1 > MAX_BATCH_CONTRACTS:
            raise _err(
                400,
                "BATCH_FULL",
                f"a batch holds at most {MAX_BATCH_CONTRACTS} contracts;"
                " a transfer needs room for one more",
            )

        residual_base = orig_base - moved_base - base_share
        residual_quote = orig_quote - moved_quote - quote_share

        # New contract number: sequential per original, skipping taken numbers.
        sequence = len(children) + 1
        while True:
            new_contract_no = f"{body.contract_no}-T{sequence:02d}"
            if not conn.execute(
                "SELECT 1 FROM contracts WHERE contract_no = ?", (new_contract_no,)
            ).fetchone():
                break
            sequence += 1

        # Keep each contract's column orientation; the transferee replaces the
        # transferor on whichever party column the transferor occupied.
        new_party_a = body.to_party if contract["party_a"] == from_party else contract["party_a"]
        new_party_b = body.to_party if contract["party_b"] == from_party else contract["party_b"]
        if contract["pay_ccy_a"] == base_ccy:
            new_amt_a, new_amt_b = base_share, quote_share
            res_amt_a, res_amt_b = residual_base, residual_quote
        else:
            new_amt_a, new_amt_b = quote_share, base_share
            res_amt_a, res_amt_b = residual_quote, residual_base

        now = db.utcnow()
        transfer_id = _new_id("XF")
        conn.execute(
            "INSERT INTO contract_transfers (transfer_id, transfer_no, contract_no,"
            " batch_id, from_party, to_party, base_ccy, quote_ccy, base_amount, quote_amount,"
            " new_contract_no, residual_contract_no, new_base_amount, new_quote_amount,"
            " residual_base_amount, residual_quote_amount, request_hash, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                transfer_id, body.transfer_no, body.contract_no, batch["batch_id"],
                body.from_party, body.to_party, base_ccy, quote_ccy,
                base_share, quote_share, new_contract_no, body.contract_no,
                base_share, quote_share, residual_base, residual_quote,
                request_hash, now,
            ),
        )
        conn.execute(
            "INSERT INTO contracts (contract_no, batch_id, party_a, party_b,"
            " pay_ccy_a, pay_amt_a, pay_ccy_b, pay_amt_b, state, created_at, updated_at,"
            " created_by_transfer)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?)",
            (
                new_contract_no, batch["batch_id"], new_party_a, new_party_b,
                contract["pay_ccy_a"], new_amt_a, contract["pay_ccy_b"], new_amt_b,
                now, now, body.contract_no,
            ),
        )
        conn.execute(
            "UPDATE contracts SET pay_amt_a = ?, pay_amt_b = ?, updated_at = ?"
            " WHERE contract_no = ?",
            (res_amt_a, res_amt_b, now, body.contract_no),
        )
        row = conn.execute(
            "SELECT * FROM contract_transfers WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        return _transfer_view(row)


@app.get("/transfers/{transfer_no}", response_model=TransferReceiptOut, tags=["transfers"])
def get_transfer(transfer_no: str):
    with db.locked():
        row = db.get_conn().execute(
            "SELECT * FROM contract_transfers WHERE transfer_no = ?", (transfer_no,)
        ).fetchone()
        if row is None:
            raise _err(404, "TRANSFER_NOT_FOUND", f"transfer {transfer_no} does not exist")
        return _transfer_view(row)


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
        snapshot_terms = {r["contract_no"]: row_terms_hash(r) for r in rows}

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
            "INSERT INTO trial_items (trial_id, contract_no, terms_hash) VALUES (?, ?, ?)",
            [
                (trial_id, no, snapshot_terms[no])
                for no in solution.contract_nos
            ],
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
                    "SELECT contract_no, terms_hash FROM trial_items"
                    " WHERE trial_id = ? ORDER BY contract_no",
                    (trial_id,),
                ).fetchall()
                stale = []
                for item in items:
                    row = conn.execute(
                        "SELECT * FROM contracts WHERE contract_no = ?", (item["contract_no"],)
                    ).fetchone()
                    if row["state"] != "ACTIVE":
                        stale.append({"contract_no": item["contract_no"], "state": row["state"]})
                    elif item["terms_hash"] is not None and row_terms_hash(row) != item["terms_hash"]:
                        # Terms changed after the trial snapshot (e.g. a share
                        # transfer amended the contract): reject the whole sheet.
                        stale.append({"contract_no": item["contract_no"], "state": "AMENDED"})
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
