"""Canonical fingerprint of a contract's commercial terms.

Trials snapshot the terms of every contract they picked.  At confirmation the
fingerprint is recomputed from the current row; a different value means the
contract was amended (e.g. by a share transfer) after the trial snapshot, so
the whole trial sheet must be rejected.  State changes (delivered/terminated)
are checked separately.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


def contract_terms_hash(
    party_a: str,
    party_b: str,
    pay_ccy_a: str,
    pay_amt_a: int,
    pay_ccy_b: str,
    pay_amt_b: int,
) -> str:
    payload = [party_a, party_b, pay_ccy_a, int(pay_amt_a), pay_ccy_b, int(pay_amt_b)]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def row_terms_hash(row: Mapping[str, Any]) -> str:
    """Fingerprint a contract row (sqlite3.Row or dict)."""
    return contract_terms_hash(
        row["party_a"],
        row["party_b"],
        row["pay_ccy_a"],
        row["pay_amt_a"],
        row["pay_ccy_b"],
        row["pay_amt_b"],
    )
