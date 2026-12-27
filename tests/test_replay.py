import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_DOWN, localcontext
from decimal import Decimal as D
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.research.scanner import scan
from trading.simulation.events import canonical, parse_line
from trading.simulation.port import LOCAL, SyntheticPort
from trading.simulation.replay import Session, paired
from trading.simulation.report import finalize, verify

GOLD = Path(__file__).parent / "golden"
COMMIT = "a" * 40


@pytest.fixture(scope="module")
def feed(tmp_path_factory):
    return FrozenFeed(publish_dataset(tmp_path_factory.mktemp("fixtures"), generate_session()))


@pytest.mark.parametrize(
    "expected", [json.loads(line) for line in (GOLD / "session.jsonl").read_text().splitlines()]
)
@pytest.mark.parametrize("low_precision", [False, True])
def test_frozen_session(tmp_path, feed, expected, low_precision):
    with localcontext() as ctx:
        if low_precision:
            ctx.prec = 5
            ctx.rounding = ROUND_DOWN
        check_frozen_session(tmp_path, feed, expected)


def check_frozen_session(tmp_path, feed, expected):
    case = expected["case"]
    s = Session(tmp_path / case, feed, paired(feed, COMMIT, case=case))
    try:
        report = s.play()
        log = b"".join(s.j.stores.lines())
        assert report["result"] == expected["result"]
        assert report["open"] == expected["open"]
        assert report["trades"] == expected["trades"]
        assert report["stress"] == D(expected["stress"])
        b = report["balance"]
        assert b["realized"] == D(expected["realized"])
        assert b["fees"] == D("18.03" if case == "lock" else "23.96")
        assert Fraction(b["equity"]) == 10000 - Fraction(b["fees"]) and b["pending"] == 0
        assert b["restricted"] == b["collateral"] == (400 if case == "lock" else 0)
        assert report["slots"] == 48 and not report["issues"]
        assert parse_line(log.splitlines(True)[-1]).payload.unresolved == (
            4 if case == "lock" else 0
        )
        assert parse_line(log.splitlines(True)[-1]).payload.result == expected["result"]
        assert (
            f"{case} {sha256(log).hexdigest()} {sha256(canonical(report)).hexdigest()}"
            in (GOLD / "replay.sha256").read_text().splitlines()
        )
        with pytest.raises(ValueError):
            finalize(s)
        if case == "base":
            asyncio.run(check_port(SyntheticPort(s.j)))
            s.j.db.execute("SAVEPOINT tamper")
            s.j.db.execute("UPDATE receipts SET evidence='altered'")
            with pytest.raises(ValueError, match="Trade mismatch"):
                verify(s, s.j.balance())
            s.j.db.execute("ROLLBACK TO tamper")
            s.j.db.execute("RELEASE tamper")
            s.j.db.execute("UPDATE receipts SET price='999'")
            with pytest.raises(ValueError, match="Trade mismatch"):
                verify(s, s.j.balance())
    finally:
        s.close()


async def check_port(port):
    snap = await port.reconcile()
    assert snap.cursor == len(snap.events) == 4
    assert tuple([e async for e in port.events()]) == snap.events
    assert (await port.lookup(snap.events[0].client_ref)).status == "FOUND"
    assert not (await port.reconcile(4)).events
    with pytest.raises(ValueError):
        await port.reconcile(5)


def test_prefix(tmp_path, feed):
    data = generate_session()
    last = data.candles[-1]
    changed = replace(
        data, candles=(*data.candles[:-1], last.model_copy(update={"volume": last.volume + 1}))
    )
    path = publish_dataset(tmp_path / "later", changed)
    later = FrozenFeed(path)
    assert feed.digest != later.digest
    prefixes = []
    for name, f, c in (("first", feed, COMMIT), ("second", later, "b" * 40)):
        s = Session(tmp_path / name, f, paired(f, c))
        try:
            at = s.session.open_at + timedelta(minutes=8, seconds=2)
            assert at < last.available_at
            assert s.play(until=at) is None
            if f is later:
                assert scan(path, s.session.session_id, at, s.spec.screen) == scan(
                    f, s.session.session_id, at, s.spec.screen
                )
            prefixes.append(b"".join(s.j.stores.lines()))
            assert b'"kind":"FILL"' in prefixes[-1] and b'"kind":"FINAL"' not in prefixes[-1]
            with pytest.raises(ValueError):
                finalize(s)
        finally:
            s.close()
    assert prefixes[0] == prefixes[1]


