"""End-to-end regression tests using real local Parquet files and DuckDB."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, localcontext

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain import Candle
from trading.domain.reference import Direction, Eligibility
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


def replay(path, seconds, *, day=7, joined=False, position=None, pending=(), five_only=False):
    at = OPEN.replace(day=day) + timedelta(seconds=seconds)
    specs = (ONE, FIVE) if joined else (ONE,)
    config = ScanConfig(
        version="screen-v1",
        min_volume=1,
        min_turnover=Decimal(0),
        min_range_fraction=Decimal(0),
        capacity=2,
        specs=(FIVE,) if five_only else specs + EXTRA,
    )
    report = scan(
        path, f"extended-{day}", at, config, held=(A,) if position else (), pending=pending
    )
    report = ScanReport.model_validate_json(report.model_dump_json())
    registry = StrategyRegistry()
    registry.register(
        StrategyVersion(
            name="fixture",
            version="v1",
            source_commit=VERSION,
            features=(FIVE,) if five_only else specs,
            ttl_seconds=10,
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
        report, blocked = replay(root, 661)
        assert blocked[A].reason == "SNAPSHOT_UNAVAILABLE"
        row = report.rows[0]
        assert "INPUT_GAP" in row.reasons
        (gap,) = row.snapshot.gaps
        assert gap.start_at == future and gap.reason == "NO_KNOWN_ROW"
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
    assert original.screen_key == "ca261b0d147d5fd41f45fde4988c23a658c6612083251ce97f44b40ec0fe072b"
    a = signals[A]
    assert a.snapshot_key == "0758e7024a5401a60f392b47abf05cbefd85c65058b51e8089551f3878f1582a"
    assert a.decision_key == "c66d07ed256232c642063b3b15e91bf5f8c48a1b51cd96280679329bc80af048"
    assert a.signal_key == "a4e216e5171282385c58ab075d134dbd2c4bb29aa999e4c4829b5770193a6e74"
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


def equivalent(left, right):
    a, signals = left
    b, others = right
    assert a.screen_key == b.screen_key and a.watchlist == b.watchlist
    for x, y in zip(a.rows, b.rows, strict=True):
        assert x.model_dump(exclude={"snapshot"}) == y.model_dump(exclude={"snapshot"})
        assert (x.snapshot.snapshot_key if x.snapshot else None) == (
            y.snapshot.snapshot_key if y.snapshot else None
        )
    for k in signals:
        assert signals[k].model_dump(exclude={"snapshot_id"}) == others[k].model_dump(
            exclude={"snapshot_id"}
        )


def test_decimal_isolation(path, tmp_path):
    baseline = replay(path, 602, joined=True)
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.rounding = ROUND_DOWN
        other = publish_dataset(tmp_path, generate_synthetic(extended=True))
        assert replay(other, 602, joined=True) == baseline


def test_restatement_and_invalidation(path, tmp_path):
    data = generate_synthetic(extended=True)
    original = publish_dataset(
        tmp_path, replace(data, candles=tuple(c for c in data.candles if not c.revision))
    )
    for release, index in [(1380, 19), (3180, 49)]:
        before = release - 0.000001
        # Compare against a history omitting only revisions at and after this event.
        prior = (
            original
            if index == 19
            else publish_dataset(
                tmp_path / "prior",
                replace(
                    data,
                    candles=tuple(
                        c
                        for c in data.candles
                        if not c.revision or c.available_at < OPEN + timedelta(seconds=release)
                    ),
                ),
            )
        )
        equivalent(replay(path, before, five_only=True), replay(prior, before, five_only=True))
        changed, after = replay(path, release, five_only=True)
        control, old = replay(prior, release, five_only=True)
        assert after[B].decision_key != old[B].decision_key
        snap = changed.rows[1].snapshot
        start = OPEN + timedelta(minutes=index)
        assert any(r.start_at == start and not r.revision for r in control.rows[1].snapshot.inputs)
        if index == 19:
            assert any(r.start_at == start and r.revision == 1 for r in snap.inputs)
            assert (
                snap.features[0].value == 100 and control.rows[1].snapshot.features[0].value == 50
            )
        else:
            (gap,) = snap.gaps
            assert (gap.start_at, gap.reason, gap.revision) == (start, "SUSPECT", 1)
            for t in (3180.000001, 3302, 4802):
                current = replay(path, t)[0].rows[1].snapshot
                assert not any(r.start_at == start for r in current.inputs)
                for f in current.features:
                    if f.spec.name in ("rsi", "ema", "atr", "vwap_proxy"):
                        assert f.reason == "INPUT_GAP"


def test_eligibility_publications(path, tmp_path):
    data = generate_synthetic(extended=True)
    alpha, beta = data.eligibility

    def fact(s, allowed):
        status = Eligibility.ELIGIBLE if allowed else Eligibility.INELIGIBLE
        return alpha.model_copy(
            update=dict(
                available_at=OPEN + timedelta(seconds=s),
                effective_from=OPEN,
                long=status,
                short=status,
            )
        )

    revoke, restore = fact(183, False), fact(184, True)

    def history(name, *facts):
        return publish_dataset(tmp_path / name, replace(data, eligibility=(beta, *facts)))

    revised = history("changes", restore, alpha, revoke)
    equivalent(replay(path, 182.999999), replay(revised, 182.999999))
    at, blocked = replay(revised, 183)
    assert A not in at.watchlist and blocked[A].reason == "NOT_WATCHED"
    assert replay(revised, 183, position=Direction.LONG)[1][A].action == "EXIT_LONG"
    assert replay(revised, 184)[1][A].action == "ENTER_SHORT"
    for variant in (history("unknown"), history("opened_blocked", fact(0, False), restore)):
        assert A not in replay(variant, 185)[0].watchlist
        assert replay(variant, 185, position=Direction.LONG)[1][A].action == "EXIT_LONG"
    with pytest.raises(ValueError, match="Ambiguous eligibility"):
        history("ambiguous", alpha, revoke, fact(183, True))
    bounded = revoke.model_copy(update={"effective_to": OPEN + timedelta(seconds=184)})
    assert replay(history("bounded", alpha, bounded), 184)[1][A].action == "ENTER_SHORT"


def test_cross_symbol_and_calendar(path, tmp_path):
    data = generate_synthetic(extended=True)

    def boost(day):
        return publish_dataset(
            tmp_path / str(day),
            replace(
                data,
                candles=tuple(
                    c.model_copy(update={"volume": 10**8})
                    if c.instrument_id == B
                    and c.start_at.day == day
                    and (day == 6 or c.start_at >= OPEN + timedelta(minutes=10))
                    else c
                    for c in data.candles
                ),
            ),
        )

    future = boost(7)
    baseline = replay(path, 602)
    equivalent(baseline, replay(future, 602))
    _, original = replay(path, 662)
    _, changed = replay(future, 662)
    assert original[A].decision_key == changed[A].decision_key
    assert original[B].decision_key != changed[B].decision_key
    assert baseline[0].rows[1].rank == 2
    assert replay(boost(6), 602)[0].rows[1].rank == 1
    prefix = publish_dataset(
        tmp_path / "calendar",
        replace(
            data,
            sessions=tuple(s for s in data.sessions if s.trade_date.day < 7),
            candles=tuple(c for c in data.candles if c.start_at.day < 7),
        ),
    )
    equivalent(replay(path, 602, day=6), replay(prefix, 602, day=6))


@settings(max_examples=6, deadline=None, derandomize=True)
@given(minute=st.integers(4, 55), delta=st.sampled_from([-1, 0, 1]))
def test_release_prefix(path, tmp_path_factory, minute, delta):
    data = generate_synthetic(extended=True)
    cut = OPEN + timedelta(minutes=minute, seconds=2, microseconds=delta)
    prefix = publish_dataset(
        tmp_path_factory.mktemp("cut"),
        replace(
            data,
            eligibility=tuple(e for e in data.eligibility if e.available_at <= cut),
            candles=tuple(c for c in data.candles if c.available_at <= cut),
        ),
    )
    for seconds in (182, (cut - OPEN).total_seconds()):
        equivalent(replay(path, seconds), replay(prefix, seconds))
