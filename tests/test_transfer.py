"""Share-transfer API: novating part of an original forward to a third party.

Covers sibling creation under the original number, cumulative floor proration,
replay/conflict idempotency, eligibility rules, batch cap, rollback on failure,
and trial/confirmation interaction (terms snapshot + stale detection).
"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.transfer import TransferAmountError, transfer_amounts

DEMO_CONTRACTS = [
    {"contract_no": "FXD-0001", "party_a": "ALPHA", "pay_ccy_a": "USD", "pay_amt_a": 1_000_000,
     "party_b": "BETA", "pay_ccy_b": "CNY", "pay_amt_b": 7_100_000},
    {"contract_no": "FXD-0002", "party_a": "BETA", "pay_ccy_a": "USD", "pay_amt_a": 1_000_000,
     "party_b": "GAMMA", "pay_ccy_b": "CNY", "pay_amt_b": 7_100_000},
    {"contract_no": "FXD-0003", "party_a": "GAMMA", "pay_ccy_a": "USD", "pay_amt_a": 1_000_000,
     "party_b": "ALPHA", "pay_ccy_b": "CNY", "pay_amt_b": 7_100_000},
    {"contract_no": "FXD-0004", "party_a": "ALPHA", "pay_ccy_a": "USD", "pay_amt_a": 500_000,
     "party_b": "DELTA", "pay_ccy_b": "CNY", "pay_amt_b": 3_550_000},
    {"contract_no": "FXD-0005", "party_a": "DELTA", "pay_ccy_a": "USD", "pay_amt_a": 500_000,
     "party_b": "ALPHA", "pay_ccy_b": "CNY", "pay_amt_b": 3_550_000},
    {"contract_no": "FXD-0006", "party_a": "EPSILON", "pay_ccy_a": "USD", "pay_amt_a": 2_000_000,
     "party_b": "BETA", "pay_ccy_b": "CNY", "pay_amt_b": 14_200_000},
    {"contract_no": "FXD-0007", "party_a": "GAMMA", "pay_ccy_a": "USD", "pay_amt_a": 750_000,
     "party_b": "DELTA", "pay_ccy_b": "CNY", "pay_amt_b": 5_325_000},
    {"contract_no": "FXD-0008", "party_a": "DELTA", "pay_ccy_a": "USD", "pay_amt_a": 750_000,
     "party_b": "BETA", "pay_ccy_b": "CNY", "pay_amt_b": 5_325_000},
    {"contract_no": "FXD-0009", "party_a": "BETA", "pay_ccy_a": "USD", "pay_amt_a": 750_000,
     "party_b": "GAMMA", "pay_ccy_b": "CNY", "pay_amt_b": 5_325_000},
]

EXPECTED_PICK = [f"FXD-000{i}" for i in (1, 2, 3, 4, 5, 7, 8, 9)]


def make_batch(client, batch_id="B-1", ccy1="USD", ccy2="CNY", base="USD"):
    resp = client.post("/batches", json={
        "batch_id": batch_id, "delivery_date": "2026-12-01",
        "ccy1": ccy1, "ccy2": ccy2, "base_ccy": base,
    })
    assert resp.status_code == 201, resp.text
    return batch_id


def seed_demo_batch(client, batch_id="B-1"):
    make_batch(client, batch_id)
    for c in DEMO_CONTRACTS:
        assert client.post(f"/batches/{batch_id}/contracts", json=c).status_code == 201


def transfer_body(**overrides):
    body = {
        "transfer_no": "XFER-0001",
        "contract_no": "FXD-0001",
        "from_party": "ALPHA",
        "to_party": "ZETA",
        "base_amount": 250_000,
    }
    body.update(overrides)
    return body


# --------------------------------------------------------------------------- #
# pure proration arithmetic
# --------------------------------------------------------------------------- #

def test_transfer_amounts_uses_cumulative_floor():
    # 1,000,000 USD / 7,100,000 CNY ratio.
    assert transfer_amounts(1_000_000, 7_100_000, 0, 0, 250_000) == (250_000, 1_775_000)
    # second slice is computed from the cumulative total, not per-slice rounding
    assert transfer_amounts(1_000_000, 7_100_000, 250_000, 1_775_000, 250_000) == (
        250_000, 1_775_000)
    # ratio that does not divide evenly: 10 USD / 7 CNY
    assert transfer_amounts(10, 7, 0, 0, 3) == (3, 2)          # floor(21/10)
    assert transfer_amounts(10, 7, 3, 2, 3) == (3, 2)          # floor(42/10)-2
    assert transfer_amounts(10, 7, 6, 4, 3) == (3, 2)          # floor(63/10)-4
    # a slice whose prorated quote leg floors to zero is refused
    with pytest.raises(TransferAmountError) as exc:
        transfer_amounts(30, 10, 0, 0, 1)                      # floor(10/30) = 0
    assert exc.value.code == "TRANSFER_LEG_NOT_POSITIVE"


def test_transfer_amounts_rejects_non_positive_legs():
    with pytest.raises(TransferAmountError) as exc:
        transfer_amounts(3, 1, 0, 0, 1)  # floor(1/3) = 0 quote share
    assert exc.value.code == "TRANSFER_LEG_NOT_POSITIVE"

    with pytest.raises(TransferAmountError) as exc:
        transfer_amounts(100, 700, 0, 0, 100)  # residual base leg would be zero
    assert exc.value.code == "TRANSFER_EXCEEDS_CONTRACT"

    with pytest.raises(TransferAmountError) as exc:
        transfer_amounts(100, 700, 90, 630, 10)  # residual quote would be zero
    assert exc.value.code == "TRANSFER_EXCEEDS_CONTRACT"

    with pytest.raises(TransferAmountError) as exc:
        transfer_amounts(100, 700, 0, 0, 0)
    assert exc.value.code == "TRANSFER_AMOUNT_INVALID"


# --------------------------------------------------------------------------- #
# happy path
# --------------------------------------------------------------------------- #

def test_transfer_creates_sibling_and_reduces_residual(client):
    seed_demo_batch(client)
    resp = client.post("/transfers", json=transfer_body())
    assert resp.status_code == 201, resp.text
    receipt = resp.json()
    assert receipt["transfer_no"] == "XFER-0001"
    assert receipt["contract_no"] == "FXD-0001"
    assert receipt["from_party"] == "ALPHA" and receipt["to_party"] == "ZETA"
    assert receipt["base_ccy"] == "USD" and receipt["quote_ccy"] == "CNY"
    assert receipt["base_amount"] == 250_000
    assert receipt["quote_amount"] == 1_775_000

    new, residual = receipt["contracts"]
    assert new["contract_no"] == "FXD-0001-T01"
    assert (new["base_amount"], new["quote_amount"]) == (250_000, 1_775_000)
    assert residual["contract_no"] == "FXD-0001"
    assert (residual["base_amount"], residual["quote_amount"]) == (750_000, 5_325_000)

    # residual keeps the original number
    orig = client.get("/contracts/FXD-0001").json()
    assert orig["state"] == "ACTIVE" and orig["created_by_transfer"] is None
    assert orig["legs"] == [
        {"party": "ALPHA", "currency": "USD", "amount": 750_000},
        {"party": "BETA", "currency": "CNY", "amount": 5_325_000},
    ]
    # new contract carries the transferee in place of the transferor
    child = client.get("/contracts/FXD-0001-T01").json()
    assert child["created_by_transfer"] == "FXD-0001"
    assert child["legs"] == [
        {"party": "ZETA", "currency": "USD", "amount": 250_000},
        {"party": "BETA", "currency": "CNY", "amount": 1_775_000},
    ]
    # receipt is retrievable by transfer number
    assert client.get("/transfers/XFER-0001").json() == receipt


def test_transfer_can_repeat_on_the_residual(client):
    seed_demo_batch(client)
    assert client.post("/transfers", json=transfer_body()).status_code == 201
    # transferor may be the other original party on the same original number
    resp = client.post("/transfers", json=transfer_body(
        transfer_no="XFER-0002", from_party="BETA", to_party="ETA", base_amount=100_000))
    assert resp.status_code == 201, resp.text
    receipt = resp.json()
    assert receipt["quote_amount"] == 710_000
    assert receipt["contracts"][0]["contract_no"] == "FXD-0001-T02"
    assert receipt["contracts"][1]["base_amount"] == 650_000
    assert receipt["contracts"][1]["quote_amount"] == 4_615_000

    # cumulative rounding matches the original initial ratio exactly:
    # 250,000 + 100,000 = 350,000 USD -> 2,485,000 CNY of 7,100,000
    assert 250_000 + 100_000 == 350_000
    assert 1_775_000 + 710_000 == 2_485_000 == 350_000 * 7_100_000 // 1_000_000
    orig = client.get("/contracts/FXD-0001").json()
    assert orig["legs"][0]["amount"] == 650_000
    assert orig["legs"][1]["amount"] == 4_615_000


def test_transfer_in_quote_base_batch(client):
    """Base currency can be the second leg of the batch pair."""
    make_batch(client, ccy1="USD", ccy2="CNY", base="CNY")
    contract = {"contract_no": "C-1", "party_a": "ALPHA", "pay_ccy_a": "USD",
                "pay_amt_a": 1_000_000, "party_b": "BETA", "pay_ccy_b": "CNY",
                "pay_amt_b": 7_100_000}
    assert client.post("/batches/B-1/contracts", json=contract).status_code == 201
    receipt = client.post("/transfers", json=transfer_body(
        contract_no="C-1", base_amount=1_775_000, to_party="ZETA")).json()
    assert (receipt["base_ccy"], receipt["quote_ccy"]) == ("CNY", "USD")
    assert receipt["base_amount"] == 1_775_000
    assert receipt["quote_amount"] == 250_000
    child = client.get("/contracts/C-1-T01").json()
    assert child["legs"] == [
        {"party": "ZETA", "currency": "USD", "amount": 250_000},
        {"party": "BETA", "currency": "CNY", "amount": 1_775_000},
    ]


def test_transfer_transferee_may_be_second_party(client):
    seed_demo_batch(client)
    receipt = client.post("/transfers", json=transfer_body(
        from_party="BETA", to_party="ZETA")).json()
    child = client.get("/contracts/FXD-0001-T01").json()
    assert child["legs"] == [
        {"party": "ALPHA", "currency": "USD", "amount": 250_000},
        {"party": "ZETA", "currency": "CNY", "amount": 1_775_000},
    ]
    assert receipt["contracts"][1]["base_amount"] == 750_000


# --------------------------------------------------------------------------- #
# idempotency and validation
# --------------------------------------------------------------------------- #

def test_same_number_same_content_replays_receipt(client):
    seed_demo_batch(client)
    first = client.post("/transfers", json=transfer_body())
    assert first.status_code == 201
    again = client.post("/transfers", json=transfer_body())
    assert again.status_code == 200  # replay, not a new creation
    assert again.json() == first.json()
    # no second contract was created
    batch = client.get("/batches/B-1").json()
    assert batch["contract_count"] == 10


def test_same_number_different_content_is_rejected(client):
    seed_demo_batch(client)
    assert client.post("/transfers", json=transfer_body()).status_code == 201
    resp = client.post("/transfers", json=transfer_body(base_amount=250_001))
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "TRANSFER_NO_CONFLICT"
    # balances untouched
    assert client.get("/contracts/FXD-0001").json()["legs"][0]["amount"] == 750_000


def test_transfer_eligibility_rules(client):
    seed_demo_batch(client)
    # unknown original
    resp = client.post("/transfers", json=transfer_body(contract_no="NOPE"))
    assert resp.status_code == 404
    # transferor not a party
    resp = client.post("/transfers", json=transfer_body(from_party="GAMMA"))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "TRANSFER_PARTY_NOT_ON_CONTRACT"
    # transferee already a party
    resp = client.post("/transfers", json=transfer_body(to_party="BETA"))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "TRANSFER_TO_CONTRACT_PARTY"
    # same institution on both sides is a schema violation
    assert client.post("/transfers", json=transfer_body(to_party="ALPHA")).status_code == 422
    # zero / too large base amount
    assert client.post("/transfers", json=transfer_body(base_amount=0)).status_code == 422
    # transfer-created contracts are not "original recordings"
    assert client.post("/transfers", json=transfer_body()).status_code == 201
    resp = client.post("/transfers", json=transfer_body(
        transfer_no="XFER-0002", contract_no="FXD-0001-T01",
        from_party="ZETA", to_party="THETA", base_amount=1))
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "TRANSFER_CONTRACT_NOT_ORIGINAL"


def test_transfer_rejected_after_delivery_or_termination(client):
    seed_demo_batch(client)
    client.post("/contracts/FXD-0001/deliver")
    resp = client.post("/transfers", json=transfer_body())
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CONTRACT_NOT_ACTIVE"

    trial = client.post("/batches/B-1/trials").json()
    assert client.post(f"/trials/{trial['trial_id']}/confirm").status_code == 200
    resp = client.post("/transfers", json=transfer_body(
        contract_no="FXD-0007", from_party="GAMMA", transfer_no="XFER-0002"))
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CONTRACT_TERMINATED"


def test_transfer_failure_leaves_books_unchanged(client):
    seed_demo_batch(client)
    before = client.get("/batches/B-1").json()

    resp = client.post("/transfers", json=transfer_body(base_amount=1_000_000))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "TRANSFER_EXCEEDS_CONTRACT"

    after = client.get("/batches/B-1").json()
    assert after == before
    assert client.get("/transfers/XFER-0001").status_code == 404


def test_transfer_respects_batch_limit(client):
    make_batch(client)
    for i in range(28):
        resp = client.post("/batches/B-1/contracts", json={
            "contract_no": f"C{i:02d}", "party_a": "A", "party_b": "B",
            "pay_ccy_a": "USD", "pay_amt_a": 10, "pay_ccy_b": "CNY", "pay_amt_b": 70})
        assert resp.status_code == 201
    resp = client.post("/transfers", json=transfer_body(
        contract_no="C00", from_party="A", to_party="Z", base_amount=1))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "BATCH_FULL"
    assert client.get("/contracts/C00").json()["legs"][0]["amount"] == 10


# --------------------------------------------------------------------------- #
# trials and confirmation
# --------------------------------------------------------------------------- #

def test_trial_uses_current_terms_after_transfer(client):
    seed_demo_batch(client)
    client.post("/transfers", json=transfer_body())  # FXD-0001 split to ZETA
    trial = client.post("/batches/B-1/trials").json()
    # the ALPHA->BETA cycle is broken: ZETA appears only once
    assert "FXD-0001" not in trial["contract_nos"]
    assert "FXD-0001-T01" not in trial["contract_nos"]
    assert trial["base_reduction"] == 3_250_000


def test_confirm_rejected_when_listed_contract_amended_by_transfer(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()
    assert trial["contract_nos"] == EXPECTED_PICK

    # a transfer lands after the trial snapshot, inside the picked list
    resp = client.post("/transfers", json=transfer_body())
    assert resp.status_code == 201

    resp = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "TRIAL_STALE"
    assert detail["stale_contracts"] == [
        {"contract_no": "FXD-0001", "state": "AMENDED"}]

    # whole sheet rejected: nothing terminated, the transfer stays booked
    for c in DEMO_CONTRACTS:
        assert client.get(f"/contracts/{c['contract_no']}").json()["state"] == "ACTIVE"
    assert client.get("/contracts/FXD-0001-T01").json()["state"] == "ACTIVE"
    assert client.get("/transfers/XFER-0001").status_code == 200
    # the rejection sticks
    assert client.post(f"/trials/{trial['trial_id']}/confirm").json()["detail"]["code"] == "TRIAL_REJECTED"


def test_transfer_during_solve_is_booked_and_confirm_rejects(client, monkeypatch):
    """A transfer that lands while the solver is running must be recorded and
    must invalidate the trial sheet at confirmation."""
    import app.main as main_module

    seed_demo_batch(client)
    real_solve = main_module.solve

    def solve_then_transfer(*args, **kwargs):
        resp = client.post("/transfers", json=transfer_body())
        assert resp.status_code == 201, resp.text
        return real_solve(*args, **kwargs)

    monkeypatch.setattr(main_module, "solve", solve_then_transfer)
    trial = client.post("/batches/B-1/trials")
    assert trial.status_code == 201, trial.text
    trial = trial.json()
    assert trial["contract_nos"] == EXPECTED_PICK  # solved on the pre-transfer snapshot

    resp = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "TRIAL_STALE"
    assert resp.json()["detail"]["stale_contracts"] == [
        {"contract_no": "FXD-0001", "state": "AMENDED"}]
    # the transfer receipt survives the rejection
    assert client.get("/transfers/XFER-0001").status_code == 200


def test_concurrent_same_transfer_no_books_once(client):
    seed_demo_batch(client)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: client.post("/transfers", json=transfer_body()), range(16)))
    codes = sorted(r.status_code for r in results)
    assert codes.count(201) == 1
    assert codes.count(200) == 15
    ids = {r.json()["transfer_id"] for r in results}
    assert len(ids) == 1
    # exactly one child contract, residual reduced once
    batch = client.get("/batches/B-1").json()
    assert batch["contract_count"] == 10
    assert client.get("/contracts/FXD-0001").json()["legs"][0]["amount"] == 750_000


def test_concurrent_distinct_transfers_serialise_on_residual(client):
    seed_demo_batch(client)
    bodies = [transfer_body(transfer_no=f"XFER-{i}", base_amount=100_000) for i in range(8)]

    def post(body):
        return client.post("/transfers", json=body)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(post, bodies))
    assert all(r.status_code == 201 for r in results), [r.text for r in results]
    # 8 x 100,000 out of 1,000,000 leaves 200,000
    assert client.get("/contracts/FXD-0001").json()["legs"][0]["amount"] == 200_000
    assert client.get("/contracts/FXD-0001").json()["legs"][1]["amount"] == 1_420_000
    # numbering is stable and gap-free
    for i in range(1, 9):
        assert client.get(f"/contracts/FXD-0001-T{i:02d}").status_code == 200


def test_transfer_outside_the_list_does_not_block_confirm(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()
    # FXD-0006 is not in the picked list
    resp = client.post("/transfers", json=transfer_body(
        contract_no="FXD-0006", from_party="EPSILON", to_party="ZETA", base_amount=100_000))
    assert resp.status_code == 201, resp.text
    resp = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert resp.status_code == 200
    assert resp.json()["contract_nos"] == EXPECTED_PICK
    # termination receipt of the trial and transfer receipt coexist
    assert client.get("/transfers/XFER-0001").status_code == 200


def test_transfer_contract_participates_in_later_trials(client):
    # A dedicated pair so the split children become a self-contained cycle.
    make_batch(client)
    for c in (
        {"contract_no": "S-1", "party_a": "ALPHA", "party_b": "BETA",
         "pay_ccy_a": "USD", "pay_amt_a": 100, "pay_ccy_b": "CNY", "pay_amt_b": 700},
        {"contract_no": "S-2", "party_a": "BETA", "party_b": "ALPHA",
         "pay_ccy_a": "USD", "pay_amt_a": 100, "pay_ccy_b": "CNY", "pay_amt_b": 700},
    ):
        assert client.post("/batches/B-1/contracts", json=c).status_code == 201

    # Move BETA's received USD leg of S-1 and its paying USD leg of S-2 to
    # ZETA: both children are A<->Z contracts that offset each other exactly.
    resp = client.post("/transfers", json={
        "transfer_no": "XFER-0001", "contract_no": "S-1",
        "from_party": "BETA", "to_party": "ZETA", "base_amount": 50})
    assert resp.status_code == 201, resp.text
    resp = client.post("/transfers", json={
        "transfer_no": "XFER-0002", "contract_no": "S-2",
        "from_party": "BETA", "to_party": "ZETA", "base_amount": 50})
    assert resp.status_code == 201, resp.text
    child1 = client.get("/contracts/S-1-T01").json()
    child2 = client.get("/contracts/S-2-T01").json()
    assert child1["legs"] == [
        {"party": "ALPHA", "currency": "USD", "amount": 50},
        {"party": "ZETA", "currency": "CNY", "amount": 350},
    ]
    assert child2["legs"] == [
        {"party": "ZETA", "currency": "USD", "amount": 50},
        {"party": "ALPHA", "currency": "CNY", "amount": 350},
    ]

    trial = client.post("/batches/B-1/trials").json()
    assert set(trial["contract_nos"]) == {"S-1", "S-2", "S-1-T01", "S-2-T01"}
    assert trial["base_reduction"] == 200
    assert trial["quote_reduction"] == 1400
    assert client.post(f"/trials/{trial['trial_id']}/confirm").status_code == 200
    for no in ("S-1", "S-2", "S-1-T01", "S-2-T01"):
        assert client.get(f"/contracts/{no}").json()["state"] == "TERMINATED"


# --------------------------------------------------------------------------- #
# legacy database compatibility
# --------------------------------------------------------------------------- #

LEGACY_SCHEMA = """
CREATE TABLE batches (
    batch_id TEXT PRIMARY KEY, delivery_date TEXT NOT NULL,
    ccy1 TEXT NOT NULL, ccy2 TEXT NOT NULL, base_ccy TEXT NOT NULL,
    created_at TEXT NOT NULL);