def test_restart(tmp_path, feed):
    script = """
import os,sys
from pathlib import Path
from datetime import timedelta
from trading.simulation.replay import Session,paired
from trading.data.storage import FrozenFeed,publish_dataset
from trading.data.synthetic import generate_session
p=Path(sys.argv[1])
f=FrozenFeed(publish_dataset(p/'input',generate_session()))
s=Session(p/'restart',f,paired(f,'a'*40))
s.play(until=s.session.open_at+timedelta(minutes=3,seconds=2))
assert s.j.db.execute('SELECT count(*) FROM activations').fetchone()[0]==2
os._exit(73)
"""
    assert subprocess.run([sys.executable, "-c", script, str(tmp_path)]).returncode == 73
    logs = []
    f = FrozenFeed(next((tmp_path / "input").rglob("manifest.json")).parent)
    for name in ("restart", "control"):
        s = Session(tmp_path / name, f, paired(f, COMMIT), resume=name == "restart")
        try:
            if name == "control":
                s.play(until=s.session.open_at + timedelta(minutes=3, seconds=2))
                s.j.reconcile()
            assert s.play()["result"] == "COMPLETE"
            logs.append(b"".join(s.j.stores.lines()))
        finally:
            s.close()
    assert logs[0] == logs[1]


def test_anchor_uses_current_session_when_ids_sort_backwards(tmp_path):
    data = generate_session()
    names = {"paired-5": "paired-9", "paired-6": "paired-10"}

    def rename(item):
        return item.model_copy(update={"session_id": names[item.session_id]})

    data = replace(
        data,
        sessions=tuple(map(rename, data.sessions)),
        candles=tuple(c.model_copy(update={"context": rename(c.context)}) for c in data.candles),
    )
    feed = FrozenFeed(publish_dataset(tmp_path / "data", data))
    s = Session(tmp_path / "run", feed, paired(feed, COMMIT))
    try:
        assert s.session.session_id == "paired-10"
        s.play(until=s.session.open_at + timedelta(minutes=3, seconds=3))
        assert [
            json.loads(v)["reason"] for (v,) in s.j.db.execute("SELECT verdict FROM decisions")
        ] == ["AUTHORIZED", "AUTHORIZED"]
    finally:
        s.close()


@pytest.mark.parametrize(
    "clock,reason",
    [
        ({"latency_us": 10_000_000}, "TTL"),
        ({"latency_us": 10_000_001}, "TTL"),
        ({"cadence_seconds": 5, "latency_us": 5_000_000}, "cadence"),
        ({"lag_us": 59_000_000}, "snapshot"),
    ],
)
def test_impossible_activation_rejected_before_creation(tmp_path, feed, clock, reason):
    p = paired(feed, COMMIT)
    run = p.run.model_copy(update={"clock": p.run.clock.model_copy(update=clock)})
    root = tmp_path / "invalid"
    with pytest.raises(ValueError, match=reason):
        Session(root, feed, replace(p, run=run))
    assert not root.exists()


@pytest.mark.parametrize("latency", [0, 9_999_999])
def test_valid_activation_boundaries(tmp_path, feed, latency):
    p = paired(feed, COMMIT)
    clock = p.run.clock.model_copy(update={"latency_us": latency})
    s = Session(tmp_path, feed, replace(p, run=p.run.model_copy(update={"clock": clock})))
    try:
        s.play(until=s.session.open_at + timedelta(minutes=3, seconds=2, microseconds=latency))
        assert [
            json.loads(v)["reason"] for (v,) in s.j.db.execute("SELECT verdict FROM decisions")
        ] == ["AUTHORIZED", "AUTHORIZED"]
        assert not s.j.db.execute("SELECT 1 FROM activations").fetchone()
    finally:
        s.close()


