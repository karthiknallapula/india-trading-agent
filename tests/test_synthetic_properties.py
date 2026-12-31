"""SYN-5 properties on fresh fictional paths. Never consume a registered study."""

from collections import Counter, deque
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from decimal import localcontext
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from trading.data.synthetic import TICK, generate_session
from trading.data.validation import select_as_of
from trading.simulation.accounting import Schedule, allocate
from trading.simulation.events import Posting, parse_line
from trading.simulation.multisession import Plan, _day, fee_sensitivity
from trading.simulation.worlds import MINUTE, WORLDS, _build

SEEDS = st.integers(10000, 2**32 - 1)
COMMIT = "b" * 40


def perturb(data, cutoff, ticks):
    """Change every unavailable bar, including completed but unpublished minutes."""
    rows = []
    for c in data.candles:
        if c.available_at > cutoff:
            move = ticks * TICK * (-1 if c.instrument_id == "syn:ALPHA" else 1)
            prices = {k: getattr(c, k) + move for k in ("open", "high", "low", "close")}
            c = c.model_copy(update=dict(**prices, volume=c.volume + ticks))
        rows.append(c)
    return replace(data, candles=tuple(rows))


@settings(max_examples=40, deadline=None, derandomize=True)
@given(SEEDS, st.sampled_from(WORLDS), st.integers(1, 23), st.integers(0, 2), st.integers(1, 15))
def test_seeded_history_and_availability(seed, world, minute, second, ticks):
    plan = Plan(commit=COMMIT, seed=seed, sessions=2)
    raw, inputs = _build(plan, *world)
    assert (raw, inputs) == _build(plan, *world)
    assert inputs == _build(plan.model_copy(update={"sessions": 3}), *world)[1][:2]
    data = inputs[-1]
    cutoff = data.sessions[-1].open_at + minute * MINUTE + timedelta(seconds=second)
    changed = perturb(data, cutoff, ticks)
    assert all(
        (c != other) == (c.available_at > cutoff)
        for c, other in zip(data.candles, changed.candles, strict=True)
    )
    assert select_as_of(data.candles, cutoff) == select_as_of(changed.candles, cutoff)
    later = min(c.available_at for c in data.candles if c.available_at > cutoff)
    assert select_as_of(data.candles, later) != select_as_of(changed.candles, later)


@settings(max_examples=3, deadline=None, derandomize=True)
@given(SEEDS, st.integers(5, 10), st.integers(1, 12), st.sampled_from(["A", "B"]))
def test_full_replay_unchanged_through_cutoff(seed, minute, ticks, fees):
    plan = Plan(commit=COMMIT, seed=seed, sessions=2, fees=fees)
    data = generate_session(seed)
    cutoff = data.sessions[-1].open_at + minute * MINUTE + timedelta(seconds=2)
    changed = perturb(data, cutoff, ticks)
    prefixes = []
    results = []
    with TemporaryDirectory() as tmp:
        for name, fixture in (("base", data), ("later", changed)):
            folder = Path(tmp) / name
            result = _day(folder, fixture, plan)
            results.append(result)
            lines = (folder / "economic.jsonl").read_bytes().splitlines(keepends=True)
            early = [line for line in lines if parse_line(line).at <= cutoff]
            kinds = {parse_line(line).payload.kind for line in early}
            assert {"DECISION", "ORDER", "FILL"} <= kinds
            prefixes.append(early)
            m = result["metrics"]
            assert result["closing"] == result["opening"] + m["gross"] - m["fees"] - m["fixed"]
            assert m["episodes"] == 2 and m["fills"] == 4
            raw = sum(
                value
                for line in lines
                if isinstance(p := parse_line(line).payload, Posting)
                for label, value in p.costs
                if label != "ROUNDING"
            )
            assert fee_sensitivity(m["gross"], raw, m["fixed"], D(1)) == (m["fees"], m["net"])
            assert fee_sensitivity(m["gross"], raw, m["fixed"], D("1.5"))[1] < m["net"]
    assert prefixes[0] == prefixes[1]
    assert results[0]["manifest"] != results[1]["manifest"]
    assert results[1]["metrics"]["gross"] - results[0]["metrics"]["gross"] == 8 * ticks * TICK


