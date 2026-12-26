from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain.reference import Direction
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec, build_snapshot
from trading.research.strategy import (
    Candidate,
    StrategyRegistry,
    StrategyState,
    StrategyVersion,
    rsi_fixture,
)
from trading.research.timing import ReplayClock

A, B = "syn:ALPHA", "syn:BETA"
LONG, SHORT = Direction.LONG, Direction.SHORT
S = FeatureSpec(minutes=1, name="rsi", period=2)
F = FeatureSpec(minutes=5, name="rsi", period=1)
T = datetime(2026, 1, 7, 3, 45, tzinfo=UTC)


def version(**kwargs):
    return StrategyVersion(
        **(
            dict(
                name="fixture", version="v1", source_commit="a" * 40, features=(S,), ttl_seconds=90
            )
            | kwargs
        )
    )


def registry(**kwargs):
    r = StrategyRegistry()
    r.register(version(**kwargs), rsi_fixture)
    return r


def state(key=A, position=None):
    return StrategyState(instrument_id=key, position=position, state_version="1")


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("signals"), generate_synthetic(extended=True))


def report(path, seconds=182, specs=(S,), **kwargs):
    return scan(
        path,
        "extended-7",
        T + timedelta(seconds=seconds),
        ScanConfig(
            version="screen-v1",
            min_volume=1,
            min_turnover=Decimal(0),
            min_range_fraction=Decimal(0),
            capacity=2,
            specs=specs,
        ),
        **kwargs,
    )


@pytest.fixture(scope="module")
def early(path):
    return report(path)


def test_short_and_direction_veto(early):
    r = registry()
    (signal,) = r.evaluate(early, state(), early.as_of)
    assert signal.action == "ENTER_SHORT" and signal.evidence[0].value == 0
    assert signal.valid_until == T + timedelta(minutes=4)
    assert (
        Candidate.model_validate_json(signal.model_dump_json()).candidate_id == signal.candidate_id
    )
    assert r.evaluate(early, state(B), early.as_of)[0].reason == "DIRECTION_BLOCKED"
    assert (
        registry(directions=(LONG,)).evaluate(early, state(), early.as_of)[0].reason
        == "DIRECTION_BLOCKED"
    )


def test_joined_long(path):
    data = report(path, 602, (S, F))
    cfg = version(features=(S, F), ttl_seconds=5)
    (result,) = registry(features=(S, F), ttl_seconds=5).evaluate(data, state(), data.as_of)
    assert result.action == "ENTER_LONG" and result.required_intervals == (1, 5)
    assert result.valid_until == data.as_of + timedelta(seconds=5)
    snap = data.rows[0].snapshot
    assert result.current(data.as_of, snap, state(), cfg)
    assert not result.current(result.valid_until, snap, state(), cfg)
    assert not result.current(data.as_of, snap, state(A, LONG), cfg)
    assert not result.current(data.as_of, snap, state(), version())


def test_abstain_and_mismatch(early):
    r = registry()
    t = early.as_of
    assert r.evaluate(early, state(), t + timedelta(seconds=1))[0].reason == "STALE_SCAN"
    assert r.evaluate(early, state(A, LONG), t)[0].reason == "POSITION_MISMATCH"
    assert r.evaluate(early, state("syn:X"), t)[0].reason == "NOT_WATCHED"
    assert registry(features=(F,)).evaluate(early, state(), t)[0].reason == "MISSING_FEATURE"
    feature = early.rows[0].snapshot.features[0]
    assert rsi_fixture((feature, feature.model_copy(update={"value": Decimal(80)}))) is None
    assert rsi_fixture((feature.model_copy(update={"value": Decimal(50)}),)) is None


@pytest.mark.parametrize(
    ("seconds", "position", "expected"), [(182, LONG, "EXIT_LONG"), (602, SHORT, "EXIT_SHORT")]
)
def test_held_exit_only(path, seconds, position, expected):
    data = report(path, seconds, held=(A,))
    t = data.as_of
    r = registry()
    s = state(A, position)
    assert r.evaluate(data, s, t)[0].reason == "NO_SNAPSHOT"
    snap = build_snapshot(path, A, "extended-7", t, (S,), config_version=data.config.version)
    assert r.evaluate(data, s, t, held_snapshot=snap)[0].action == expected
    other = state(A, SHORT if position == LONG else LONG)
    assert r.evaluate(data, other, t, held_snapshot=snap)[0].reason == "HOLD_POSITION"
    assert (
        r.evaluate(data, s, t, held_snapshot=data.rows[1].snapshot)[0].reason == "SOURCE_MISMATCH"
    )


def test_pending_and_gap(path):
    pending = report(path, pending=(A,))
    assert registry().evaluate(pending, state(), pending.as_of)[0].reason == "PENDING"
    late = report(path, 989)
    assert registry().evaluate(late, state(), late.as_of)[0].reason == "SNAPSHOT_UNAVAILABLE"


