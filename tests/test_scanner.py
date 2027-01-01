from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session, generate_synthetic
from trading.domain.reference import Direction
from trading.research import scanner
from trading.research.scanner import Metrics, ScanConfig, ScanReport, scan
from trading.research.snapshot import FeatureSpec

A, B = "syn:ALPHA", "syn:BETA"
SPECS = (FeatureSpec(minutes=5, name="sma", period=3),)


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("scanner"), generate_synthetic(extended=True))


def run(path, day=6, seconds=902, capacity=2, held=(), pending=(), **filters):
    thresholds = dict(
        version="screen-v1",
        min_volume=1,
        min_turnover=Decimal(0),
        min_range_fraction=Decimal(0),
    )
    return scan(
        path,
        f"extended-{day}",
        datetime(2026, 1, day, 3, 45, tzinfo=UTC) + timedelta(seconds=seconds),
        ScanConfig(capacity=capacity, specs=SPECS, **(thresholds | filters)),
        held=held,
        pending=pending,
    )


def test_full_screen(path):
    result = run(path)
    assert result.prior_session_id == "extended-5"
    assert result.watchlist == (B, A)
    alpha, beta = result.rows
    assert alpha.candidates == (Direction.LONG, Direction.SHORT)
    assert beta.candidates == (Direction.LONG,)
    assert "SHORT_NOT_ELIGIBLE" in beta.reasons
    assert result.coverage["evaluated"] == result.coverage["candidates"] == 2
    assert ScanReport.model_validate_json(result.model_dump_json()) == result
    assert run(path) == result


def test_capacity(path):
    result = run(path, capacity=1)
    assert result.watchlist == (B,)
    assert result.rows[0].reasons == ("CAPACITY",)
    assert result.rows[0].snapshot is None
    assert result.coverage["eligible"] == 2 and result.coverage["omitted"] == 1


def test_reservations(path):
    r = run(path, held=(B,), pending=(A, B))
    assert r.watchlist == (B, A) and all(row.monitor_only and not row.candidates for row in r.rows)
    r = run(path, held=("syn:UNLISTED",), capacity=1)
    assert r.watchlist == ("syn:UNLISTED",)
    assert "INSTRUMENT_UNAVAILABLE" in r.rows[-1].reasons
    with pytest.raises(ValueError, match="capacity"):
        run(path, held=(A,), pending=(B,), capacity=1)


def test_prior_and_filters(path):
    r = run(path, day=5)
    assert not r.watchlist and all("NO_PRIOR_SESSION" in row.reasons for row in r.rows)
    r = run(path, min_volume=10**8, min_turnover=Decimal("1e12"), min_range_fraction=Decimal(5))
    assert not r.watchlist and r.coverage["screened"] == 2
    for row in r.rows:
        assert {"LOW_VOLUME", "LOW_TURNOVER", "LOW_RANGE"} <= set(row.reasons)


def test_incomplete_prior(tmp_path):
    path = publish_dataset(tmp_path, generate_synthetic())
    r = scan(
        path,
        "fixture-6",
        datetime(2026, 1, 6, 4, 32, tzinfo=UTC),
        ScanConfig(
            version="screen-v1",
            min_volume=1,
            min_turnover=Decimal(0),
            min_range_fraction=Decimal(0),
            capacity=2,
            specs=SPECS,
        ),
    )
    assert not r.watchlist and all("PRIOR_GAP" in row.reasons for row in r.rows)


def test_delayed_and_warmup(path):
    assert all("WARMUP" in r.reasons for r in run(path, seconds=1).rows)
    early = run(path, day=7, seconds=989)
    late = run(path, day=7, seconds=990)
    assert early.watchlist == late.watchlist
    assert early.coverage["gaps"] == 1 and not early.rows[0].candidates
    assert late.rows[0].candidates


def test_stale_snapshot(path, monkeypatch):
    old = run(path, capacity=1).rows[1].snapshot
    monkeypatch.setattr(scanner, "build_snapshot", lambda *args, **kwargs: old)
    report = run(path, seconds=903, capacity=1)
    assert report.coverage["stale"] == 1 and not report.rows[1].candidates


def test_ties_and_bad_config(path):
    m = Metrics(volume=10, turnover=Decimal(20), range_fraction=Decimal(0))
    assert scanner._rank({B: m, A: m}) == [A, B]
    with pytest.raises(ValueError):
        run(path, capacity=0)
    with pytest.raises(ValueError):
        run(path, seconds=3000)