def test_mixed_activation_windows_keep_viable_ticks(tmp_path, feed):
    p = paired(feed, COMMIT)
    # Decisions at :59 expire at activation. Those at :29 can still activate.
    clock = p.run.clock.model_copy(update={"cadence_seconds": 30, "lag_us": 29_000_000})
    s = Session(tmp_path, feed, replace(p, run=p.run.model_copy(update={"clock": clock})))
    try:
        s.play(until=s.session.open_at + timedelta(minutes=3, seconds=30))
        reasons = [
            json.loads(v)["reason"]
            for (v,) in s.j.db.execute("SELECT verdict FROM decisions ORDER BY seq")
        ]
        assert reasons[-2:] == ["AUTHORIZED", "AUTHORIZED"]
    finally:
        s.close()


def test_profiles(tmp_path, feed):
    p = paired(feed, COMMIT)
    assert p.run.experiment != paired(feed, COMMIT, fees="B").run.experiment
    with pytest.raises(ValueError, match="capability"):
        Session(
            tmp_path / "disabled", feed, p, capabilities=LOCAL.model_copy(update={"short": False})
        )
    with pytest.raises(ValueError, match="profile"):
        Session(tmp_path / "invalid", feed, replace(p, stress_fraction=D("0.25")))


def test_repeat_and_seal(tmp_path, feed):
    p = paired(feed, "b" * 40)
    s = Session(tmp_path, feed, p)
    try:
        s.play()
        assert (
            sha256(b"".join(s.j.stores.lines())).hexdigest()
            == (GOLD / "replay.sha256").read_text().split()[1]
        )
    finally:
        s.close()
    with pytest.raises(ValueError, match="checkpoint"):
        Session(tmp_path, feed, p, resume=True)


def test_seal_requires_exact_venue_schedule(tmp_path, feed):
    s = Session(tmp_path, feed, paired(feed, COMMIT))
    try:
        while (at := s.next_at()) is not None:
            s.step(at)
        db = s.j.venue.db
        for change in (
            "DELETE FROM evaluations WHERE rowid=1",
            "UPDATE evaluations SET cutoff='wrong' WHERE rowid=1",
            "UPDATE slots SET instrument='unexpected' WHERE rowid=1",
            "DELETE FROM slots WHERE rowid=1",
        ):
            db.execute("SAVEPOINT damage")
            assert db.execute(change).rowcount == 1
            with pytest.raises(ValueError, match="Venue schedule mismatch"):
                finalize(s)
            assert s.j.db.execute("SELECT final FROM driver").fetchone()[0] == 0
            db.execute("ROLLBACK TO damage")
            db.execute("RELEASE damage")
        assert finalize(s)["result"] == "COMPLETE"
    finally:
        s.close()


def assert_blocked_activations(s, reason):
    expected = {
        r[0]
        for r in s.j.db.execute(
            "SELECT projected FROM research WHERE at=(SELECT max(at) FROM research)"
        )
    }
    assert len(expected) == 2
    events = [json.loads(line)["payload"] for line in s.j.stores.lines()]
    blocked = [
        e["decision"]
        for e in events
        if e["kind"] == "VERDICT" and e["state"] == "BLOCKED" and e["reason"] == reason
    ]
    assert sorted(blocked) == sorted(expected)
    records = s.j.db.execute("SELECT proposal,verdict FROM decisions").fetchall()
    assert len(records) == 2
    for proposal, verdict in records:
        assert json.loads(proposal)["decision_key"] in expected
        assert json.loads(verdict)["reason"] == reason
        assert not json.loads(verdict)["allowed"]


@pytest.mark.parametrize("phase", ["activation", "held"])
def test_scanner_failure_preserves_deadlines(tmp_path, feed, monkeypatch, phase):
    from trading.simulation import replay

    spec = paired(feed, COMMIT)
    s = Session(tmp_path, feed, spec)
    try:
        start = s.session.open_at
        if phase == "held":
            s.play(until=start + timedelta(minutes=6, seconds=2))
            assert [s.j.position(key) for key in s.symbols] == [-4, 4]
        else:
            s.play(until=start + timedelta(minutes=3, seconds=2))
            assert s.j.db.execute("SELECT count(*) FROM activations").fetchone()[0] == 2
        calls = []

        def fail(*args, **kwargs):
            calls.append(True)
            raise RuntimeError("fixture scanner unavailable")

        monkeypatch.setattr(replay, "scan", fail)
        s.play(until=start + timedelta(minutes=8))
        assert calls == [True]
        assert s.j.db.execute("SELECT count(*) FROM activations").fetchone()[0] == 0
    finally:
        s.close()
    s = Session(tmp_path, feed, spec, resume=True)
    try:
        if phase == "activation":
            assert_blocked_activations(s, "SCANNER_FAILURE")
        result = s.play()
        assert calls == [True]
        assert result["slots"] == 48 and result["open"] == {}
        assert result["trades"] == (4 if phase == "held" else 0)
        assert result["result"] == "INCOMPLETE_CRITICAL"
        assert "SCANNER_FAILURE" in result["issues"]
        events = [json.loads(line)["payload"] for line in s.j.stores.lines()]
        assert sum(e.get("code") == "SCANNER_FAILURE" for e in events) == 1
    finally:
        s.close()


