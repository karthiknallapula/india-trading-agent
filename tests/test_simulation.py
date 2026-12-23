import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain.reference import Eligibility
from trading.execution.contracts import AuthorizedOrder, BrokerSnapshot, LookupResult
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec
from trading.research.strategy import StrategyRegistry, StrategyState, StrategyVersion, rsi_fixture
from trading.simulation.batch import Batch, EntryCheck, monitors
from trading.simulation.clock import Clock, VirtualClock, Work, first_bar, ordered
from trading.simulation.events import Incident, parse_line, recovery_only, schemas
from trading.simulation.provenance import capture
from trading.simulation.run import RunSpec, client_ref, entry_id, fact_key

A, B = "syn:ALPHA", "syn:BETA"
T = datetime(2026, 1, 7, 3, 45, tzinfo=UTC)
SEC = timedelta(seconds=1)
US = timedelta(microseconds=1)
M = 60 * SEC
K = "a" * 64
GOLD = Path(__file__).parent / "golden"
S = FeatureSpec(minutes=1, name="rsi", period=2)


def config(commit="a"):
    return RunSpec(
        scope="run",
        strategy=StrategyVersion(
            name="fixture", version="v1", source_commit=commit * 40, features=(S,), ttl_seconds=10
        ),
        screen=ScanConfig(
            version="screen-v1",
            min_volume=1,
            min_turnover=Decimal(0),
            min_range_fraction=Decimal(0),
            capacity=2,
            specs=(S,),
        ),
        clock=Clock(),
        initial_cash="250",
        seed=42,
        risk_profile=K,
        fee_profile=K,
        venue_profile=K,
        calendar_policy="v1",
        reference_policy="v1",
        algorithm="indicators-v1",
        ttl_us=200_000_000,
        reconcile_timeout_us=1000000,
    )


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    d = generate_synthetic(extended=True)
    b = d.eligibility[1].model_copy(
        update={"short": Eligibility.ELIGIBLE, "short_research_screen": Eligibility.ELIGIBLE}
    )
    return publish_dataset(
        tmp_path_factory.mktemp("batch"), replace(d, eligibility=(d.eligibility[0], b))
    )


def decisions(path, run, seconds=182):
    at = T + seconds * SEC
    scan1 = scan(path, "extended-7", at, run.screen)
    r = StrategyRegistry()
    r.register(run.strategy, rsi_fixture)
    for row in scan1.rows:
        state = StrategyState(instrument_id=row.instrument_id, state_version="flat", position=None)
        (c,) = r.evaluate(scan1, state, at)
        keys = run.project(
            c,
            state=state,
            screen_key=scan1.screen_key,
            session_id=scan1.session_id,
            snapshot_key=row.snapshot.snapshot_key,
        )
        yield keys, (c, row.snapshot, state)


def test_batch(path):
    run = config()
    at = T + 183 * SEC
    view = scan(path, "extended-7", at, run.screen)
    entries = tuple(
        EntryCheck(candidate=c, original=s, state=st, state_as_of=at)
        for _, (c, s, st) in decisions(path, run)
    )
    batch = Batch(report=view, strategy=run.strategy, at=at, entries=entries[::-1])
    assert scan(path, "extended-7", at, run.screen, pending=(A,)).screen_key != view.screen_key
    for budget, stop, expected in [
        (2, False, "AUTHORIZED"),
        (1, False, "INSUFFICIENT_MARGIN"),
        (2, True, "HALTED"),
    ]:
        reserved = []

        def reserve(c, reserved=reserved, budget=budget):
            if len(reserved) >= budget:
                return "INSUFFICIENT_MARGIN"
            reserved.append(c.instrument_id)

        results = batch.check(
            run.clock,
            halted=lambda _, stop=stop, reserved=reserved: stop and bool(reserved),
            reserve=reserve,
        )
        assert reserved[0] == A and results[0].allowed and results[1].reason == expected
        assert reserved == ([A, B] if expected == "AUTHORIZED" else [A])


