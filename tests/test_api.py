"""API end-to-end tests over the full workflow."""

from concurrent.futures import ThreadPoolExecutor

import pytest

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


def add_contracts(client, batch_id, contracts):
    for c in contracts:
        resp = client.post(f"/batches/{batch_id}/contracts", json=c)
        assert resp.status_code == 201, resp.text


def seed_demo_batch(client, batch_id="B-1"):
    make_batch(client, batch_id)
    add_contracts(client, batch_id, DEMO_CONTRACTS)


# --------------------------------------------------------------------------- #
# batch & contract validation
# --------------------------------------------------------------------------- #

def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_create_batch_and_duplicate(client):
    make_batch(client)
    resp = client.post("/batches", json={
        "batch_id": "B-1", "delivery_date": "2026-12-01",
        "ccy1": "USD", "ccy2": "CNY", "base_ccy": "USD",
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "BATCH_EXISTS"


def test_batch_validation(client):
    resp = client.post("/batches", json={
        "delivery_date": "2026-12-01", "ccy1": "USD", "ccy2": "USD", "base_ccy": "USD"})
    assert resp.status_code == 422
    resp = client.post("/batches", json={
        "delivery_date": "2026-12-01", "ccy1": "USD", "ccy2": "CNY", "base_ccy": "EUR"})
    assert resp.status_code == 422


def test_contract_validation(client):
    make_batch(client)
    base = {"contract_no": "X-1", "party_a": "A", "party_b": "B",
            "pay_ccy_a": "USD", "pay_amt_a": 1, "pay_ccy_b": "CNY", "pay_amt_b": 7}
    # amount must be a positive integer <= 1e12
    for bad in (0, -5, 10**12 + 1):
        resp = client.post("/batches/B-1/contracts", json={**base, "pay_amt_a": bad})
        assert resp.status_code == 422, bad
    # exactly 1e12 is allowed
    resp = client.post("/batches/B-1/contracts", json={**base, "pay_amt_a": 10**12})
    assert resp.status_code == 201
    # legs must match the batch pair
    resp = client.post("/batches/B-1/contracts", json={**base, "contract_no": "X-2", "pay_ccy_b": "EUR"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "LEG_CURRENCY_MISMATCH"
    # both legs in the same currency
    resp = client.post("/batches/B-1/contracts", json={**base, "contract_no": "X-3", "pay_ccy_b": "USD"})
    assert resp.status_code == 422
    # same institution on both sides
    resp = client.post("/batches/B-1/contracts", json={**base, "contract_no": "X-4", "party_b": "A"})
    assert resp.status_code == 422
    # duplicate contract number
    resp = client.post("/batches/B-1/contracts", json=base)
    assert resp.status_code == 409
    # unknown batch
    resp = client.post("/batches/NOPE/contracts", json={**base, "contract_no": "X-5"})
    assert resp.status_code == 404


def test_batch_capped_at_28(client):
    make_batch(client)
    for i in range(28):
        resp = client.post("/batches/B-1/contracts", json={
            "contract_no": f"C{i:02d}", "party_a": "A", "party_b": "B",
            "pay_ccy_a": "USD", "pay_amt_a": 1, "pay_ccy_b": "CNY", "pay_amt_b": 7})
        assert resp.status_code == 201
    resp = client.post("/batches/B-1/contracts", json={
        "contract_no": "C28", "party_a": "A", "party_b": "B",
        "pay_ccy_a": "USD", "pay_amt_a": 1, "pay_ccy_b": "CNY", "pay_amt_b": 7})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "BATCH_FULL"


# --------------------------------------------------------------------------- #
# trial
# --------------------------------------------------------------------------- #

def test_trial_picks_optimal_group(client):
    seed_demo_batch(client)
    resp = client.post("/batches/B-1/trials")
    assert resp.status_code == 201, resp.text
    trial = resp.json()
    assert trial["status"] == "PENDING"
    assert trial["contract_nos"] == EXPECTED_PICK
    assert trial["base_ccy"] == "USD" and trial["quote_ccy"] == "CNY"
    assert trial["base_reduction"] == 6_250_000
    assert trial["quote_reduction"] == 44_375_000


def test_trial_empty_when_nothing_terminable(client):
    make_batch(client)
    add_contracts(client, "B-1", [DEMO_CONTRACTS[0], DEMO_CONTRACTS[5]])  # no cycle
    resp = client.post("/batches/B-1/trials")
    assert resp.status_code == 201
    trial = resp.json()
    assert trial["contract_nos"] == []
    assert trial["base_reduction"] == 0 and trial["quote_reduction"] == 0


def test_trial_skips_delivered_and_terminated(client):
    seed_demo_batch(client)
    client.post("/contracts/FXD-0004/deliver")
    resp = client.post("/batches/B-1/trials")
    trial = resp.json()
    # FXD-0004 delivered -> its offset FXD-0005 can no longer net out either
    assert trial["contract_nos"] == ["FXD-0001", "FXD-0002", "FXD-0003",
                                     "FXD-0007", "FXD-0008", "FXD-0009"]
    assert trial["base_reduction"] == 5_250_000


# --------------------------------------------------------------------------- #
# confirm / deliver semantics
# --------------------------------------------------------------------------- #

def test_confirm_terminates_group_and_replay_returns_same_receipt(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()

    receipt = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert receipt.status_code == 200, receipt.text
    receipt = receipt.json()
    assert receipt["status"] == "TERMINATED"
    assert receipt["contract_nos"] == EXPECTED_PICK
    assert receipt["base_reduction"] == 6_250_000
    assert receipt["quote_reduction"] == 44_375_000

    for no in EXPECTED_PICK:
        assert client.get(f"/contracts/{no}").json()["state"] == "TERMINATED"
    assert client.get("/contracts/FXD-0006").json()["state"] == "ACTIVE"

    # re-confirming replays the original receipt
    again = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert again.status_code == 200
    assert again.json()["receipt_id"] == receipt["receipt_id"]
    assert again.json() == receipt

    # receipt is retrievable and the trial shows as confirmed
    assert client.get(f"/receipts/{receipt['receipt_id']}").json() == receipt
    assert client.get(f"/trials/{trial['trial_id']}").json()["status"] == "CONFIRMED"


def test_terminated_contract_cannot_be_delivered(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()
    client.post(f"/trials/{trial['trial_id']}/confirm")
    resp = client.post("/contracts/FXD-0001/deliver")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CONTRACT_TERMINATED"


def test_confirm_rejected_when_listed_contract_delivered(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()
    # a delivery lands after the trial snapshot, inside the picked list
    client.post("/contracts/FXD-0002/deliver")

    resp = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "TRIAL_STALE"
    assert detail["stale_contracts"] == [{"contract_no": "FXD-0002", "state": "DELIVERED"}]

    # whole sheet rejected: nothing was terminated
    for c in DEMO_CONTRACTS:
        state = client.get(f"/contracts/{c['contract_no']}").json()["state"]
        expected = "DELIVERED" if c["contract_no"] == "FXD-0002" else "ACTIVE"
        assert state == expected

    # the rejection sticks
    resp = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "TRIAL_REJECTED"


def test_confirm_rejected_when_listed_contract_terminated_elsewhere(client):
    seed_demo_batch(client)
    trial1 = client.post("/batches/B-1/trials").json()
    trial2 = client.post("/batches/B-1/trials").json()  # same pick
    client.post(f"/trials/{trial1['trial_id']}/confirm")
    resp = client.post(f"/trials/{trial2['trial_id']}/confirm")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "TRIAL_STALE"


def test_changes_outside_the_list_do_not_block_confirm(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()
    # FXD-0006 is not in the picked list: delivering it must not matter
    client.post("/contracts/FXD-0006/deliver")
    resp = client.post(f"/trials/{trial['trial_id']}/confirm")
    assert resp.status_code == 200
    assert resp.json()["contract_nos"] == EXPECTED_PICK


def test_deliver_unknown_and_double_delivery(client):
    seed_demo_batch(client)
    assert client.post("/contracts/NOPE/deliver").status_code == 404
    assert client.post("/contracts/FXD-0006/deliver").status_code == 200
    resp = client.post("/contracts/FXD-0006/deliver")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CONTRACT_ALREADY_DELIVERED"


def test_concurrent_deliveries_only_one_wins(client):
    seed_demo_batch(client)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: client.post("/contracts/FXD-0006/deliver"), range(16)))
    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 1
    assert codes.count(409) == 15
    assert client.get("/contracts/FXD-0006").json()["state"] == "DELIVERED"


def test_trial_after_termination_excludes_terminated(client):
    seed_demo_batch(client)
    trial = client.post("/batches/B-1/trials").json()
    client.post(f"/trials/{trial['trial_id']}/confirm")
    follow_up = client.post("/batches/B-1/trials").json()
    assert follow_up["contract_nos"] == []  # only unmatched FXD-0006 remains


def test_unknown_ids(client):
    assert client.get("/batches/NOPE").status_code == 404
    assert client.get("/contracts/NOPE").status_code == 404
    assert client.get("/trials/NOPE").status_code == 404
    assert client.get("/receipts/NOPE").status_code == 404
    assert client.post("/trials/NOPE/confirm").status_code == 404
    assert client.post("/batches/NOPE/trials").status_code == 404


# --------------------------------------------------------------------------- #
# demo seed endpoint
# --------------------------------------------------------------------------- #

def test_demo_seed_endpoint(client):
    resp = client.post("/demo/seed")
    assert resp.status_code == 201, resp.text
    batch = resp.json()
    assert batch["contract_count"] == 9
    trial = client.post(f"/batches/{batch['batch_id']}/trials").json()
    assert trial["contract_nos"] == EXPECTED_PICK
    assert trial["base_reduction"] == 6_250_000
    # seeding again creates a fresh batch instead of failing
    resp2 = client.post("/demo/seed")
    assert resp2.status_code == 201
    assert resp2.json()["batch_id"] != batch["batch_id"]
