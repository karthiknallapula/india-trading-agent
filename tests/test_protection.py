"""Risk and independent protection scenarios on the actual synthetic exchange."""

import json
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path

import pytest
from test_accounting import policy
from test_exchange import SESSION, A, B, bar, children, market, send, step

from trading.simulation.clock import Clock
from trading.simulation.demo import ENTRY, EXPERIMENT, SIGNAL, T, at, entry
from trading.simulation.guarded import GuardedReplay
from trading.simulation.ledger import Veto
from trading.simulation.risk import Limits, exit_price, levels, preflight
from trading.simulation.run import child_id, h, order_id, trade_id
from trading.simulation.stores import stamp

G = {
    r["case"]: r
    for r in map(
        json.loads, (Path(__file__).parent / "golden/protection.jsonl").read_text().splitlines()
    )
}


def limits(**opts):
    return Limits(
        **(
            dict(
                version="test",
                per_trade=D(100),
                gross=D(5000),
                quantity=20,
                positions=3,
                children=5,
                writes_per_second=10,
                scan_capacity=5,
                reconcile_us=1000000,
            )
            | opts
        )
    )


def replay(root, *, create=True, m=None, p=None, clock=None, **opts):
    return closing(
        GuardedReplay(
            root,
            EXPERIMENT,
            h("guard"),
            clock or Clock(),
            T,
            m or market(),
            p or policy(gap_ticks=1),
            limits(**opts),
            create=create,
        )
    )


def tick(j, t):
    j.advance(at(t))
    j.monitor()


def status(j):
    return {r[0] for r in j.db.execute("SELECT kind FROM observed")}


def prices(j):
    return [
        D(json.loads(r[0])["limit"])
        for r in j.venue.db.execute(
            """SELECT body FROM orders WHERE json_extract(body,'$.purpose')='REDUCE' ORDER BY seq"""
        )
    ]


def test_gap(tmp_path):
    g = G["S3-05"]
    with replay(tmp_path) as j:
        o = entry(j).model_copy(
            update={"child_trigger": D(g["trigger"]), "child_limit": D(g["stop"])}
        )
        j.admit(o, SIGNAL)
        j.dispatch(ENTRY)
        step(j, bar(60, vol=0))
        step(j, bar(120))
        i = children(j)[0]
        assert j.coverage(A)["PENDING"] == 10
        tick(j, 183)
        assert j.coverage(A)["VERIFIED"] == 10
        step(j, bar(240, ("101", "102", "100", "101")))
        step(j, bar(300, ("100", "101", "98", "99")))
        assert j.coverage(A)["TRIGGERED"] == 10
        assert not j.cancelled(i)
        step(j, bar(360, ("98.60", "98.70", "98.50", "98.60")))
        assert j.cancelled(i)
        assert j.now == at(g["cancel"]) and prices(j) == []
        tick(j, g["submit"])
        assert prices(j) == [D(g["replacement"])]
        r = j.venue.db.execute(
            "SELECT * FROM orders JOIN active USING(intent) ORDER BY seq DESC"
        ).fetchone()
        assert r["working"] == stamp(at(g["working"]))
        assert r["next_bar"] == stamp(at(g["first"]))
        assert j.row(i)["reserved"] == 0


def test_gap_loss(tmp_path):
    g = G["S3-15"]
    with replay(tmp_path) as j:
        send(j, 1)
        step(j, bar(60, vol=0))
        step(j, bar(120))
        tick(j, 183)
        c = j.db.execute("SELECT * FROM cover").fetchone()
        assert c["trigger_bar"] == stamp(at(240)) and c["match_bar"] == stamp(at(300))
        step(j, bar(240, ("100", "100", "98", "98")))
        step(j, bar(300, ("97", "98", "96", "97")))
        tick(j, 363)
        step(j, bar(420, ("97", "98", "96", "97")))
        r = j.db.execute("SELECT * FROM episodes").fetchone()
        assert D(r["budget"]) == D(g["risk"]) and -D(r["net"]) == D(g["loss"])
        assert D(r["overrun"]) == D(g["overrun"]) and r["closed"]


