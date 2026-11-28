"""Demo: one share transfer plus the trial/confirm walkthrough.

Run against a live server (default http://127.0.0.1:8000):

    python scripts/demo_transfer.py [base_url]

Freshly seeds a synthetic batch, transfers part of its first contract to a
third institution, then trials and confirms the remaining net-neutral group.
Exits non-zero if any step does not behave as documented.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
import uuid

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None, expect: int = 200):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, payload = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        status, payload = exc.code, json.loads(exc.read())
    if status != expect:
        raise SystemExit(f"{method} {path} -> {status} (wanted {expect}): {payload}")
    return payload


def show(title: str, payload) -> None:
    print(f"\n== {title}")
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:1600])


def main() -> None:
    batch = call("POST", "/demo/seed", expect=201)
    batch_id = batch["batch_id"]
    by_no = {c["contract_no"]: c for c in batch["contracts"]}
    run = uuid.uuid4().hex[:6].upper()
    # pick the first two cycle contracts of this freshly seeded batch
    first_no = batch["contracts"][0]["contract_no"]
    fourth_no = batch["contracts"][3]["contract_no"]
    transfer_no = f"XFER-{run}-01"
    show("seeded batch", {"batch_id": batch_id, "contracts": batch["contract_count"]})

    receipt = call("POST", "/transfers", {
        "transfer_no": transfer_no,
        "contract_no": first_no,
        "from_party": by_no[first_no]["party_a"],
        "to_party": "ZETA",
        "base_amount": 250_000,
    }, expect=201)
    show("transfer receipt", receipt)

    replay = call("POST", "/transfers", {
        "transfer_no": transfer_no,
        "contract_no": first_no,
        "from_party": by_no[first_no]["party_a"],
        "to_party": "ZETA",
        "base_amount": 250_000,
    }, expect=200)
    assert replay["transfer_id"] == receipt["transfer_id"], "replay must return the original"
    print("\nreplay of the same number/content returned the original receipt: OK")

    # a trial started now sees the amended residual and the new share
    trial = call("POST", f"/batches/{batch_id}/trials", expect=201)
    show("trial after transfer", trial)

    # a transfer that lands between trial and confirm invalidates the sheet
    call("POST", "/transfers", {
        "transfer_no": f"XFER-{run}-02",
        "contract_no": fourth_no,
        "from_party": by_no[fourth_no]["party_a"],
        "to_party": "ZETA",
        "base_amount": 100_000,
    }, expect=201)
    stale = call("POST", f"/trials/{trial['trial_id']}/confirm", expect=409)
    show("confirm rejected (terms changed after snapshot)", stale)

    # a fresh trial solves on the current terms and confirms atomically
    fresh = call("POST", f"/batches/{batch_id}/trials", expect=201)
    terminated = call("POST", f"/trials/{fresh['trial_id']}/confirm", expect=200)
    show("termination receipt", terminated)

    print("\nAll demo steps behaved as documented.")


if __name__ == "__main__":
    main()
