from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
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
    return scan(
        path,
        f"extended-{day}",
        datetime(2026, 1, day, 3, 45, tzinfo=UTC) + timedelta(seconds=seconds),
        ScanConfig(capacity=capacity, specs=SPECS, **filters),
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
        ScanConfig(capacity=2, specs=SPECS),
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