def test_capacity_overflow_at_activation(tmp_path, feed, monkeypatch):
    from trading.simulation.batch import monitors

    s = Session(tmp_path, feed, paired(feed, COMMIT))
    try:
        s.play(until=s.session.open_at + timedelta(minutes=3, seconds=2))
        assert s.j.db.execute("SELECT count(*) FROM activations").fetchone()[0] == 2
        plan = monitors(2, (*s.symbols, "syn:GAMMA"))
        monkeypatch.setattr(s.j, "plan", lambda: plan)
        monkeypatch.setattr(s, "view", lambda: pytest.fail("Scanner ran during overflow"))
        s.step(s.next_at())
        assert not s.j.db.execute("SELECT 1 FROM activations").fetchone()
        assert not s.j.db.execute("SELECT 1 FROM outbox").fetchone()
        assert_blocked_activations(s, "SCAN_SKIPPED_CAPACITY")
        assert s.j.db.execute("SELECT code FROM blocks").fetchone()[0] == "CAPACITY_EXCEEDED"
        assert s.j.db.execute(
            "SELECT symbol FROM control_log WHERE reason='SCAN_SKIPPED_CAPACITY'"
        ).fetchone()[0] == ",".join(plan.instruments)
    finally:
        s.close()


def test_working_timeout_precedes_late_delivery(tmp_path, feed):
    p = paired(feed, COMMIT)
    limits = p.limits.model_copy(update={"working_delay_us": 70_000_000})
    p = replace(p, limits=limits)
    run = p.run.model_copy(update={"risk_profile": p.profiles()[0]})
    s = Session(tmp_path, feed, replace(p, run=run))
    try:
        while not s.j.db.execute("SELECT 1 FROM cover").fetchone():
            s.step(s.next_at())
        working = s.j.now + timedelta(microseconds=s.clock.order_us)
        deadline = working + timedelta(microseconds=s.clock.max_delivery_us)
        s.play(until=deadline)
        assert not s.j.db.execute("SELECT 1 FROM observed WHERE kind='COVERAGE_FAILURE'").fetchone()
        assert s.next_at() == deadline + timedelta(microseconds=1)
        s.step(s.next_at())
        assert s.j.db.execute("SELECT 1 FROM observed WHERE kind='COVERAGE_FAILURE'").fetchone()
    finally:
        s.close()


def test_intraday_revocation_cancels_only_forbidden_entry(tmp_path):
    from trading.domain.reference import Eligibility
    from trading.simulation.stores import stamp

    data = generate_session()
    start = data.sessions[-1].open_at
    change = start + timedelta(seconds=210)
    revoked = data.eligibility[0].model_copy(
        update=dict(available_at=change, effective_from=change, short=Eligibility.INELIGIBLE)
    )
    data = replace(data, eligibility=(*data.eligibility, revoked))
    feed = FrozenFeed(publish_dataset(tmp_path / "data", data))
    s = Session(tmp_path / "run", feed, paired(feed, COMMIT))
    try:
        report = s.play()
        assert report["result"] == "COMPLETE"
        assert report["trades"] == 2
        assert s.j.db.execute(
            "SELECT at FROM control_log WHERE symbol='syn:ALPHA' "
            "AND reason='ENTRY_ELIGIBILITY_REVOKED'"
        ).fetchone()[0] == stamp(start + timedelta(seconds=242))
        order = s.j.venue.db.execute(
            """SELECT cancel_at,filled FROM orders
            WHERE json_extract(body,'$.instrument_id')='syn:ALPHA'"""
        ).fetchone()
        assert tuple(order) == (stamp(start + timedelta(seconds=243)), 0)
        assert {
            record.instrument
            for record in map(parse_line, s.j.stores.lines())
            if record.payload.kind == "FILL"
        } == {"syn:BETA"}
    finally:
        s.close()