def test_through_stop(tmp_path):
    g = G["S3-27"]
    with replay(tmp_path) as j:
        send(j, 5)
        step(j, bar(60, ("98.50", "100", "98", "99"), vol=4))
        assert "FILL_THROUGH_STOP" in status(j)
        assert j.cancelled(ENTRY) and len(children(j)) == g["children"]
        assert j.coverage(A)["PENDING"] == 2
        tick(j, 123)
        assert j.row(ENTRY)["reserved"] == 0
        assert j.coverage(A)["VERIFIED"] == 2
        assert j.position(A) == 2


def late_entry(j):
    j.advance(at(4319))
    o = entry(j).model_copy(update=dict(quantity=1, expires_at=at(4379)))
    j.admit(o, SIGNAL)
    j.dispatch(ENTRY)
    step(j, bar(4320))
    return children(j)[0]


def test_deadline_budget(tmp_path):
    g = G["S3-08"]
    with replay(tmp_path) as j:
        child = late_entry(j)
        j.cancel_order(dict((o.intent_id, o) for _, o in j.orders())[child])
        j.advance(at(4383))
        j.reconcile()
        j.advance(at(4680))
        j.mark(A, [bar(4620, available_at=at(4680))])
        j.monitor()
        assert prices(j) == [D(100)]
        step(j, bar(4740, ("99.95", "100", "99", "99.95")))
        tick(j, 4803)
        step(j, bar(4860, ("99.90", "99.95", "99", "99.90")))
        tick(j, 4923)
        step(j, bar(4980, ("99.90", "99.90", "99", "99.90")))
        assert prices(j) == list(map(D, g["limits"]))
        assert j.state_for(A)["normal"] == 0 and j.state_for(A)["deadline"] == 3
        assert "EXIT_BUDGET_EXHAUSTED" in status(j)
        assert not j.cancelled(j.state_for(A)["active"])
    with replay(tmp_path, create=False) as j:
        j.monitor()
        assert len(prices(j)) == 3


def test_outage(tmp_path):
    g = G["S3-26"]
    m = market(
        bands=(
            B.model_copy(update={"until": at(4650)}),
            B.model_copy(update={"effective": at(5070)}),
        )
    )
    with replay(tmp_path, m=m, clock=Clock(max_delivery_us=0), emergency_band=True) as j:
        child = late_entry(j)
        for start in range(4440, 5040, 60):
            step(j, bar(start))
            assert not j.cancelled(child)
        assert "EXIT_PREFLIGHT_FAILED" in status(j)
        tick(j, 5280 - g["resume_before_close"])
        assert j.cancelled(child)
        tick(j, 5280 - g["cancel_before_close"])
        r = j.venue.db.execute(
            "SELECT * FROM orders JOIN active USING(intent) ORDER BY seq DESC"
        ).fetchone()
        assert r["working"] == stamp(at(5280 - g["working_before_close"]))
        assert r["next_bar"] == stamp(at(5280 - g["first_before_close"]))


def test_prices():
    g = G["S3-21"]
    assert exit_price(B, "SELL", D(g["close"]), True, D(g["prior"]), limits(), "PROTECT") == D(
        g["limit"]
    )
    assert exit_price(B, "BUY", D("102.51"), True, D(101), limits(), "PROTECT") == D("102.55")
    with pytest.raises(Veto):
        exit_price(B, "SELL", None, False, None, limits(), "PROTECT")
    with pytest.raises(Veto):
        exit_price(B, "SELL", None, False, None, limits(emergency_band=True), "STRATEGY")
    with pytest.raises(Veto):
        exit_price(B, "SELL", D(90), True, D(90), limits(), "DEADLINE")
    assert levels(B, "BUY", D("100.03"), D("1.01"), limits()) == (100, D("98.95"), D("98.85"))
    assert levels(B, "SELL", D("99.98"), D("1.01"), limits()) == (100, D("101.05"), D("101.15"))
    with pytest.raises(Veto):
        levels(B, "BUY", D(100), None, limits())
    with pytest.raises(Veto):
        preflight(Clock(), SESSION, at(5095), limits(), cancel=True)


def test_short_replacement(tmp_path):
    with replay(tmp_path) as j:
        send(j, 2, short=True)
        step(j, bar(60))
        step(j, bar(180, ("100", "102", "99", "102")))
        step(j, bar(240, ("103", "104", "102", "103")))
        tick(j, 303)
        assert prices(j) == [103]
        step(j, bar(360, ("102", "103", "102", "103")))
        assert j.position(A) == 0


