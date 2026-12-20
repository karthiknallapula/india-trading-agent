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
        ScanConfig(capacity=2, specs=specs),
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