@pytest.mark.parametrize("minute,missing", [(10, True), (10, False), (15, True)])
def test_exit_slot_quality_in_final(tmp_path, minute, missing):
    # At minute 10 the stop is working. At minute 15 the deadline reduction is due.
    data = generate_session()
    start = data.sessions[-1].open_at + timedelta(minutes=minute)
    rows = []
    for c in data.candles:
        if c.instrument_id == "syn:ALPHA" and c.start_at == start:
            if missing:
                continue
            c = c.model_copy(update={"volume": 0})
        rows.append(c)
    feed = FrozenFeed(publish_dataset(tmp_path / "data", replace(data, candles=tuple(rows))))
    s = Session(tmp_path / "run", feed, paired(feed, COMMIT))
    try:
        report = s.play()
        final = parse_line(list(s.j.stores.lines())[-1]).payload
        assert (
            final.result == report["result"] == ("QUALIFIED_EXIT_DATA" if missing else "COMPLETE")
        )
        assert not report["open"]
        if missing:
            expected = dict(
                schema_version=1, instrument="syn:ALPHA", start=start, quality="MISSING"
            )
            assert report["missed_exits"] == [expected]
            assert final.missed_exits[0].model_dump() == expected
        else:
            assert not final.missed_exits
    finally:
        s.close()


@pytest.mark.parametrize(
    "case,daily,drawdown,recover,result,controls",
    [
        ("base", 20, 500, False, "COMPLETE", ["LOSS_CAP"]),
        ("base", 500, 20, True, "COMPLETE", ["DRAWDOWN_CAP"]),
        ("outage", 20, 20, False, "QUALIFIED_UNRESOLVED_BAND", ["LOSS_CAP", "DRAWDOWN_CAP"]),
        ("lock", 20, 20, False, "INCOMPLETE_CRITICAL", ["LOSS_CAP", "DRAWDOWN_CAP"]),
    ],
)
def test_cap_controls_preserve_integrity(
    tmp_path, case, daily, drawdown, recover, result, controls
):
    data = generate_session()
    # Both entries have filled. A nine-rupee gap costs the four-share short 36.
    gap = data.sessions[-1].open_at + timedelta(minutes=11)
    candles = tuple(
        c.model_copy(update=dict(open=D(109), high=D("109.10"), low=D("108.90"), close=D(109)))
        if c.instrument_id == "syn:ALPHA"
        and (c.start_at == gap or (not recover and c.start_at > gap))
        else c
        for c in data.candles
    )
    feed = FrozenFeed(publish_dataset(tmp_path / "data", replace(data, candles=candles)))
    p = paired(feed, COMMIT, case=case, fees="OFF")
    policy = p.policy.model_copy(update=dict(daily_cap=D(daily), drawdown_cap=D(drawdown)))
    p = replace(p, policy=policy)
    run = p.run.model_copy(update={"risk_profile": p.profiles()[0]})
    s = Session(tmp_path / "run", feed, replace(p, run=run))
    try:
        report = s.play()
        final = parse_line(list(s.j.stores.lines())[-1]).payload
        assert final.result == report["result"] == result
        assert report["controls"] == controls == list(final.controls)
        assert final.evidence == (sha256(canonical(report)).hexdigest(),)
        assert report["issues"] == []
        assert report["balance"]["finalized"]
        assert report["balance"]["equity"] == (10000 if recover else 9964)
        assert report["open"] == ({"syn:ALPHA": -4} if case == "lock" else {})
    finally:
        s.close()