def test_projection(path):
    # Same semantic configuration across a README-only revision.
    for seconds in (182, 180):
        a = list(decisions(path, config(), seconds))
        b = list(decisions(path, config("b"), seconds))
        assert a[0][1][0].decision_key != b[0][1][0].decision_key
        assert [k for k, _ in a] == [k for k, _ in b]
        assert bool(a[0][0].signal) == (seconds == 182)
    assert config().experiment == config("b").experiment
    assert config().experiment != config().model_copy(update={"fee_profile": "b" * 64}).experiment


def test_schedule():
    _, split, session = generate_synthetic(extended=True).sessions
    c = Clock()
    assert next(c.schedule(session)) == T + 62 * SEC
    day = T - timedelta(days=1)
    assert c.deadlines(split) == tuple(day + i * M for i in (83, 88, 96))
    t = day + 47 * M + 2 * SEC
    assert all(c.accepts(split, t, k) for k in ("PROTECT", "CANCEL", "REDUCE"))
    assert not c.accepts(split, t, "ENTRY")
    assert first_bar(split, c.lifecycle(t).working) == day + 60 * M
    assert not c.accepts(split, day + 83 * M, "ENTRY")
    assert first_bar(session, T + 12 * M) == T + 12 * M
    assert first_bar(session, T + 12 * M + US) == T + 13 * M
    for delta in [-US, 0 * US, US]:
        cancel = c.cancel_effective(T + 14 * M - SEC + delta)
        assert (first_bar(session, T + 13 * M, cancel=cancel) is not None) == (delta >= 0 * US)
    assert first_bar(session, T, trigger_end=T + 16 * M) == T + 16 * M
    assert c.cutoff(T + 16 * M) == T + 16 * M + 2 * SEC


def test_lifecycle():
    for delay in (0, 60_000_000):
        x = Clock().lifecycle(T, delay)
        assert x.working == T + SEC
        assert x.coverage(x.ack, working_observed=False) == "PENDING"
        assert x.coverage(x.verified, working_observed=True) == "VERIFIED"
        assert x.coverage(x.overdue_after + US, working_observed=False) == "OVERDUE"
    assert Clock(order_us=0).lifecycle(T).working == T
    with pytest.raises(ValueError):
        Clock().lifecycle(T.replace(tzinfo=None))


def test_clock_order():
    fact = Work(
        at=T,
        phase=1,
        substep=0,
        priority=4,
        source="market",
        fact=fact_key(T, A, "band", T, 0),
        instrument=A,
        cause=K,
    )
    rms = Work(
        at=T,
        phase=1,
        substep=1,
        priority=0,
        source="control",
        economic_seq=1,
        instrument=A,
        cause=K,
    )
    later = Work(
        at=T + M,
        phase=1,
        substep=0,
        priority=1,
        source="market",
        fact=fact_key(T + M, A, "bar", T, 1),
        instrument=A,
        cause=K,
    )
    assert ordered([later, rms, fact])[:2] == ordered([fact, rms])
    with pytest.raises(ValueError):
        ordered([fact, fact])
    q = VirtualClock(max_passes=2)
    for w in [later, rms, fact]:
        q.push(w)
    assert q.pop() == fact
    q.respond(rms)
    assert q.pop() == rms
    assert q.pop().pass_no == 1
    with pytest.raises(ValueError):
        q.respond(rms)
    with pytest.raises(ValueError):
        q.push(fact)
    assert q.pop() == later and q.pop() is None


def test_fence_contract():
    s = BrokerSnapshot(
        outcome="OK",
        registered_epoch=2,
        settled_through=T,
        observed_at=T,
        complete=True,
        cursor=0,
        events=(),
        accepted_refs=(),
        fenced_at=T,
    )
    args = dict(client_ref=client_ref(K), prior_epoch=1)
    for invalid in [
        None,
        s.model_copy(update={"registered_epoch": 1}),
        s.model_copy(update={"complete": False}),
        s.model_copy(update={"accepted_refs": (client_ref(K),)}),
        s.model_copy(update={"fenced_at": None}),
    ]:
        with pytest.raises(ValueError):
            LookupResult(status="ABSENT_FENCED", snapshot=invalid, **args)
    r = LookupResult(status="ABSENT_FENCED", snapshot=s, **args)
    assert r.recovery("ENTRY") == "CLOSE_NOT_ACCEPTED"
    assert r.recovery("PROTECT") == "REVALIDATE_RESIDUAL"
    assert LookupResult(status="ABSENT_UNPROVEN", **args).recovery("ENTRY") == "HOLD_UNKNOWN"