def test_late_fill_shrinks_replacement(tmp_path):
    with replay(tmp_path) as j:
        send(j, 5)
        step(j, bar(60))
        step(j, bar(180, ("100", "100", "98", "99")))
        step(j, bar(240, vol=4), 30_000_000)
        assert j.position(A) == 5
        tick(j, 303)
        assert j.position(A) == 3
        assert j.row(j.state_for(A)["active"])["reserved"] == 3
        tick(j, 332)
        assert j.position(A) == 3


def test_scanner_unavailable(tmp_path):
    with replay(tmp_path) as j:
        send(j, 4)
        step(j, bar(60, vol=4))
        j.advance(at(123))
        with pytest.raises(ZeroDivisionError):
            j.scan(lambda ids: 1 / 0)
        assert j.coverage(A)["VERIFIED"] == 2
        j.monitor(revoked=(A,))
        assert j.cancelled(ENTRY)
        assert not j.cancelled(children(j)[0])


def test_batch_from_real_scanner(tmp_path):
    from dataclasses import replace

    from test_simulation import SEC, config, decisions

    from trading.data.storage import publish_dataset
    from trading.data.synthetic import generate_synthetic
    from trading.domain.reference import Eligibility
    from trading.research.scanner import ScanConfig, scan
    from trading.research.snapshot import FeatureSpec
    from trading.simulation.batch import Batch, EntryCheck
    from trading.simulation.matching import Market

    data = generate_synthetic(extended=True)
    eligible = data.eligibility[1].model_copy(
        update={"short": Eligibility.ELIGIBLE, "short_research_screen": Eligibility.ELIGIBLE}
    )
    path = publish_dataset(
        tmp_path / "data", replace(data, eligibility=(data.eligibility[0], eligible))
    )
    session = data.sessions[2]
    t = session.open_at
    run = config()
    run = run.model_copy(
        update={
            "screen": ScanConfig(
                version="screen-v1",
                min_volume=1,
                min_turnover=D(0),
                min_range_fraction=D(0),
                capacity=2,
                specs=(
                    *run.screen.specs,
                    FeatureSpec(name="atr", minutes=1, period=3, required=False),
                ),
            )
        }
    )
    now = t + 183 * SEC
    report = scan(path, session.session_id, now, run.screen)
    entries = tuple(
        EntryCheck(candidate=c, original=s, state=st, state_as_of=now)
        for _, (c, s, st) in decisions(path, run)
    )
    batch = Batch(report=report, strategy=run.strategy, entries=entries[::-1], at=now)
    bands = tuple(
        B.model_copy(
            update=dict(
                session=session.session_id,
                instrument=e.candidate.instrument_id,
                effective=t,
                published=t,
                until=session.close_at,
                upper=D("200"),
            )
        )
        for e in entries
    )
    m = Market(session=session, bands=bands, participation=D("0.5"), entry_ttl_us=run.ttl_us)
    bars = {c.instrument_id: c for c in data.candles if c.end_at == t + 180 * SEC}
    with closing(
        GuardedReplay(
            tmp_path / "run",
            run.experiment,
            h("run"),
            run.clock,
            t,
            m,
            policy(
                opening=run.initial_cash,
                schedules=(
                    policy().schedules[0].model_copy(update={"end": t.date() + 86400 * SEC}),
                ),
            ),
            limits(),
            create=True,
        )
    ) as j:
        j.advance(now)
        a, b = j.activate_batch(run, batch, bars)
        assert a.allowed and a.quantity == 1 and a.reserve == 200
        assert not b.allowed and b.reason == "NO_FUNDED_LOT"
        assert j.activate_batch(run, batch, bars)[0].reason == "DUPLICATE_ENTRY"
        assert j.db.execute("SELECT count(*) FROM claims").fetchone()[0] == 1
        with pytest.raises(ValueError):
            j.activate_batch(run, batch.model_copy(update={"at": t}), bars)
        assert j.venue.db.execute("SELECT count(*) FROM orders").fetchone()[0] == 1


def test_unconfirmed_prevents_duplicate(tmp_path):
    with replay(tmp_path) as j:
        send(j, 2)

        def crash(stage):
            if stage == "CP2":
                raise InterruptedError

        j.hook = crash
        with pytest.raises(InterruptedError):
            step(j, bar(60))
        j.monitor()
        assert j.coverage(A)["UNKNOWN"] == 2
        j.request_exit(A, "STRATEGY")
        j.monitor()
        assert not prices(j)
    with replay(tmp_path, create=False) as j:
        j.monitor()
        assert j.venue.db.execute("SELECT count(*) FROM orders").fetchone()[0] == 2
        assert len(children(j)) == 1


