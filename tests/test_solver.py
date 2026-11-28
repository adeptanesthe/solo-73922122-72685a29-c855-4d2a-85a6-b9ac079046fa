"""Solver unit tests, including brute-force cross-checks on random batches."""

import itertools
import random
import time

from app.solver import ContractLegs, solve

BASE, QUOTE = "USD", "CNY"


def legs(no, payer, pay_ccy, pay_amt, receiver, recv_ccy, recv_amt):
    return ContractLegs(
        contract_no=no, party_a=payer, party_b=receiver,
        pay_ccy_a=pay_ccy, pay_amt_a=pay_amt,
        pay_ccy_b=recv_ccy, pay_amt_b=recv_amt,
    )


def brute_force(contracts, base_ccy=BASE, quote_ccy=QUOTE):
    """Exhaustive reference: max base reduction among net-zero subsets."""
    best = 0
    best_set = ()
    institutions = sorted({c.party_a for c in contracts} | {c.party_b for c in contracts})
    for r in range(len(contracts) + 1):
        for combo in itertools.combinations(range(len(contracts)), r):
            net = {i: [0, 0] for i in institutions}
            weight = 0
            for i in combo:
                c = contracts[i]
                if c.pay_ccy_a == base_ccy:
                    a_base, a_quote, b_base, b_quote = c.pay_amt_a, -c.pay_amt_b, -c.pay_amt_a, c.pay_amt_b
                    weight += c.pay_amt_a
                else:
                    a_base, a_quote, b_base, b_quote = -c.pay_amt_b, c.pay_amt_a, c.pay_amt_b, -c.pay_amt_a
                    weight += c.pay_amt_b
                net[c.party_a][0] += a_base
                net[c.party_a][1] += a_quote
                net[c.party_b][0] += b_base
                net[c.party_b][1] += b_quote
            if all(v == [0, 0] for v in net.values()) and weight > best:
                best = weight
                best_set = combo
    return best, best_set


def test_empty_input():
    sol = solve([], BASE, QUOTE)
    assert sol.contract_nos == () and sol.base_reduction == 0 and sol.quote_reduction == 0


def test_simple_offsetting_pair():
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "A", "CNY", 700),
    ]
    sol = solve(contracts, BASE, QUOTE)
    assert sol.contract_nos == ("C1", "C2")
    assert sol.base_reduction == 200
    assert sol.quote_reduction == 1400


def test_three_party_cycle():
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "C", "CNY", 700),
        legs("C3", "C", "USD", 100, "A", "CNY", 700),
    ]
    sol = solve(contracts, BASE, QUOTE)
    assert sol.contract_nos == ("C1", "C2", "C3")
    assert sol.base_reduction == 300


def test_unmatched_contract_excluded():
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "A", "CNY", 700),
        legs("C3", "A", "USD", 50, "D", "CNY", 350),  # D appears only here
    ]
    sol = solve(contracts, BASE, QUOTE)
    assert sol.contract_nos == ("C1", "C2")


def test_no_feasible_group_returns_empty():
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "C", "CNY", 700),
    ]
    sol = solve(contracts, BASE, QUOTE)
    assert sol.contract_nos == () and sol.base_reduction == 0


def test_disjoint_cycles_all_picked():
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "A", "CNY", 700),
        legs("C3", "C", "USD", 40, "D", "CNY", 280),
        legs("C4", "D", "USD", 40, "E", "CNY", 280),
        legs("C5", "E", "USD", 40, "C", "CNY", 280),
    ]
    sol = solve(contracts, BASE, QUOTE)
    assert sol.contract_nos == ("C1", "C2", "C3", "C4", "C5")
    assert sol.base_reduction == 320
    assert sol.quote_reduction == 2240


def test_maximises_base_reduction_not_contract_count():
    # Pair {C1,C2} nets to zero (weight 100); pair {C3,C4} nets to zero
    # (weight 300).  Both groups are feasible together; optimum takes all.
    contracts = [
        legs("C1", "A", "USD", 50, "B", "CNY", 350),
        legs("C2", "B", "USD", 50, "A", "CNY", 350),
        legs("C3", "C", "USD", 150, "D", "CNY", 1050),
        legs("C4", "D", "USD", 150, "C", "CNY", 1050),
    ]
    sol = solve(contracts, BASE, QUOTE)
    assert sol.base_reduction == 400