def test_registry_order_and_versions(early):
    r = registry()
    with pytest.raises(ValueError):
        r.register(version(), rsi_fixture)
    r.register(version(name="alternate"), lambda _: LONG)
    one = r.evaluate(early, state(), early.as_of)
    assert [c.action for c in one] == ["ENTER_LONG", "ENTER_SHORT"]
    assert one[0].candidate_id != one[1].candidate_id
    assert one == r.evaluate(early, state(), early.as_of)
    r.register(version(name="bad"), lambda _: "LONG")
    with pytest.raises(ValueError, match="plugin"):
        r.evaluate(early, state(), early.as_of)


def test_clock_and_publication(path, early):
    clock = ReplayClock(latency_us=0)
    assert list(clock.decisions(T, T + timedelta(seconds=242))) == [
        T + timedelta(seconds=s) for s in (62, 122, 182)
    ]
    with pytest.raises(ValueError):
        ReplayClock(latency_us=0, lag_us=60_000_000)
    with pytest.raises(ValueError):
        ReplayClock(latency_us=-1)
    for s in (180, 181.999999):
        data = report(path, s)
        assert not data.rows[0].snapshot.ready_at(data.as_of)
    assert early.rows[0].snapshot.ready_at(early.as_of)


def test_activation_boundaries(path, early):
    (c,) = registry(ttl_seconds=5).evaluate(early, state(), early.as_of)
    snap = early.rows[0].snapshot
    later = report(path, 183)
    assert not c.current(later.as_of, snap, state(), c.strategy_version)

    def check(clock, at, **kwargs):
        return clock.authorize(
            c,
            snap,
            at=at,
            **(
                dict(state_as_of=at, state=state(), strategy=c.strategy_version, report=later)
                | kwargs
            ),
        )

    clock = ReplayClock(latency_us=1_000_000)
    t = later.as_of
    assert check(clock, t - timedelta(microseconds=1)).reason == "TOO_EARLY"
    assert check(clock, t).first_bar_start == T + timedelta(minutes=4)
    assert check(ReplayClock(latency_us=0), early.as_of, report=early).allowed
    assert check(ReplayClock(latency_us=0, lag_us=0), t).reason == "OFF_SCHEDULE"
    assert (
        clock.authorize(
            c,
            later.rows[0].snapshot,
            at=t,
            state_as_of=t,
            state=state(),
            strategy=c.strategy_version,
            report=later,
        ).reason
        == "INVALID_EVIDENCE"
    )
    displaced = report(path, 183, held=(B, "syn:GAMMA"))
    assert check(clock, t, report=displaced).reason == "WATCH_CHANGED"
    reranked = report(path, 183, held=(B,))
    assert check(clock, t, report=reranked).reason == "SCREEN_CHANGED"
    assert check(clock, t, report=early).reason == "STALE_CONTEXT"
    assert check(clock, t, state_as_of=early.as_of).reason == "STALE_CONTEXT"
    assert check(clock, t, state=state(A, LONG)).reason == "STATE_CHANGED"
    assert check(clock, t, strategy=version()).reason == "STRATEGY_CHANGED"
    row = later.rows[0].model_copy(update={"directions": (LONG,)})
    blocked = later.model_copy(update={"rows": (row, *later.rows[1:])})
    assert check(clock, t, report=blocked).reason == "ENTRY_BLOCKED"
    assert check(clock, t, report=report(path, 183, pending=(A,))).reason == "MONITOR_CHANGED"
    assert check(ReplayClock(latency_us=5_000_000), c.valid_until).reason == "EXPIRED"
    last = report(path, 186.999999)
    assert check(ReplayClock(latency_us=4_999_999), last.as_of, report=last).allowed
    fast = ReplayClock(cadence_seconds=2, lag_us=0, latency_us=0)
    assert check(fast, early.as_of + timedelta(seconds=2)).reason == "EXPIRED"


def test_activation_without_a_full_remaining_minute(tmp_path):
    data = generate_synthetic(extended=True)
    current = data.sessions[-1]
    close = T + timedelta(minutes=4)
    segment = current.segments[0].model_copy(update={"close_at": close})
    shortened = current.model_copy(update={"close_at": close, "segments": (segment,)})
    data = replace(
        data,
        sessions=(*data.sessions[:-1], shortened),
        candles=tuple(c for c in data.candles if c.end_at <= close),
    )
    path = publish_dataset(tmp_path, data)
    original = report(path)
    later = report(path, 183)
    (candidate,) = registry().evaluate(original, state(), original.as_of)
    result = ReplayClock(latency_us=1_000_000).authorize(
        candidate,
        original.rows[0].snapshot,
        at=later.as_of,
        state_as_of=later.as_of,
        state=state(),
        strategy=version(),
        report=later,
    )
    assert result.reason == "NO_FULL_BAR"
    assert result.first_bar_start is None


