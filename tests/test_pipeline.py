"""End-to-end regression tests using real local Parquet files and DuckDB."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain import Candle
from trading.domain.reference import Direction
from trading.research.scanner import ScanConfig, ScanReport, scan
from trading.research.snapshot import FeatureSpec, build_snapshot
from trading.research.strategy import (
    Candidate,
    NoSignal,
    StrategyRegistry,
    StrategyState,
    StrategyVersion,
    rsi_fixture,
)

A, B = "syn:ALPHA", "syn:BETA"
OPEN = datetime(2026, 1, 7, 3, 45, tzinfo=UTC)
ONE = FeatureSpec(minutes=1, name="rsi", period=2)
FIVE = FeatureSpec(minutes=5, name="rsi", period=1)
EXTRA = tuple(
    FeatureSpec(minutes=1, name=name, period=2, required=False)
    for name in ("sma", "ema", "atr", "volume_ratio")
) + (FeatureSpec(minutes=1, name="vwap_proxy", required=False),)
VERSION = "ad8708ff9b45eea638797d36a54490f9d82cb97b"


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("pipeline"), generate_synthetic(extended=True))


def replay(path, seconds, *, day=7, joined=False, position=None, pending=()):
    at = OPEN.replace(day=day) + timedelta(seconds=seconds)
    specs = (ONE, FIVE) if joined else (ONE,)
    config = ScanConfig(capacity=2, specs=specs + EXTRA)
    report = scan(
        path, f"extended-{day}", at, config, held=(A,) if position else (), pending=pending
    )
    report = ScanReport.model_validate_json(report.model_dump_json())
    registry = StrategyRegistry()
    registry.register(
        StrategyVersion(
            name="fixture", version="v1", source_commit=VERSION, features=specs, ttl_seconds=10
        ),
        rsi_fixture,
    )
    decisions = {}
    for key in (A, B):
        held = position if key == A else None
        state = StrategyState(instrument_id=key, position=held, state_version="1")
        snapshot = (
            build_snapshot(
                path, key, report.session_id, at, config.specs, config_version=config.version
            )
            if held
            else None
        )
        (result,) = registry.evaluate(report, state, at, held_snapshot=snapshot)
        decisions[key] = result
    return report, decisions


def test_independent_publications_reproduce_decisions(path, tmp_path):
    second = publish_dataset(tmp_path, generate_synthetic(extended=True))
    report, signals = replay(path, 602, joined=True)
    other, again = replay(second, 602, joined=True)
    assert report.model_dump_json() == other.model_dump_json()
    assert signals == again
    assert signals[A].action == "ENTER_LONG"
    assert signals[A].candidate_id == again[A].candidate_id
    assert signals[A].required_intervals == (1, 5)
    assert all(f.value is not None for f in report.rows[0].snapshot.features)
    assert all(r.snapshot.watermark <= report.as_of for r in report.rows)


def test_future_price_shock_cannot_change_past(path, tmp_path):
    data = generate_synthetic(extended=True)
    future = OPEN + timedelta(minutes=10)

    def shock(c):
        if c.instrument_id != A or c.start_at != future:
            return c
        price = c.high + Decimal("10")
        return Candle.model_validate(c.model_dump() | dict(close=price, high=price, volume=999999))

    changed = publish_dataset(tmp_path, replace(data, candles=tuple(map(shock, data.candles))))
    original, first = replay(path, 602, joined=True)
    alternate, second = replay(changed, 602, joined=True)
    assert original.manifest_hash != alternate.manifest_hash
    assert original.watchlist == alternate.watchlist
    for left, right in zip(original.rows, alternate.rows, strict=True):
        assert (left.metrics, left.rank, left.candidates) == (
            right.metrics,
            right.rank,
            right.candidates,
        )
        assert left.snapshot.features == right.snapshot.features
        assert left.snapshot.inputs == right.snapshot.inputs
    for key in (A, B):
        assert first[key].model_dump(exclude={"snapshot_id"}) == second[key].model_dump(
            exclude={"snapshot_id"}
        )
    # Positive control: the shock must change the signal exactly on publication.
    for root in (path, changed):
        assert replay(root, 661)[1][A].reason == "SNAPSHOT_UNAVAILABLE"
    assert replay(path, 662)[1][A].action == "ENTER_SHORT"
    assert replay(changed, 662)[1][A].action == "ENTER_LONG"


def test_late_missing_and_invalidated_data(path):
    early, blocked = replay(path, 989)
    assert blocked[A].reason == "SNAPSHOT_UNAVAILABLE"
    restored, signals = replay(path, 990)
    assert early.watchlist == restored.watchlist
    assert isinstance(signals[A], Candidate)
    assert replay(path, 2102)[1][A].reason == "SNAPSHOT_UNAVAILABLE"
    before, _ = replay(path, 3179)
    after, invalid = replay(path, 3180)
    assert before.rows[1].snapshot.quality == "READY"
    assert after.rows[1].snapshot.quality == "BLOCKED"
    assert invalid[B].reason == "SNAPSHOT_UNAVAILABLE"


def test_eligibility_and_exposure(path):
    _, flat = replay(path, 182)
    assert flat[A].action == "ENTER_SHORT" and flat[B].reason == "DIRECTION_BLOCKED"
    assert replay(path, 182, position=Direction.LONG)[1][A].action == "EXIT_LONG"
    assert replay(path, 182, pending=(A,))[1][A].reason == "PENDING"


def test_break_and_first_day(path):
    first, decisions = replay(path, 602, day=5)
    assert not first.watchlist and all(isinstance(d, NoSignal) for d in decisions.values())
    with pytest.raises(ValueError, match="active"):
        replay(path, 47 * 60, day=6)
    restarted, blocked = replay(path, 3602, day=6)
    assert all(not r.snapshot.inputs for r in restarted.rows)
    assert all(d.reason == "SNAPSHOT_UNAVAILABLE" for d in blocked.values())


def test_corruption_aborts_before_evaluation(tmp_path):
    root = publish_dataset(tmp_path, generate_synthetic(extended=True))
    part = next(root.glob("normalized/**/*.parquet"))
    part.write_bytes(part.read_bytes() + b"corrupt")
    with pytest.raises(ValueError, match="hash"):
        replay(root, 602)


def test_logical_keys_across_prefix_and_physical_rewrite(path, tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    data = generate_synthetic(extended=True)
    cut = OPEN + timedelta(seconds=602)
    prefix = publish_dataset(
        tmp_path / "prefix",
        replace(data, candles=tuple(c for c in data.candles if c.available_at <= cut)),
    )
    write = pq.write_table

    def rewrite(*args, **kwargs):
        return write(*args, **kwargs, row_group_size=41)

    monkeypatch.setattr(pq, "write_table", rewrite)
    rewritten = publish_dataset(tmp_path / "rewrite", data)
    original, signals = replay(path, 602, joined=True)
    a = signals[A]
    assert a.snapshot_key == "8605a8532526e0720afab251b8be970bd0c5d62a79917e60f9f28ac2053113ed"
    assert a.decision_key == "9985caeaa96e089bd3e532bac423339c2dc5cb788e8c85d02f2c67f4d2a26635"
    assert a.signal_key == "53c4d5c33c5562de2fc77e17f78e142b40b4cc7980d82b51a0a101288dc9d909"
    for variant in (prefix, rewritten):
        report, results = replay(variant, 602, joined=True)
        assert report.manifest_hash != original.manifest_hash
        assert report.screen_key == original.screen_key
        assert results[A].candidate_id != a.candidate_id
        assert results[A].snapshot_id != a.snapshot_id
        for key in (A, B):
            assert signals[key].decision_key == results[key].decision_key
        assert results[A].signal_key == a.signal_key
        assert results[A].snapshot_key == a.snapshot_key