def test_base_ccy_can_be_second_leg_of_pair():
    # pair USD/CNY with CNY as the base currency
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "A", "CNY", 700),
        legs("C3", "A", "USD", 50, "D", "CNY", 350),  # unmatched
    ]
    sol = solve(contracts, "CNY", "USD")
    assert sol.contract_nos == ("C1", "C2")
    assert sol.base_reduction == 1400  # CNY legs
    assert sol.quote_reduction == 200  # USD legs


def test_deterministic():
    contracts = [
        legs("C1", "A", "USD", 100, "B", "CNY", 700),
        legs("C2", "B", "USD", 100, "A", "CNY", 700),
        legs("C3", "C", "USD", 100, "D", "CNY", 700),
        legs("C4", "D", "USD", 100, "C", "CNY", 700),
    ]
    first = solve(contracts, BASE, QUOTE)
    for _ in range(5):
        assert solve(contracts, BASE, QUOTE) == first


def test_random_small_batches_match_brute_force():
    rng = random.Random(20261128)
    names = ["A", "B", "C", "D", "E"]
    for case in range(60):
        n = rng.randint(1, 10)
        contracts = []
        for i in range(n):
            a, b = rng.sample(names, 2)
            if rng.random() < 0.5:
                c = legs(f"C{i:02d}", a, "USD", rng.randint(1, 500), b, "CNY", rng.randint(1, 3500))
            else:
                c = legs(f"C{i:02d}", a, "CNY", rng.randint(1, 3500), b, "USD", rng.randint(1, 500))
            contracts.append(c)
        sol = solve(contracts, BASE, QUOTE)
        best, _ = brute_force(contracts)
        assert sol.base_reduction == best, f"case {case}: {sol} vs brute {best}"
        # verify the returned group itself is net-zero and matches its weight
        if sol.contract_nos:
            picked = [c for c in contracts if c.contract_no in sol.contract_nos]
            net = {i: [0, 0] for i in names}
            for c in picked:
                if c.pay_ccy_a == BASE:
                    net[c.party_a][0] += c.pay_amt_a
                    net[c.party_a][1] -= c.pay_amt_b
                    net[c.party_b][0] -= c.pay_amt_a
                    net[c.party_b][1] += c.pay_amt_b
                else:
                    net[c.party_a][1] += c.pay_amt_a
                    net[c.party_a][0] -= c.pay_amt_b
                    net[c.party_b][1] -= c.pay_amt_a
                    net[c.party_b][0] += c.pay_amt_b
            assert all(v == [0, 0] for v in net.values())


def test_full_batch_of_28_solves_quickly():
    rng = random.Random(7)
    names = [f"INST{i:02d}" for i in range(10)]
    contracts = []
    # 7 offsetting pairs (14 contracts) + 14 one-off contracts
    for i in range(7):
        a, b = rng.sample(names, 2)
        usd, cny = rng.randint(1, 10**6), rng.randint(1, 7 * 10**6)
        contracts.append(legs(f"P{i:02d}A", a, "USD", usd, b, "CNY", cny))
        contracts.append(legs(f"P{i:02d}B", b, "USD", usd, a, "CNY", cny))
    for i in range(14):
        a, b = rng.sample(names, 2)
        contracts.append(legs(f"X{i:02d}", a, "USD", rng.randint(1, 10**6), b, "CNY", rng.randint(1, 7 * 10**6)))
    rng.shuffle(contracts)
    start = time.monotonic()
    sol = solve(contracts, BASE, QUOTE)
    elapsed = time.monotonic() - start
    assert elapsed < 5.0
    # all 7 pairs net to zero; the one-off contracts can only add noise
    pair_nos = {f"P{i:02d}A" for i in range(7)} | {f"P{i:02d}B" for i in range(7)}
    assert pair_nos <= set(sol.contract_nos)