def test_config_identity_and_required_inputs():
    fields = dict(
        capacity=2,
        version="screen-v1",
        min_volume=1,
        min_turnover=Decimal("0.00"),
        min_range_fraction=Decimal("0.005"),
        specs=(*SPECS, FeatureSpec(minutes=1, name="atr", period=2, required=False)),
    )
    original = ScanConfig(**fields)
    for key in ("version", "min_volume", "min_turnover", "min_range_fraction"):
        with pytest.raises(ValueError, match=key):
            ScanConfig(**{k: v for k, v in fields.items() if k != key})
    equivalent = dict(
        specs=fields["specs"][::-1],
        min_turnover=Decimal("-0"),
        min_range_fraction=Decimal("0.005000"),
    )
    assert ScanConfig(**(fields | equivalent)).config_hash == original.config_hash
    for change in (
        dict(capacity=3),
        dict(version="screen-v2"),
        dict(min_volume=2),
        dict(min_turnover=Decimal("1e-12")),
        dict(min_range_fraction=Decimal("0.0051")),
        dict(specs=SPECS),
        dict(specs=(SPECS[0], fields["specs"][1].model_copy(update={"required": True}))),
    ):
        assert ScanConfig(**(fields | change)).config_hash != original.config_hash


def test_turnover_tie_at_capacity(tmp_path):
    data = generate_session()

    # Different prices and volumes produce exactly the same prior turnover.
    def prior(c):
        if c.context.session_id != "paired-5":
            return c
        price = Decimal(100 if c.instrument_id == A else 150)
        return c.model_copy(
            update=dict(
                open=price,
                high=price + 1,
                low=price - 1,
                close=price,
                volume=150 if c.instrument_id == A else 100,
            )
        )

    feed = publish_dataset(tmp_path, replace(data, candles=tuple(map(prior, data.candles))))
    fields = dict(
        capacity=1,
        version="screen-v1",
        min_volume=800,
        min_turnover=Decimal(120000),
        min_range_fraction=Decimal(0),
        specs=SPECS,
    )

    def inspect(held=(), pending=(), **change):
        return scan(
            feed,
            "paired-6",
            datetime(2026, 1, 6, 4, 1, tzinfo=UTC),
            ScanConfig(**(fields | change)),
            held=held,
            pending=pending,
        )

    result = inspect()
    assert result.watchlist == (A,)
    (tie,) = result.tie_groups
    assert tie.members == (A, B) and tie.turnover == 120000 and tie.first_rank == 1
    assert tie.selected == (A,) and tie.omitted == (B,) and tie.split_by_capacity
    assert result.config_hash == result.config.config_hash
    assert ScanReport.model_validate_json(result.model_dump_json()) == result
    for change in (
        dict(config_hash="0" * 64),
        dict(tie_groups=()),
        dict(watchlist=(B,)),
        dict(rows=tuple(r.model_copy(update={"rank": 3 - r.rank}) for r in result.rows)),
    ):
        with pytest.raises(ValueError, match="mismatch"):
            ScanReport.model_validate(result.model_dump() | change)
    for reserved in (dict(held=(B,)), dict(pending=(B,))):
        report = inspect(**reserved)
        assert report.config_hash == result.config_hash and report.screen_key != result.screen_key
        (group,) = report.tie_groups
        assert group.reserved == (B,) and group.omitted == (A,)
        assert not group.selected and not group.split_by_capacity
    (full,) = inspect(capacity=2).tie_groups
    assert full.selected == (A, B) and not full.omitted and not full.split_by_capacity
    assert not inspect(min_volume=801).tie_groups
    assert not inspect(min_turnover=Decimal("120000.01")).watchlist


def test_frozen_scan_matches_disk_across_late_revisions(path):
    """Compare the complete report to the separate DuckDB selector, including rewinds."""
    feed = FrozenFeed(path)
    for seconds in (989, 990, 1379, 1380, 3179, 3180, 1379):
        expected = run(path, day=7, seconds=seconds)
        actual = run(feed, day=7, seconds=seconds)
        assert actual.model_dump_json() == expected.model_dump_json()
        assert actual.coverage == expected.coverage
        assert [row.candidates for row in actual.rows] == [row.candidates for row in expected.rows]