@pytest.mark.parametrize("unresolved", [False, True])
def test_loss_cap_does_not_mask_other_blocks(tmp_path, feed, unresolved):
    p = paired(feed, COMMIT)
    # A fixed session charge creates the audit's 520 loss against a 500 cap.
    policy = p.policy.model_copy(update=dict(fixed=D(520), drawdown_cap=D(1000)))
    p = replace(p, policy=policy)
    risk, fees, _ = p.profiles()
    run = p.run.model_copy(update=dict(risk_profile=risk, fee_profile=fees))
    s = Session(tmp_path, feed, replace(p, run=run))
    try:
        while (at := s.next_at()) is not None:
            s.step(at)
        if unresolved:
            with s.j.write():
                s.j.block("SIGN_FLIP")
        report = finalize(s)
        assert report["result"] == ("INCOMPLETE_CRITICAL" if unresolved else "COMPLETE")
        assert report["issues"] == (["blocked"] if unresolved else [])
        assert report["controls"] == ["LOSS_CAP"]
        assert report["trades"] == 0
        assert report["balance"]["equity"] == 9480
        assert report["balance"]["daily_loss"] == 520
        assert report["balance"]["finalized"] == (not unresolved)
    finally:
        s.close()


@pytest.mark.parametrize(
    "case,missing_band,expected",
    [("base", False, D("39.80")), ("lock", False, D("79.80")), ("lock", True, None)],
)
def test_residual_long_stress(tmp_path, feed, case, missing_band, expected):
    scenario = paired(feed, COMMIT, case=case)
    *others, beta = scenario.market.bands
    session = scenario.market.session
    lock = session.open_at + timedelta(minutes=10)
    bands = (
        *others,
        beta.model_copy(update={"until": lock}),
        beta.model_copy(
            update={
                "published": lock,
                "effective": lock,
                "sell_locked": True,
                "lower": D("140.05"),
                "until": session.close_at - timedelta(minutes=1) if missing_band else beta.until,
            }
        ),
    )
    market = scenario.market.model_copy(update={"bands": bands})
    s = Session(tmp_path, feed, replace(scenario, market=market))
    try:
        report = s.play()
        final = parse_line(list(s.j.stores.lines())[-1]).payload
        assert report["open"] == (
            {"syn:ALPHA": -4, "syn:BETA": 4} if case == "lock" else {"syn:BETA": 4}
        )
        assert report["result"] == final.result == "INCOMPLETE_CRITICAL"
        assert s.j.mark_for("syn:BETA") == (D(150), not missing_band)
        assert report["stress"] == final.stress == expected
        assert final.evidence == (sha256(canonical(report)).hexdigest(),)
        assert report["balance"]["realized"] == 0
    finally:
        s.close()


def test_partial_residual_stress_uses_current_band(tmp_path, feed, monkeypatch):
    scenario = paired(feed, COMMIT)
    alpha, beta = scenario.market.bands
    change = scenario.market.session.open_at + timedelta(minutes=10)
    # The next lower band has been announced, but is not effective yet.
    later = beta.model_copy(update={"effective": change, "lower": D(145)})
    market = scenario.market.model_copy(update={"bands": (alpha, beta, later)})
    s = Session(tmp_path, feed, replace(scenario, market=market))
    try:
        s.play(until=s.session.open_at + timedelta(minutes=6, seconds=2))
        balance = s.j.balance()
        exposure, stress, _ = verify(s, balance)
        assert exposure == {"syn:ALPHA": -4, "syn:BETA": 4}
        assert stress == D(80)
        mark_for = s.j.mark_for
        for value in ((None, False), (D(150), False)):

            def mark(symbol, value=value):
                return value if symbol == "syn:BETA" else mark_for(symbol)

            monkeypatch.setattr(s.j, "mark_for", mark)
            assert verify(s, balance)[1] is None
        monkeypatch.setattr(s.j, "mark_for", mark_for)
        monkeypatch.setattr(s.j, "market", market.model_copy(update={"bands": (alpha,)}))
        assert verify(s, balance)[1] is None
        for floor, expected in [(150, D(40)), (151, None)]:
            revised = beta.model_copy(update={"lower": D(floor), "previous": D(floor)})
            monkeypatch.setattr(
                s.j, "market", market.model_copy(update={"bands": (alpha, revised)})
            )
            assert verify(s, balance)[1] == expected
    finally:
        s.close()