@settings(max_examples=100, derandomize=True)
@given(
    st.sampled_from(["A", "B"]),
    st.sampled_from(["BUY", "SELL"]),
    st.lists(st.integers(1, 2500000), min_size=1, max_size=8),
    st.integers(0, 10000),
)
def test_split_charges_and_cost_stress(scenario, side, paise, fixed_paise):
    session = generate_session().sessions[-1]
    schedule = Schedule(
        start=session.trade_date,
        end=session.trade_date + timedelta(days=1),
        known=session.open_at,
        scenario=scenario,
    )
    raw = prior = D(0)
    for amount in paise:
        value = D(amount) / 100
        raw += schedule.cost(side, value, prior)
        prior += value
    # Independent rational calculation across the minimum, proportional and capped tiers.
    total = Fraction(sum(paise), 100)
    broker = min(20, max(5, total / 1000))
    rate = 327 if scenario == "A" else 317
    expected = (broker + total * Fraction(rate, 10000000)) * Fraction(118, 100)
    expected += total * Fraction(3 if side == "BUY" else 25, 100000)
    assert Fraction(raw) == expected
    fixed = D(fixed_paise) / 100
    previous = None
    for factor in (D(0), D(1), D("1.5"), D(2)):
        with localcontext() as ctx:
            ctx.prec = 4
            fee, net = fee_sensitivity(D(32), raw, fixed, factor)
        assert Fraction(fee) == Fraction(
            int(expected * Fraction(factor) * 100 + Fraction(1, 2)), 100
        )
        assert net + fee + fixed == 32
        assert previous is None or net <= previous
        previous = net


@pytest.mark.parametrize("bad", [True, 1.0, D("-1"), D("NaN"), D("Infinity")])
def test_bad_multiplier(bad):
    with pytest.raises(ValueError):
        fee_sensitivity(D(0), D(1), D(0), bad)


@settings(max_examples=100, derandomize=True)
@given(
    st.lists(
        st.tuples(st.integers(-20, 20).filter(bool), st.integers(100, 5000)),
        min_size=1,
        max_size=18,
    )
)
@example([(1, 200), (1, 400), (-1, 600)])
@example([(-2, 600), (-2, 400), (3, 200), (2, 300)])
def test_fifo_conservation_across_reversals(path):
    # Independent reference inventory, one entry per share in acquisition order.
    shares = deque()
    lots = []
    position = 0
    cash = realized = collateral = D(0)
    for i, (qty, ticks) in enumerate([*path, (-sum(q for q, _ in path), 2000)]):
        if not qty:
            continue
        price = ticks * TICK
        trade = f"{i:064x}"
        lots, posting = allocate(lots, trade, qty, price, ())
        side = 1 if qty > 0 else -1
        changes = Counter()
        expected = D(0)
        for _ in range(abs(qty)):
            if shares and shares[0][1] != side:
                source, direction, cost = shares.popleft()
                expected += direction * (price - cost)
                changes[source] += side
            else:
                shares.append((trade, side, price))
                changes[trade] += side
        assert posting.lots == tuple(changes.items())
        assert posting.realized == expected
        assert list(shares) == [
            (lot.trade, 1 if lot.quantity > 0 else -1, lot.price)
            for lot in lots
            for _ in range(abs(lot.quantity))
        ]
        position += qty
        cash += posting.cash
        realized += posting.realized
        collateral += posting.collateral
        assert position == sum(lot.quantity for lot in lots)
        assert all(lot.quantity * position > 0 for lot in lots)
        basis = sum(lot.price * lot.quantity for lot in lots)
        assert cash + basis == realized
        assert collateral == max(0, -basis)
    assert not lots and position == collateral == 0 and cash == realized