CREATE TABLE contracts (
    contract_no TEXT PRIMARY KEY, batch_id TEXT NOT NULL,
    party_a TEXT NOT NULL, party_b TEXT NOT NULL,
    pay_ccy_a TEXT NOT NULL, pay_amt_a INTEGER NOT NULL,
    pay_ccy_b TEXT NOT NULL, pay_amt_b INTEGER NOT NULL,
    state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE trials (
    trial_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, status TEXT NOT NULL,
    base_ccy TEXT NOT NULL, quote_ccy TEXT NOT NULL,
    base_reduction INTEGER NOT NULL, quote_reduction INTEGER NOT NULL,
    contract_nos TEXT NOT NULL, reject_reason TEXT,
    created_at TEXT NOT NULL, decided_at TEXT);
CREATE TABLE trial_items (
    trial_id TEXT NOT NULL, contract_no TEXT NOT NULL,
    PRIMARY KEY (trial_id, contract_no));
CREATE TABLE receipts (
    receipt_id TEXT PRIMARY KEY, trial_id TEXT NOT NULL UNIQUE,
    batch_id TEXT NOT NULL, base_ccy TEXT NOT NULL, quote_ccy TEXT NOT NULL,
    base_reduction INTEGER NOT NULL, quote_reduction INTEGER NOT NULL,
    contract_nos TEXT NOT NULL, terminated_at TEXT NOT NULL);
INSERT INTO batches VALUES ('B-OLD', '2026-12-01', 'USD', 'CNY', 'USD', 'now');
INSERT INTO contracts VALUES ('OLD-1', 'B-OLD', 'A', 'B', 'USD', 100, 'CNY', 700,
                              'ACTIVE', 'now', 'now');
INSERT INTO contracts VALUES ('OLD-2', 'B-OLD', 'B', 'A', 'USD', 100, 'CNY', 700,
                              'ACTIVE', 'now', 'now');
INSERT INTO trials VALUES ('T-OLD', 'B-OLD', 'PENDING', 'USD', 'CNY', 200, 1400,
                           '["OLD-1","OLD-2"]', NULL, 'now', NULL);
INSERT INTO trial_items VALUES ('T-OLD', 'OLD-1');
INSERT INTO trial_items VALUES ('T-OLD', 'OLD-2');
"""


def test_legacy_database_is_migrated_and_still_usable(client, monkeypatch, tmp_path):
    legacy_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_path)
    conn.executescript(LEGACY_SCHEMA)
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(legacy_path))
    # Close the throwaway test connection and open the legacy file in place,
    # then run the additive migration (init_db) without deleting anything.
    if db._conn is not None:
        db._conn.close()
    db._conn = None
    db.init_db()

    try:
        with TestClient(app) as legacy_client:
            assert legacy_client.get("/batches/B-OLD").status_code == 200
            # the additive migration ran
            cols = {r["name"] for r in db.get_conn().execute("PRAGMA table_info(trial_items)")}
            assert "terms_hash" in cols
            cols = {r["name"] for r in db.get_conn().execute("PRAGMA table_info(contracts)")}
            assert "created_by_transfer" in cols
            # an old pending trial (no terms snapshot) still confirms on state alone
            resp = legacy_client.post("/trials/T-OLD/confirm")
            assert resp.status_code == 200, resp.text
            assert resp.json()["contract_nos"] == ["OLD-1", "OLD-2"]
            # transferred leg on an old batch: OLD-1/OLD-2 are now terminated, so
            # add a fresh contract and transfer part of it
            batch = legacy_client.post("/batches", json={
                "batch_id": "B-NEW", "delivery_date": "2026-12-02",
                "ccy1": "USD", "ccy2": "CNY", "base_ccy": "USD"}).json()
            assert batch["batch_id"] == "B-NEW"
            assert legacy_client.post("/batches/B-NEW/contracts", json={
                "contract_no": "NEW-1", "party_a": "A", "party_b": "B",
                "pay_ccy_a": "USD", "pay_amt_a": 100, "pay_ccy_b": "CNY",
                "pay_amt_b": 700}).status_code == 201
            resp = legacy_client.post("/transfers", json={
                "transfer_no": "XFER-OLD", "contract_no": "NEW-1",
                "from_party": "A", "to_party": "Z", "base_amount": 25})
            assert resp.status_code == 201, resp.text
            assert resp.json()["contracts"][1]["base_amount"] == 75
            assert legacy_client.get("/transfers/XFER-OLD").status_code == 200
            # the termination receipt issued from the legacy trial is still there
            legacy_receipt = db.get_conn().execute(
                "SELECT receipt_id FROM receipts WHERE trial_id = 'T-OLD'").fetchone()
            assert legacy_client.get(
                f"/receipts/{legacy_receipt['receipt_id']}").status_code == 200
    finally:
        # Drop the legacy connection so later tests reopen at the standard path.
        if db._conn is not None:
            db._conn.close()
        db._conn = None
