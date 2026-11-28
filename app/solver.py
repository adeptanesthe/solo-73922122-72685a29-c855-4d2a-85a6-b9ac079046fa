"""Termination-set optimizer for FX forward batches.

A group of contracts may be terminated off-market only if every institution's
net receivable in EACH currency of the pair is left unchanged, i.e. the
terminated contracts net to zero per institution per currency.  Among all
feasible groups we maximise the reduction of the gross delivery amount in the
batch base currency (the sum of the terminated base-currency legs).

A batch holds at most 28 contracts, so after pruning we run a
meet-in-the-middle search: 2 x 2^14 subset enumerations with hashed
net-position vectors.  The solver is pure/in-memory: it receives a snapshot
of contracts and never touches the database, so deliveries and other state
changes can proceed while it runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

MAX_BATCH_CONTRACTS = 28


@dataclass(frozen=True)
class ContractLegs:
    """One contract reduced to its two payment legs."""

    contract_no: str
    party_a: str
    party_b: str
    pay_ccy_a: str
    pay_amt_a: int
    pay_ccy_b: str
    pay_amt_b: int


@dataclass(frozen=True)
class TrialSolution:
    """Outcome of a trial run.

    ``contract_nos`` is sorted; reductions are totals in the smallest unit of
    each currency.  An empty ``contract_nos`` means no terminable group exists.
    """

    contract_nos: tuple[str, ...]
    base_reduction: int
    quote_reduction: int


def _enumerate_subsets(
    indices: Sequence[int],
    deltas: Sequence[tuple[int, ...]],
    weights: Sequence[int],
    dim: int,
) -> Iterable[tuple[tuple[int, ...], int, int, int]]:
    """Yield (net-position vector, weight, count, mask) for every subset.

    Gray-code walk: each step flips exactly one contract, so the running
    vector is updated incrementally without storing all 2^k vectors.
    """

    k = len(indices)
    cur = [0] * dim
    weight = 0
    count = 0
    yield tuple(cur), 0, 0, 0
    prev_gray = 0
    for step in range(1, 1 << k):
        gray = step ^ (step >> 1)
        diff = gray ^ prev_gray
        bit = diff.bit_length() - 1
        delta = deltas[indices[bit]]
        if gray & diff:  # contract enters the subset
            for j in range(dim):
                cur[j] += delta[j]
            weight += weights[indices[bit]]
            count += 1
        else:  # contract leaves the subset
            for j in range(dim):
                cur[j] -= delta[j]
            weight -= weights[indices[bit]]
            count -= 1
        prev_gray = gray
        yield tuple(cur), weight, count, gray


def solve(
    contracts: Sequence[ContractLegs],
    base_ccy: str,
    quote_ccy: str,
) -> TrialSolution:
    """Pick the feasible group with the largest base-currency gross reduction.

    Feasible = every institution's net (paid minus received) over the group is
    zero in both currencies.  Deterministic: ties are broken by fewer
    contracts, then by lowest subset masks over contract-no-sorted input.
    """

    contracts = sorted(contracts, key=lambda c: c.contract_no)
    if not contracts:
        return TrialSolution((), 0, 0)
    if len(contracts) > MAX_BATCH_CONTRACTS:
        raise ValueError(f"a batch holds at most {MAX_BATCH_CONTRACTS} contracts")

    institutions = sorted({c.party_a for c in contracts} | {c.party_b for c in contracts})
    inst_idx = {name: i for i, name in enumerate(institutions)}
    dim = 2 * len(institutions)  # per institution: [base slot, quote slot]

    deltas: list[tuple[int, ...]] = []
    base_weight: list[int] = []
    quote_leg: list[int] = []
    parties: list[tuple[int, int]] = []
    for c in contracts:
        if {c.pay_ccy_a, c.pay_ccy_b} != {base_ccy, quote_ccy}:
            raise ValueError(f"contract {c.contract_no} legs do not match the pair")
        vec = [0] * dim
        ia, ib = inst_idx[c.party_a], inst_idx[c.party_b]
        # delta = paid minus received, per institution per currency.
        if c.pay_ccy_a == base_ccy:
            a_base, a_quote = c.pay_amt_a, -c.pay_amt_b
            base_amt, quote_amt = c.pay_amt_a, c.pay_amt_b
        else:
            a_base, a_quote = -c.pay_amt_b, c.pay_amt_a
            base_amt, quote_amt = c.pay_amt_b, c.pay_amt_a
        vec[2 * ia] += a_base
        vec[2 * ia + 1] += a_quote
        vec[2 * ib] -= a_base
        vec[2 * ib + 1] -= a_quote
        deltas.append(tuple(vec))
        base_weight.append(base_amt)
        quote_leg.append(quote_amt)
        parties.append((ia, ib))

    # Prune: an institution present in fewer than two surviving contracts can
    # never net to zero, so those contracts are unusable.  Repeat to fixpoint.
    alive: set[int] = set(range(len(contracts)))
    while True:
        degree: dict[int, int] = {}
        for i in alive:
            for p in parties[i]:
                degree[p] = degree.get(p, 0) + 1
        dead = {i for i in alive if degree[parties[i][0]] < 2 or degree[parties[i][1]] < 2}
        if not dead:
            break
        alive -= dead
    if not alive:
        return TrialSolution((), 0, 0)

    idx = sorted(alive)
    n = len(idx)
    n1 = n // 2
    first, second = idx[:n1], idx[n1:]

    # Half 1: best (weight, count, mask) per reachable net-position vector.
    table: dict[tuple[int, ...], tuple[int, int, int]] = {}
    for vec, w, c, mask in _enumerate_subsets(first, deltas, base_weight, dim):
        cur = table.get(vec)
        if cur is None or (w, -c, -mask) > (cur[0], -cur[1], -cur[2]):
            table[vec] = (w, c, mask)

    # Half 2: look for the exact opposite vector so the sum nets to zero.
    best_key = (0, 0, 0, 0)  # (total weight, -total count, -mask1, -mask2)
    best_masks = (0, 0)
    for vec, w2, c2, m2 in _enumerate_subsets(second, deltas, base_weight, dim):
        hit = table.get(tuple(-x for x in vec))
        if hit is None:
            continue
        w1, c1, m1 = hit
        key = (w1 + w2, -(c1 + c2), -m1, -m2)
        if key > best_key:
            best_key = key
            best_masks = (m1, m2)

    if best_key[0] == 0:
        return TrialSolution((), 0, 0)

    m1, m2 = best_masks
    chosen = [first[b] for b in range(len(first)) if (m1 >> b) & 1]
    chosen += [second[b] for b in range(len(second)) if (m2 >> b) & 1]
    return TrialSolution(
        contract_nos=tuple(sorted(contracts[i].contract_no for i in chosen)),
        base_reduction=sum(base_weight[i] for i in chosen),
        quote_reduction=sum(quote_leg[i] for i in chosen),
    )