def test_contract():
    v = AuthorizedOrder(
        intent_id=K,
        client_ref=client_ref(K),
        scope="run",
        instrument_id=A,
        session_id="s",
        owner_epoch=1,
        purpose="ENTRY",
        side="BUY",
        order_type="LIMIT",
        quantity=10,
        limit="100",
        child_trigger="99",
        child_limit="98.90",
        reserve_id=K,
        policy="v1",
        expires_at=T,
    )
    for change in [
        dict(order_type="MARKET"),
        dict(segment="FO"),
        dict(child_trigger="100"),
        dict(quantity=0),
        dict(limit=100.0),
        dict(client_ref="S" + "B" * 23),
    ]:
        with pytest.raises(ValueError):
            AuthorizedOrder.model_validate(v.model_dump() | change)


def test_blocks():
    assert monitors(2, (A, B), (A, "syn:C")).reason == "SCAN_SKIPPED_CAPACITY"
    assert monitors(2, (A, B), (A,)).reason is None
    with pytest.raises(ValueError):
        Incident(
            kind="INCIDENT",
            code="SIGN_FLIP",
            scope="INSTRUMENT",
            release="CLEAR",
            transition="OPEN",
            evidence=(),
            unresolved=1,
        )
    for changed in (True, False):
        assert (
            recovery_only(
                reconcile_only=True, same_instant=True, cleared=True, affected_work=changed
            )
            != changed
        )


def test_provenance(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)

    git("init", "-q")
    (tmp_path / "uv.lock").write_text("fixture")
    git("add", "uv.lock")
    git(
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "user.name=Fixture",
        "commit",
        "-qm",
        "initial",
    )
    src = capture(tmp_path)
    src.require(src.head)
    with pytest.raises(ValueError):
        src.require("f" * 40)
    (tmp_path / "extra.py").write_text("dirty")
    with pytest.raises(ValueError):
        capture(tmp_path).require(src.head)


def test_wire_bytes():
    from trading.simulation.run import order_id

    lines = (GOLD / "contracts.jsonl").read_bytes().splitlines(keepends=True)
    assert len(lines) == 5
    decision, verdict, ack, working, incident = map(parse_line, lines)
    assert [r.seq for r in (decision, verdict, ack, working, incident)] == list(range(1, 6))
    assert verdict.payload.reason == "AUTHORIZED"
    assert ack.intent == entry_id(K, "b" * 64)
    assert ack.order == order_id(ack.intent)
    assert ack.pass_no == 1 and working.pass_no == 0
    life = Clock().lifecycle(verdict.at)
    assert ack.at == life.ack and working.at == life.verified
    assert incident.payload.code == "CAPACITY_EXCEEDED"
    with pytest.raises(ValueError):
        parse_line(lines[0].replace(b"ENTER_SHORT", b"ENTER_SHORT "))
    with pytest.raises(ValueError):
        parse_line(lines[1].replace(b'"id":"', b'"id":"0'))
    with pytest.raises(ValueError):
        parse_line(lines[2].replace(b'"100"', b'"100.00"'))
    assert len(schemas()["oneOf"]) == 14