def test_correction_at_activation(tmp_path):
    data = generate_synthetic(extended=True)
    candle = next(c for c in data.candles if c.instrument_id == A and c.start_at == T)
    t = T + timedelta(seconds=183)
    context = candle.context.model_copy(update={"recorded_at": t, "trace_id": "timing-r1"})
    revision = candle.model_copy(update={"context": context, "available_at": t, "revision": 1})
    path = publish_dataset(tmp_path, replace(data, candles=(*data.candles, revision)))
    first = report(path)
    (c,) = registry().evaluate(first, state(), first.as_of)
    for seconds, reason in [(182.999999, "AUTHORIZED"), (183, "EVIDENCE_CHANGED")]:
        current = report(path, seconds)
        result = ReplayClock(latency_us=0).authorize(
            c,
            first.rows[0].snapshot,
            at=current.as_of,
            state_as_of=current.as_of,
            state=state(),
            strategy=version(),
            report=current,
        )
        assert result.reason == reason


def test_held_activation_requires_fresh_snapshot(path):
    before = report(path, held=(A,))
    after = report(path, 183, held=(A,))

    def evidence(data):
        return build_snapshot(
            path, A, data.session_id, data.as_of, (S,), config_version=data.config.version
        )

    original = evidence(before)
    held = state(A, LONG)
    (c,) = registry().evaluate(before, held, before.as_of, held_snapshot=original)
    assert c.action == "EXIT_LONG"
    for snapshot, reason in [
        (None, "NO_SNAPSHOT"),
        (original, "EVIDENCE_CHANGED"),
        (evidence(after), "AUTHORIZED"),
    ]:
        result = ReplayClock(latency_us=1_000_000).authorize(
            c,
            original,
            at=after.as_of,
            state_as_of=after.as_of,
            state=held,
            strategy=version(),
            report=after,
            held_snapshot=snapshot,
        )
        assert result.reason == reason and result.decision_key == c.decision_key


@pytest.mark.parametrize("change", [dict(period=3), dict(minutes=5), dict(name="ema")])
def test_required_feature_mismatch_never_calls_rule(early, change):
    required = S.model_copy(update=change)
    rules = StrategyRegistry()
    rules.register(version(features=(required,)), lambda _: pytest.fail("Unexpected rule call"))
    (result,) = rules.evaluate(early, state(), early.as_of)
    assert result.reason == "MISSING_FEATURE"


def test_held_feature_mismatch_never_calls_rule(path):
    data = report(path, 182, held=(A,))
    snap = build_snapshot(
        path, A, "extended-7", data.as_of, (S,), config_version=data.config.version
    )
    assert snap.ready_at(data.as_of)
    rules = StrategyRegistry()
    rules.register(
        version(features=(S.model_copy(update={"period": 3}),)),
        lambda _: pytest.fail("Unexpected held rule call"),
    )
    (result,) = rules.evaluate(data, state(A, LONG), data.as_of, held_snapshot=snap)
    assert result.reason == "MISSING_FEATURE"


def test_only_declared_required_inputs_in_strategy_order(path):
    optional = FeatureSpec(minutes=1, name="sma", period=2, required=False)
    data = report(path, 602, (S, F, optional))
    seen = []
    rules = StrategyRegistry()
    rules.register(version(features=(F, S)), lambda features: seen.append(features))
    rules.register(
        version(name="second", features=(optional.model_copy(update={"required": True}),)),
        lambda _: pytest.fail("Optional feature substituted for mandatory input"),
    )
    results = rules.evaluate(data, state(), data.as_of)
    assert [r.reason for r in results] == ["NO_CONSENSUS", "MISSING_FEATURE"]
    assert len(seen) == 1 and isinstance(seen[0], tuple)
    assert tuple(f.spec for f in seen[0]) == (F, S)


def test_registry_version_identity_and_algorithm(early):
    rules = registry()
    with pytest.raises(ValueError, match="Duplicate"):
        rules.register(version(source_commit="b" * 40, ttl_seconds=1), lambda _: LONG)
    rules.register(version(version="v2"), lambda _: LONG)
    one, two = rules.evaluate(early, state(), early.as_of)
    assert one.action == "ENTER_SHORT" and two.action == "ENTER_LONG"
    assert one.strategy_version.version == "v1" and two.strategy_version.version == "v2"
    assert one.signal_key != two.signal_key and one.decision_key != two.decision_key
    with pytest.raises(ValueError, match="algorithm_version"):
        Candidate.model_validate(one.model_dump() | {"algorithm_version": "indicators-v2"})


def test_invalid_rsi_range(early):
    feature = early.rows[0].snapshot.features[0]
    with pytest.raises(ValueError, match="RSI"):
        rsi_fixture((feature.model_copy(update={"value": Decimal("100.01")}),))