def test_child_limits(tmp_path):
    with replay(tmp_path, children=1) as j:
        send(j, 6)
        step(j, bar(60, vol=4))
        step(j, bar(120, vol=4))
        assert j.coverage(A)["PENDING"] == 2
        assert j.coverage(A)["VERIFIED"] == 2
        assert "COVERAGE_FAILURE" in status(j)
        assert j.cancelled(ENTRY)


def test_rate_and_position_caps(tmp_path):
    with replay(tmp_path, quantity=1) as j:
        with pytest.raises(Veto):
            send(j, 2)
        assert j.row(ENTRY) is None
    with replay(tmp_path / "gross", gross=D(150)) as j:
        with pytest.raises(Veto):
            send(j, 2)
    with replay(tmp_path / "budget", per_trade=D(2)) as j:
        with pytest.raises(Veto):
            send(j, 2)


def test_late_working(tmp_path):
    with replay(tmp_path, working_delay_us=70000000) as j:
        send(j, 2)
        step(j, bar(60))
        tick(j, 184)
        assert j.coverage(A)["PENDING"] == 2
        assert "COVERAGE_FAILURE" in status(j)


def test_clock_preflight_preserves_stop(tmp_path):
    with replay(tmp_path, writes_per_second=1) as j:
        send(j, 2)
        step(j, bar(60))
        j.request_exit(A, "STRATEGY")
        tick(j, 124)
        assert not j.cancelled(children(j)[0])
        assert "EXIT_PREFLIGHT_FAILED" in status(j)


def test_reduce_crash_rechecks_and_counts_again(tmp_path):
    with replay(tmp_path) as j:
        send(j, 2)
        step(j, bar(60))
        j.request_exit(A, "STRATEGY")
        tick(j, 123)

        def crash(stage):
            if stage == "CP2":
                raise InterruptedError

        j.hook = crash
        with pytest.raises(InterruptedError):
            tick(j, 124)
        active = j.state_for(A)["active"]
        assert not prices(j) and j.state_for(A)["normal"] == 1
    with replay(tmp_path, create=False) as j:
        assert j.row(active)["status"] == "REVALIDATE"
        j.monitor()
        j.monitor()
        assert j.row(active)["status"] == "ACCEPTED" and j.state_for(A)["normal"] == 2
        assert j.state_for(A)["deadline"] == 0 and len(prices(j)) == 1


def test_normal_attempts_do_not_consume_deadline_budget(tmp_path):
    with replay(tmp_path) as j:
        send(j, 1)
        step(j, bar(60))
        j.request_exit(A, "STRATEGY")
        tick(j, 123)
        tick(j, 124)
        for start in (180, 300, 420):
            step(j, bar(start, ("97", "97", "96", "97"), vol=1))
            tick(j, start + 63)
        assert j.state_for(A)["normal"] == 3
        assert j.state_for(A)["deadline"] == 0
        assert not j.cancelled(j.state_for(A)["active"])
        assert len(prices(j)) == 3
        assert "EXIT_BUDGET_EXHAUSTED" in status(j)


def test_stateless_trigger_price_is_recomputed(tmp_path):
    with replay(tmp_path) as j:
        send(j, 1)
        step(j, bar(60))
        step(j, bar(180, ("100", "101", "98", "99")))
        step(j, bar(240, ("97.50", "97.60", "97.45", "97.50")))
        tick(j, 303)
        assert prices(j) == [D("97.50")]
        step(j, bar(360, ("97.45", "97.60", "97.40", "97.50")))
        assert j.position(A) == 0
        assert j.balance().realized == D("-2.50")


def test_rejected_child_emergency_residual(tmp_path, monkeypatch):
    with replay(tmp_path) as j:
        send(j, 2)
        dispatch = j.dispatch

        def decline(i, **kwargs):
            dispatch(i, decline=i in children(j), **kwargs)

        monkeypatch.setattr(j, "dispatch", decline)
        step(j, bar(60))
        assert j.row(children(j)[0])["status"] == "NOT_ACCEPTED"
        assert "COVERAGE_FAILURE" in status(j)
        assert prices(j) == [100]
        assert j.state_for(A)["normal"] == 1