def test_time_vectors():
    _, split, session = generate_synthetic(extended=True).sessions
    c = Clock()
    rows = []
    for delta in [-US, 0 * US, US]:
        end = T + 14 * M
        cancel = c.cancel_effective(end - SEC + delta)
        rows.append(
            {
                "case": "S3-01",
                "delta_us": delta // US,
                "eligible": first_bar(session, end - M, cancel=cancel) is not None,
            }
        )
    for delay in [0, 1000000]:
        child = Clock(order_us=delay).lifecycle(T + 11 * M)
        rows.append(
            {
                "case": "S3-09",
                "delay_us": delay,
                "first_minute": (first_bar(session, child.working) - T) // M,
            }
        )
    start = split.open_at
    child = c.lifecycle(start + 47 * M + 2 * SEC)
    rows.append({"case": "S3-14", "deadlines": [(i - start) // M for i in c.deadlines(split)]})
    rows.append(
        {
            "case": "S3-24",
            "first_minute": (first_bar(split, child.working) - start) // M,
            "entry": c.accepts(split, child.working, "ENTRY"),
        }
    )
    rows.append(
        {
            "case": "S3-28",
            "ack": child.coverage(child.ack, working_observed=False),
            "working": child.coverage(child.verified, working_observed=True),
        }
    )
    from trading.simulation.events import canonical

    assert b"".join(map(canonical, rows)) == (GOLD / "clock.jsonl").read_bytes()


def test_staged_vectors(path):
    from trading.simulation.events import canonical

    run = config()
    checks = list(decisions(path, run))
    rows = [dict(case="S3-04", same=run.experiment == config("b").experiment)]
    rows.append(
        dict(case="S3-06", event_count=len((GOLD / "contracts.jsonl").read_bytes().splitlines()))
    )
    rows.append(dict(case="S3-19", result=monitors(2, (A, B, "syn:C")).reason))
    rows.append(
        dict(
            case="S3-20",
            outcome=LookupResult(
                status="UNKNOWN", client_ref=client_ref(K), prior_epoch=1
            ).recovery("ENTRY"),
        )
    )
    rows.append(dict(case="S3-22", band=fact_key(T, A, "band", T, 0)))
    at = T + 183 * SEC
    batch = Batch(
        report=scan(path, "extended-7", at, run.screen),
        strategy=run.strategy,
        at=at,
        entries=tuple(
            EntryCheck(candidate=c, original=s, state=st, state_as_of=at)
            for _, (c, s, st) in reversed(checks)
        ),
    )
    results = batch.check(
        run.clock,
        halted=lambda _: False,
        reserve=lambda c: None if c.instrument_id == A else "INSUFFICIENT_MARGIN",
    )
    rows.append(dict(case="S3-23", results=[v.reason for v in results]))
    block = Incident(
        kind="INCIDENT",
        code="UNKNOWN_WRITE",
        scope="RUN",
        release="CLEAR",
        transition="OPEN",
        evidence=(),
        unresolved=10,
    )
    rows.append(
        dict(
            case="S3-25",
            scope=block.scope,
            release=block.release,
            recovery_only=recovery_only(
                reconcile_only=True, same_instant=True, cleared=False, affected_work=False
            ),
        )
    )
    assert b"".join(map(canonical, rows)) == (GOLD / "policy.jsonl").read_bytes()


def test_future_fact_preserves_projection(path, tmp_path):
    data = generate_synthetic(extended=True)
    b = data.eligibility[1].model_copy(
        update={"short": Eligibility.ELIGIBLE, "short_research_screen": Eligibility.ELIGIBLE}
    )
    future = b.model_copy(update={"available_at": T + 4 * M, "short": Eligibility.INELIGIBLE})
    changed = publish_dataset(tmp_path, replace(data, eligibility=(future, b, data.eligibility[0])))
    left = list(decisions(path, config()))
    right = list(decisions(changed, config("b")))
    assert [x for x, _ in left] == [x for x, _ in right]
    assert left[0][1][1].manifest_hash != right[0][1][1].manifest_hash
    assert (
        scan(changed, "extended-7", T + 4 * M, config().screen).screen_key
        != scan(path, "extended-7", T + 4 * M, config().screen).screen_key
    )


def test_wire_rejects_noncausal_and_bad_fill():
    from trading.simulation.events import Fill

    with pytest.raises(ValueError):
        Fill(kind="FILL", quantity=2, price="99", evidence=K, cumulative=1)
    r = parse_line((GOLD / "contracts.jsonl").read_bytes().splitlines(keepends=True)[2])
    with pytest.raises(ValueError):
        r.model_copy(update={"reported_at": r.at + US}).line()
