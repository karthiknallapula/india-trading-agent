"""Accounting acceptance scenarios. Expected values do not use the ledger."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from decimal import localcontext
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from test_exchange import SESSION, A, B, bar, children, market, send, step

from trading.simulation.accounting import Policy, Schedule, allocate, entry_budget, open_risk
from trading.simulation.clock import Clock
from trading.simulation.demo import ENTRY, EXPERIMENT, T, at, entry
from trading.simulation.ledger import FundedReplay, Veto
from trading.simulation.run import client_ref, h

GOLD = {
    x["case"]: {k: D(v) for k, v in x.items() if k != "case"}
    for x in map(
        json.loads, (Path(__file__).parent / "golden/accounting.jsonl").read_text().splitlines()
    )
}


def schedule(scenario="A"):
    return Schedule(start=T.date(), end=T.date() + timedelta(days=1), known=T, scenario=scenario)


def policy(scenario="OFF", **opts):
    return Policy(
        **(
            dict(
                opening=D(100000),
                schedules=(schedule(scenario),),
                daily_cap=D(50000),
                drawdown_cap=D(50000),
                gap_ticks=0,
            )
            | opts
        )
    )


def funded(root, p=None, create=True):
    return closing(
        FundedReplay(
            root, EXPERIMENT, h("financial"), Clock(), T, market(), p or policy(), create=create
        )
    )


def cancel_child(j, i):
    from trading.simulation.demo import cancel

    key = h("cancel", i)
    j.venue.cancel(
        cancel(j).model_copy(
            update=dict(target_intent=i, intent_id=key, client_ref=client_ref(key))
        ),
        j.now,
    )


def test_short_cover(tmp_path):
    with funded(tmp_path, policy(opening=D(250))) as j:
        send(j, 2, short=True)
        assert j.balance().free == 30
        step(j, bar(60))
        assert j.balance().free == 50
        child = children(j)[0]
        j.dispatch(child)
        assert j.balance().pending == 0
        step(j, bar(180, ("100", "102", "99", "100")))
        step(j, bar(240, ("96", "99", "95", "98"), vol=2))
        a = j.balance()
        for k, v in GOLD["S3-10"].items():
            assert getattr(a, k) == v
        assert a.gross == 98


def test_loss_caps(tmp_path):
    g = GOLD["S3-11"]
    p = policy(daily_cap=D(50))
    with funded(tmp_path, p) as j:
        send(j, 10)
        step(j, bar(60, ("100", "101", "99", "99.50")))
        a = j.balance()
        assert a.daily_loss == g["loss"]
        assert a.stress == g["increment"]
        assert a.stress + a.daily_loss == g["projected"]
        assert not a.permits(p, D(0))
        assert open_risk(j.lots()[0], D("99.50"), B, j.fees, p, D("98.85")) == D("6.50")
        b = replace(a, daily_loss=D(30), stress=D("11.50"))
        assert b.daily_loss + b.stress + D("11.50") == g["second_projection"]
        assert not b.permits(p, D("11.50"))
        assert not a.permits(p, None)
        with pytest.raises(Veto):
            send(j, 1, h("veto"))
        assert j.db.execute("SELECT count(*) FROM claims").fetchone()[0] == 1


def test_fee_floor_and_improvement(tmp_path):
    g = GOLD["S3-18"]
    p = policy("A", daily_cap=D("11.50"))
    with funded(tmp_path, p) as j:
        assert j.fees.cost("BUY", D(100)) == g["entry"]
        assert j.fees.cost("SELL", D("98.85")) == g["exit"]
        assert entry_budget(entry(j), 1, B, j.fees, p) == g["risk"]
        with pytest.raises(Veto):
            send(j, 1)
        assert j.row(ENTRY) is None
    with funded(tmp_path / "free") as j:
        send(j, 2)
        free = j.balance().free
        step(j, bar(60, ("99", "99", "98", "99"), vol=2))
        assert j.balance().free == free + 1
        assert j.balance().pending == 100


def test_rounding_once_on_restart(tmp_path):
    p = policy("A")
    g = GOLD["S3-12"]
    with funded(tmp_path, p) as j:
        with pytest.raises(RuntimeError):
            j.finalize_fees()
        for k in range(3):
            send(j, 100, h("round", k))
            start = 60 + 240 * k
            step(j, bar(start, vol=200))
            child = children(j)[-1]
            j.dispatch(child)
            cancel_child(j, child)
            j.advance(at(start + 63))
            j.reconcile()
            i = h("sell", k)
            j.reduce(
                entry(j).model_copy(
                    update=dict(
                        intent_id=i,
                        client_ref=client_ref(i),
                        purpose="REDUCE",
                        side="SELL",
                        quantity=100,
                        child_trigger=None,
                        child_limit=None,
                    )
                )
            )
            j.dispatch(i)
            step(j, bar(start + 120, vol=200))
            assert j.position(A) == 0
        assert j.balance().fees == g["raw"]
        j.advance(SESSION.close_at)
        assert j.finalize_fees()
        assert j.balance().fees == g["rounded"]
        assert D(j.db.execute("SELECT amount FROM charges").fetchone()[0]) == g["adjustment"]
        stream = list(j.stores.lines())
    with funded(tmp_path, p, False) as j:
        assert not j.finalize_fees()
        assert j.balance().cash == p.opening - g["rounded"]
        assert list(j.stores.lines()) == stream


def test_partial_order_and_recovery(tmp_path):
    p = policy("A", fixed=D("2.75"))
    with funded(tmp_path, p) as j:
        send(j, 10)
        step(j, bar(60, vol=8))
        # One actual four-share child and six potential one-share children.
        assert j.balance().free == p.opening - p.fixed - 1000 - D("5.968586") - D("41.585267261")
        step(j, bar(120, vol=12), 30_000_000)
        assert j.balance().pending >= 600
        j.reconcile()
        a = j.balance()
        # Buy turnover 1,000. Brokerage 5, exchange and levies 0.0327,
        # 18% GST on both, plus stamp duty 0.03. Only one order minimum.
        assert a.fees == D("5.968586")
        assert a.cash == p.opening - p.fixed - 1000 - a.fees
        assert len(j.lots()) == 2
    with funded(tmp_path, p, False) as j:
        j.advance(at(212))
        j.deliver()
        assert j.balance() == a
        assert j.db.execute("SELECT count(*) FROM charges").fetchone()[0] == 1


def test_fifo_reversal():
    a, b, c, d = [h("lot", i) for i in range(4)]
    lots, _ = allocate([], a, 3, D(100), ())
    lots, _ = allocate(lots, b, 4, D(105), ())
    lots, p = allocate(lots, c, -5, D(110), ())
    assert p.realized == 40 and p.lots == ((a, -3), (b, -2))
    lots, p = allocate(lots, d, -4, D(103), ())
    assert p.realized == -4 and p.restricted == 206 and p.collateral == 206
    assert lots[0].quantity == -2


def test_fee_selection():
    with pytest.raises(ValueError):
        policy(schedules=()).select(T.date(), T)
    with pytest.raises(ValueError):
        policy(schedules=(schedule(), schedule("B"))).select(T.date(), T)
    with pytest.raises(ValueError):
        policy().select(T.date(), at(-1))
    with pytest.raises(ValueError):
        policy().select(T.date() + timedelta(days=1), T)
    assert schedule("B").cost("BUY", D(10000)) == D("12.47406")


@given(st.lists(st.integers(1, 75000), min_size=1, max_size=8))
def test_independent_fraction_cost(parts):
    with localcontext() as ctx:
        ctx.prec = 5
        paid = Fraction()
        total = 0
        for value in parts:
            paid += Fraction(schedule().cost("SELL", D(value), D(total)))
            total += value
    broker = min(20, max(5, Fraction(total, 1000)))
    expected = (broker + Fraction(327 * total, 10_000_000)) * Fraction(118, 100) + Fraction(
        total, 4000
    )
    assert paid == expected


def test_fixed_deficit_and_collateral(tmp_path):
    with funded(tmp_path, policy(opening=D(219))) as j:
        with pytest.raises(Veto):
            send(j, 2, short=True)
        assert j.balance().pending == 0
    with funded(tmp_path / "deficit", policy(opening=D(10), fixed=D(11))) as j:
        assert j.balance().free == -1
        assert j.db.execute("SELECT code FROM blocks").fetchone()[0] == "FUNDING_DEFICIT"


def test_mark_age_and_drawdown(tmp_path):
    with funded(tmp_path) as j:
        send(j, 2)
        step(j, bar(60, ("100", "105", "99", "105")))
        assert j.balance().high_water == 100010
        step(j, bar(120, ("100", "101", "98", "99")))
        assert j.balance().drawdown == 12
        j.advance(at(300))
        assert j.balance().fresh
        j.advance(at(300) + timedelta(microseconds=1))
        assert not j.balance().fresh
        assert j.balance().stress is None
        with pytest.raises((ValueError, RuntimeError)):
            send(j, 1, h("stale"))


def test_rms_posting(tmp_path):
    with funded(tmp_path) as j:
        send(j, 3)
        step(j, bar(60))
        j.intervene(A, D(97))
        assert j.balance().cash == 99991 and j.balance().realized == -9
        assert not j.lots()
        j.reconcile()
        assert j.balance().cash == 99991


def test_corrections_do_not_reprice_fills(tmp_path):
    with funded(tmp_path) as j:
        send(j, 2)
        step(j, bar(60))
        revised = bar(60, ("99", "103", "98", "103"), revision=1, available_at=at(123))
        assert j.mark(A, [revised]).equity == 100000
        prefix = list(j.stores.lines())
        j.advance(at(123))
        assert j.mark(A, [revised]).equity == 100006
        assert j.lots()[0].price == 100
        assert list(j.stores.lines())[: len(prefix)] == prefix


def test_loss_halt_does_not_block_protection(tmp_path):
    p = policy(daily_cap=D(5), drawdown_cap=D(5))
    with funded(tmp_path, p) as j:
        send(j, 2)
        step(j, bar(60, ("100", "101", "95", "97")))
        assert {r[0] for r in j.db.execute("SELECT code FROM blocks")} == {
            "LOSS_CAP",
            "DRAWDOWN_CAP",
        }
        with pytest.raises(RuntimeError):
            send(j, 1, h("more"))
        j.dispatch(children(j)[0])
        assert j.row(children(j)[0])["status"] == "ACCEPTED"


def test_posting_rollback_and_restart(tmp_path, monkeypatch):
    p = policy("A")
    with funded(tmp_path, p) as j:
        send(j, 2)
        original = j.post_fill

        def fail(*args):
            original(*args)
            raise InterruptedError

        monkeypatch.setattr(j, "post_fill", fail)
        with pytest.raises(InterruptedError):
            step(j, bar(60))
        assert not j.lots() and j.balance().cash == p.opening
        assert j.row(ENTRY)["reserved"] == 2
        assert not j.db.execute("SELECT * FROM turnover").fetchall()
    with funded(tmp_path, p, False) as j:
        j.deliver()
        assert j.balance().fees == D("5.9137172")
        assert j.balance().cash == p.opening - 200 - j.balance().fees
        assert j.db.execute("SELECT count(*) FROM journal WHERE kind='MARK'").fetchone()[0] == 1


def test_missing_mark_is_not_zero(tmp_path):
    with funded(tmp_path) as j:
        send(j, 1)
        step(j, bar(60))
        with j.write():
            j.db.execute("DELETE FROM valuations")
        a = j.balance()
        assert a.equity is None and a.gross is None and a.unrealized is None
        assert not a.permits(j.policy, D(0))
        assert j.db.execute("SELECT code FROM blocks").fetchone()[0] == "STALE_MARK"


def test_equity_mismatch_aborts_transaction(tmp_path):
    with funded(tmp_path) as j:
        with pytest.raises(ArithmeticError):
            with j.write():
                j.db.execute("UPDATE account SET cash='0'")
        assert j.balance().cash == j.policy.opening


def test_policy_pinned_across_restarts(tmp_path):
    with funded(tmp_path, policy("A")):
        pass
    with pytest.raises(ValueError):
        funded(tmp_path, policy("B"), False)


def test_invalid_minute_cannot_refresh_mark_or_fill(tmp_path):
    with funded(tmp_path) as j:
        send(j, 4)
        step(j, bar(60, vol=4))
        bad = bar(120, ("100", "101", "99", "105"), revision=1)
        assert step(j, bad) == ("INVALID_CANDLE", 0)
        assert j.position(A) == 2
        j.advance(at(242))
        j.mark(A, [bar(120), bad, bar(121), bar(120, context=None)])
        assert j.mark_for(A) == (D(100), False)
        assert step(j, bar(180)) == ("VALID", 2)


@pytest.mark.parametrize("scenario", ["A", "B", "OFF"])
@given(
    side=st.sampled_from(["BUY", "SELL"]),
    parts=st.lists(st.integers(1, 50000), min_size=1, max_size=10),
)
def test_exit_fee_projection_bounds_unequal_fills(scenario, side, parts):
    fees = schedule(scenario)
    # Exercise the minimum, proportional and capped brokerage regimes together.
    total = sum(parts)
    projected = sum(fees.charges(side, D(total), orders=len(parts)).values())
    actual = sum(fees.cost(side, D(value)) for value in parts)
    assert actual <= projected
    assert projected <= len(parts) * fees.cost(side, D(total))


def test_exact_funding_boundary_and_cancel_release(tmp_path):
    amount = D("111.8353853261")
    with funded(tmp_path, policy("A", opening=amount)) as j:
        send(j, 1)
        assert j.balance().free == 0 and j.balance().cash == amount
        step(j, bar(60))
        assert j.balance().free == 0
        assert j.balance().pending == D("5.9285267261")
        assert not j.db.execute("SELECT 1 FROM blocks").fetchone()
    with funded(tmp_path / "shortfall", policy("A", opening=amount - D("0.01"))) as j:
        with pytest.raises(Veto, match="buying power"):
            send(j, 1)
        assert j.balance().pending == 0
    with funded(tmp_path / "cancel", policy("A", opening=amount)) as j:
        send(j, 1)
        from trading.simulation.demo import cancel

        j.venue.cancel(cancel(j), j.now)
        j.advance(at(2))
        j.reconcile()
        assert j.balance().free == amount and j.balance().pending == 0