def test_stop_pinned_kept(tmp_path):
    with replay(tmp_path, per_trade=D(200)) as j:
        j.admit(entry(j).model_copy(update=dict(child_trigger=D(91), child_limit=D(90))), SIGNAL)
        j.dispatch(ENTRY)
        step(j, bar(60))
        j.request_exit(A, "STRATEGY")
        tick(j, 123)
        assert not j.cancelled(children(j)[0])
        assert j.db.execute("SELECT reason FROM control_log").fetchone()[0] == "BAND_LOCK"


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("reason", ["STRATEGY", "PROTECT", "DEADLINE"])
def test_exit_with_unsent_child(tmp_path, short, reason):
    with replay(tmp_path, children=1) as j:
        send(j, 6, short=short)
        step(j, bar(60, vol=4))
        step(j, bar(120, vol=4))
        accepted, unsent = children(j)
        assert j.row(unsent)["status"] == "READY"
        tick(j, 183)
        assert j.row(ENTRY)["status"] == "CANCELLED"
        if reason == "DEADLINE":
            flat = int((j.clock.deadlines(SESSION)[1] - T).total_seconds())
            for start in range(180, flat - 60, 60):
                if any(g.open_at <= at(start) < g.close_at for g in SESSION.segments):
                    step(j, bar(start))
            tick(j, flat)
        else:
            j.request_exit(A, reason)
            j.monitor()
        assert j.state_for(A)["reason"] == reason
        assert j.row(unsent)["status"] == "NOT_ACCEPTED"
        assert not j.row(unsent)["reserved"] and not j.cancelled(unsent)
        assert j.cancelled(accepted) and not prices(j)
        j.monitor()
        assert not prices(j)
        now = int((j.now - T).total_seconds())
        tick(j, now + 1)
        if reason == "DEADLINE":
            step(j, bar(now - 60))
        else:
            tick(j, now + 2)
        tick(j, now + 3)
        assert len(prices(j)) == 1
        [(row, order)] = j.orders(A)
        assert order.purpose == "REDUCE" and order.side == ("BUY" if short else "SELL")
        assert order.quantity == row["reserved"] == 4
        assert (
            j.venue.db.execute(
                "SELECT count(*) FROM cancels WHERE target=?", (accepted,)
            ).fetchone()[0]
            == 1
        )
        step(j, bar((now // 60 + 1) * 60))
        assert j.position(A) == 0 and len(prices(j)) == 1
        assert not list(j.orders(A))


def test_unsent_child_survives_failed_exit_preflight(tmp_path):
    with replay(tmp_path, children=1, writes_per_second=1) as j:
        send(j, 6)
        step(j, bar(60, vol=4))
        step(j, bar(120, vol=4))
        tick(j, 184)
        j.request_exit(A, "STRATEGY")
        tick(j, 186)
        accepted, unsent = children(j)
        assert "EXIT_PREFLIGHT_FAILED" in status(j)
        assert j.row(accepted)["status"] == "ACCEPTED" and not j.cancelled(accepted)
        assert j.row(unsent)["status"] == "READY" and j.row(unsent)["reserved"] == 2
        assert not prices(j)


@pytest.mark.parametrize("delay", [60_000_000, 60_000_001])
def test_working_deadline_survives_sparse_monitor_and_restart(tmp_path, delay):
    late = delay > 60_000_000
    with replay(tmp_path, working_delay_us=delay) as j:
        send(j, 2)
        step(j, bar(60))
        tick(j, 193)
        assert ("COVERAGE_FAILURE" in status(j)) == late
        assert j.coverage(A)["UNKNOWN" if late else "VERIFIED"] == 2
    with replay(tmp_path, create=False, working_delay_us=delay) as j:
        tick(j, 194)
        assert j.halted(A) == late
        assert (j.verified_limit(j.lots(A)[0]) is None) == late


@pytest.mark.parametrize("horizon", [2, 3])
def test_gap_horizon_includes_first_possible_stop_fill(tmp_path, horizon):
    with replay(tmp_path, p=policy(gap_ticks=1, horizon=horizon)) as j:
        send(j, 2)
        step(j, bar(60))
        unprotected = j.balance().stress
        tick(j, 123)
        c = j.db.execute("SELECT * FROM cover").fetchone()
        # Fill at 120, first trigger bar 180, first match bar ends at 300.
        assert c["bars"] == 3
        assert bool(c["breached"]) == (horizon < 3)
        assert j.halted(A) == (horizon < 3)
        if horizon < 3:
            assert j.balance().stress == unprotected
        else:
            assert j.balance().stress < unprotected


def test_working_stop_without_a_match_bar_keeps_band_stress(tmp_path):
    child = child_id(ENTRY, trade_id(order_id(ENTRY), at(60)))
    m = market(first_starts=((child, at(5220)),))
    with replay(tmp_path, m=m) as j:
        send(j, 2, short=True)
        step(j, bar(60))
        unprotected = j.balance().stress
        tick(j, 123)
        c = j.db.execute("SELECT * FROM cover").fetchone()
        assert c["trigger_bar"] == stamp(at(5220)) and c["match_bar"] is None
        assert c["breached"] and "COVERAGE_FAILURE" in status(j)
        assert j.balance().stress == unprotected


def test_invalid_anchor_is_vetoed_before_hashing():
    from types import SimpleNamespace

    from trading.simulation.risk import anchor

    snapshot = SimpleNamespace(
        segment_open=T,
        as_of=at(122),
        instrument_id=A,
        inputs=(SimpleNamespace(content_key="untrusted"),),
    )
    with pytest.raises(Veto, match="INVALID_ANCHOR"):
        anchor(market(), snapshot, bar(60, quality_flags=None), 3)


@pytest.mark.parametrize(
    "short,close", [(False, "97"), (False, "98.95"), (True, "103"), (True, "101.05")]
)
def test_crossed_stop_uses_band_even_when_verified(tmp_path, short, close):
    with replay(tmp_path, p=policy(gap_ticks=1, daily_cap=D(11))) as j:
        send(j, 1, short=short)
        step(j, bar(60))
        tick(j, 123)
        step(j, bar(120, ("100", "103", "97", close)))
        assert j.coverage(A)["VERIFIED"] == 1
        b = j.balance()
        assert b.stress == abs(D(close) - D(110 if short else 90))
        assert not b.permits(j.policy, D(2))


def test_missing_working_report_never_grants_credit(tmp_path):
    with replay(tmp_path) as j:
        send(j, 1)
        step(j, bar(60))
        j.venue.db.execute("DELETE FROM working_reports")
        tick(j, 123)
        assert j.coverage(A)["PENDING"] == 1
        assert j.balance().stress == 10
        tick(j, 184)
        assert "COVERAGE_FAILURE" in status(j)
        assert j.coverage(A)["VERIFIED"] == 0


def test_revocation_retried_after_write_limit(tmp_path):
    with replay(tmp_path, writes_per_second=1) as j:
        send(j, 2)
        j.monitor(revoked=(A,))
        assert not j.cancelled(ENTRY)
        tick(j, 1)
        assert j.cancelled(ENTRY)
        assert j.position(A) == 0


def test_immediate_stop_report_observed_in_dispatch_pass(tmp_path):
    with replay(tmp_path, clock=Clock(order_us=0)) as j:
        j.advance(at(1))
        send(j, 1)
        step(j, bar(60))
        assert j.coverage(A)["VERIFIED"] == 1
        assert j.db.execute("SELECT reported FROM working_receipts").fetchone()[0] == stamp(j.now)


def test_price_overrun_separate_from_fee_budget(tmp_path):
    # Two fills, one liquidation. The extra projected fee must not hide the price gap.
    spec = dict(m=market(entry_ttl_us=180_000_000), p=policy("A", gap_ticks=1), per_trade=D(73))
    with replay(tmp_path, **spec) as j:
        send(j)
        assert j.balance().stress == D("72.3860306")
        assert j.balance().pending == D("1059.3860306")
        step(j, bar(60, vol=8))
        assert j.balance().free == D("98940.6139694")
        step(j, bar(120, ("99.95", "101", "99", "100"), vol=12))
        assert len(children(j)) == 2
        step(j, bar(180))
        step(j, bar(240, ("98", "98.20", "97.40", "97.60")))
        step(j, bar(300, ("97.60", "97.70", "97.40", "97.50")))
        tick(j, 363)
        step(j, bar(420, ("97.45", "97.60", "97.20", "97.50")))
    with replay(tmp_path, create=False, **spec) as j:
        r = j.db.execute("SELECT * FROM episodes").fetchone()
        assert r["closed"]
        assert D(r["gross_realized"]) == D("-24.70")
        assert D(r["price_budget"]) == 13
        assert D(r["price_overrun"]) == D("11.70")
        assert D(r["net"]) == D("-36.8499367742")
        # Two actual children and six reductions share a single episode budget.
        assert D(r["budget"]) == D("66.4860100242")
        assert D(r["overrun"]) == 0


@pytest.mark.parametrize("short", [False, True])
def test_projected_exit_funding(tmp_path, short):
    from types import SimpleNamespace

    from trading.simulation.risk import size

    action = "OPEN_SHORT" if short else "OPEN_LONG"
    proposal = SimpleNamespace(instrument_id=A, action=action, valid_until=at(3600))
    opening = D(230 if short else 210)
    with replay(tmp_path, p=policy("A", opening=opening)) as j:
        o = size(j, proposal, SIGNAL, D(100), D("1.05"))
        assert o.quantity == 1
        with pytest.raises(Veto, match="Insufficient buying power"):
            send(j, 2, short=short)
        assert j.balance().pending == 0
        send(j, 1, short=short)
        assert j.balance().pending > (120 if short else 110)
        step(j, bar(60))
        assert j.balance().free >= 0
        assert not j.db.execute("SELECT 1 FROM blocks WHERE code='FUNDING_DEFICIT'").fetchone()


def test_one_child_limit_does_not_bound_partial_fills(tmp_path):
    with replay(tmp_path, children=1, m=market(entry_ttl_us=119_000_000), p=policy("A")) as j:
        # The one-second cancellation delay permits a second full minute.
        assert j.remaining_children(entry(j)) == 2
        assert j.projected_loss(entry(j), 10, B) == D("64.9860306")


@pytest.mark.parametrize("short", [False, True])
def test_thin_exit_replacements_share_one_fee_budget(tmp_path, short):
    # Ten shares, one entry fill, three normal REDUCE orders. The third order
    # remains live after the attempt cap and fills over three separate bars.
    spec = dict(m=market(entry_ttl_us=180_000_000), p=policy("A", gap_ticks=1))
    with replay(tmp_path, **spec) as j:
        send(j, short=short)
        before = j.balance()
        funding = before.pending - (1100 if short else 1000)
        step(j, bar(60))
        assert len(children(j)) == 1
        opened = j.balance()
        # One protective order, three normal and three deadline attempts.
        rate = D("0.000068586" if short else "0.000288586")
        allowance = 7 * D("5.90") + 1100 * rate
        assert opened.pending == allowance
        assert opened.stress == 100 + allowance
        j.request_exit(A, "STRATEGY")
        tick(j, 123)
        tick(j, 124)
        price = "101.15" if short else "98.85"
        for start in (180, 300, 420, 480, 540):
            assert step(j, bar(start, (price,) * 4, vol=4)) == ("VALID", 2)
            tick(j, start + 63)
        assert len(prices(j)) == 3 and j.position(A) == 0
        assert j.state_for(A)["normal"] == 3
        assert j.state_for(A)["deadline"] == 0
        result = j.balance()
        assert result.pending == 0
        actual = 3 * D("5.90") + 10 * D(price) * rate
        assert result.fees == opened.fees + actual <= funding
        assert result.realized == D("-11.50")
        episode = j.db.execute("SELECT * FROM episodes").fetchone()
        assert D(episode["budget"]) == 13 + opened.fees + allowance <= before.stress
        assert D(episode["net"]) == result.realized - result.fees
        assert D(episode["overrun"]) == 0 and episode["closed"]


def test_replacement_fee_reserve_can_veto_entry(tmp_path):
    from types import SimpleNamespace

    from trading.simulation.risk import size

    proposal = SimpleNamespace(instrument_id=A, action="OPEN_LONG", valid_until=at(3600))
    m = market(entry_ttl_us=180_000_000)
    with replay(tmp_path / "risk", m=m, p=policy("A", gap_ticks=1), per_trade=D(38)) as j:
        assert size(j, proposal, SIGNAL, D(100), D("1.05")).quantity == 4
        with pytest.raises(Veto, match="TRADE_CAP"):
            send(j)
    with replay(tmp_path / "cash", m=m, p=policy("A", opening=D(1030))) as j:
        assert size(j, proposal, SIGNAL, D(100), D("1.05")).quantity == 9
        with pytest.raises(Veto, match="Insufficient buying power"):
            send(j)
        assert j.balance().pending == 0