def test_cross_symbol_change_requires_fresh_decision(tmp_path):
    from trading.domain.reference import Eligibility

    data = generate_session()
    start = data.sessions[-1].open_at
    change = start + timedelta(minutes=3, seconds=3)
    revoked = data.eligibility[0].model_copy(
        update=dict(available_at=change, effective_from=change, short=Eligibility.INELIGIBLE)
    )
    data = replace(data, eligibility=(*data.eligibility, revoked))
    feed = FrozenFeed(publish_dataset(tmp_path / "data", data))
    s = Session(tmp_path / "run", feed, paired(feed, COMMIT))
    try:
        s.play(until=change)
        records = s.j.db.execute("SELECT proposal,verdict FROM decisions").fetchall()
        assert {json.loads(p)["instrument_id"]: json.loads(v)["reason"] for p, v in records} == {
            "syn:ALPHA": "ENTRY_BLOCKED",
            "syn:BETA": "SCREEN_CHANGED",
        }
        assert not s.j.db.execute("SELECT 1 FROM outbox").fetchone()
        assert not s.j.db.execute("SELECT 1 FROM claims").fetchone()
        s.play(until=change + timedelta(minutes=1))
        assert [o.instrument_id for _, o in s.j.orders(purpose="ENTRY")] == ["syn:BETA"]
    finally:
        s.close()


def test_profitable_locked_short_stresses_from_mark(tmp_path):
    data = generate_session()
    change = data.sessions[-1].open_at + timedelta(minutes=11)
    rows = tuple(
        c.model_copy(update=dict(open=D(95), high=D(95), low=D(95), close=D(95)))
        if c.instrument_id == "syn:ALPHA" and c.start_at >= change
        else c
        for c in data.candles
    )
    feed = FrozenFeed(publish_dataset(tmp_path / "input", replace(data, candles=rows)))
    session = Session(tmp_path / "short", feed, paired(feed, COMMIT, case="lock"))
    try:
        report = session.play()
        final = parse_line(list(session.j.stores.lines())[-1]).payload
        (item,) = final.stress_components
        assert item.quantity == -4 and item.opening_notional == 400
        assert item.mark == 95 and item.adverse_price == 110
        assert item.from_opening == 40
        assert item.from_mark == report["stress"] == final.stress == 60
        assert report["stress_components"] == [item.model_dump()]
        assert report["balance"]["stress"] is None
        assert report["balance"]["stress_basis"] == "LIVE_ORDER_RISK_WITH_FEES"
        assert final.stress_basis == "MARK_TO_ADVERSE_PRICE"
    finally:
        session.close()


def test_outage_and_missed_exit_keep_both_qualifiers(tmp_path):
    data = generate_session()
    start = data.sessions[-1].open_at + timedelta(minutes=15)
    rows = tuple(c for c in data.candles if (c.instrument_id, c.start_at) != ("syn:BETA", start))
    feed = FrozenFeed(publish_dataset(tmp_path / "input", replace(data, candles=rows)))
    session = Session(tmp_path / "mixed", feed, paired(feed, COMMIT, case="outage"))
    try:
        report = session.play()
        final = parse_line(list(session.j.stores.lines())[-1]).payload
        assert final.result == report["result"] == "QUALIFIED_EXIT_DATA"
        assert (
            report["qualifiers"]
            == list(final.qualifiers)
            == ["QUALIFIED_UNRESOLVED_BAND", "QUALIFIED_EXIT_DATA"]
        )
        assert final.missed_exits[0].instrument == "syn:BETA"
    finally:
        session.close()


def test_explicit_rms_charge_is_booked_once(tmp_path, feed):
    scenario = paired(feed, COMMIT, rms_charge=D("7.25"))
    assert scenario.run.experiment != paired(feed, COMMIT).run.experiment
    session = Session(tmp_path, feed, scenario)
    try:
        session.play(until=session.session.open_at + timedelta(seconds=362))
        session.j.intervene("syn:ALPHA", D(101))
        session.j.reconcile()
        report = session.play()
        final = parse_line(list(session.j.stores.lines())[-1]).payload
        assert final.result == "QUALIFIED_RMS"
        assert final.external_actions[0].charge == D("7.25")
        assert report["balance"]["fees"] == D("31.21")
        assert report["balance"]["equity"] == D("9964.79")
    finally:
        session.close()
