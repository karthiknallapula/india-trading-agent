"""SYN-6. Exercise the actual scanner on a wide fictional EQ roster."""

import sys
import tracemalloc
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from time import perf_counter

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_lifecycle
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec

CONFIG = ScanConfig(
    version="syn6-v1",
    capacity=7,
    min_volume=2000,
    min_turnover=Decimal(500000),
    min_range_fraction=Decimal(0),
    specs=(FeatureSpec(minutes=1, name="sma", period=3),),
)


def _key(i):
    return f"syn:LOAD{i:04d}"


def _fixture(size):
    base = generate_lifecycle()
    instruments = list(base.instruments)
    eligibility = list(base.eligibility)
    candles = list(base.candles)
    templates = [c for c in base.candles if c.instrument_id == "syn:ALPHA"]
    first = base.sessions[0].session_id
    for i in range(size - 2):
        key = _key(i)
        fields = dict(instrument_id=key, symbol=f"SYNLOAD{i:04d}")
        instruments.append(base.instruments[0].model_copy(update=fields))
        eligibility.append(base.eligibility[0].model_copy(update=dict(instrument_id=key)))
        for c in templates:
            # Tied pairs reverse order as groups on the second day.
            increasing = c.context.session_id == first
            volume = 1000 + (i // 2 if increasing else size - i // 2)
            if i < 2:
                volume = (100, 300)[i]
            context = c.context.model_copy(update=dict(trace_id=f"load{i}-{c.context.trace_id}"))
            update = dict(instrument_id=key, volume=volume, context=context)
            candles.append(c.model_copy(update=update))
    return replace(
        base,
        instruments=tuple(instruments),
        eligibility=tuple(eligibility),
        candles=tuple(candles),
    )


def _scan(feed, index):
    session = feed.dataset.sessions[index]
    at = session.open_at + timedelta(minutes=4, seconds=2)
    return scan(
        feed,
        session.session_id,
        at,
        CONFIG,
        held=(_key(0),),
        pending=(_key(1),),
    )


def _check(report, expected):
    rows = {r.instrument_id: r for r in report.rows}
    assert report.watchlist == (_key(0), _key(1), *expected[:5])
    assert report.coverage["ranked"] == len(expected)
    assert report.coverage["evaluated"] == 5
    assert report.coverage["candidates"] == 5
    assert report.coverage["capacity_omissions"] == len(expected) - 5
    for rank, key in enumerate(expected, 1):
        assert rows[key].rank == rank
    assert "LOW_VOLUME" in rows[_key(0)].reasons
    assert "LOW_VOLUME" not in rows[_key(1)].reasons
    assert "LOW_TURNOVER" in rows[_key(1)].reasons
    for key in (_key(0), _key(1)):
        assert rows[key].monitor_only and not rows[key].candidates
    split = [tie for tie in report.tie_groups if tie.split_by_capacity]
    assert len(split) == 1
    assert split[0].selected == expected[4:5]
    assert split[0].omitted == expected[5:6]
    return rows


@pytest.mark.parametrize(
    "size",
    [
        64,
        pytest.param(2048, marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux load")),
    ],
)
def test_rotating_scanner(tmp_path, capsys, size):
    feed = FrozenFeed(publish_dataset(tmp_path, _fixture(size)))
    assert len(feed.dataset.candles) == size * 32
    tracemalloc.start()
    try:
        start = perf_counter()
        early = _scan(feed, 1)
        late = _scan(feed, 2)
        elapsed = perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    ascending = tuple(_key(i) for i in range(2, size - 2))
    descending = tuple(_key(i + j) for i in range(size - 4, 0, -2) for j in (0, 1))
    before = _check(early, descending)
    after = _check(late, ascending)
    assert len(before) == size
    assert before["syn:BETA"].directions and "syn:GAMMA" not in before
    assert "INSTRUMENT_UNAVAILABLE" in after["syn:BETA"].reasons
    assert "PRIOR_GAP" in after["syn:GAMMA"].reasons
    assert "SPLIT_BOUNDARY" in after["syn:ALPHA"].reasons
    with capsys.disabled():
        print(f"SYN-6 size={size} scans=2 seconds={elapsed:.3f} traced_peak_bytes={peak}")


def test_future_listing_retirement_split_and_volume_cannot_change_screen(tmp_path):
    data = _fixture(64)
    cutoff = data.sessions[1].open_at + timedelta(minutes=4, seconds=2)
    shortened = replace(
        data,
        sessions=data.sessions[:2],
        instruments=tuple(i for i in data.instruments if i.available_at <= cutoff),
        eligibility=tuple(e for e in data.eligibility if e.available_at <= cutoff),
        candles=tuple(
            c if c.available_at <= cutoff else c.model_copy(update=dict(volume=900000))
            for c in data.candles
            if c.start_at < data.sessions[1].close_at
        ),
    )
    full = _scan(FrozenFeed(publish_dataset(tmp_path / "full", data)), 1)
    prefix = _scan(FrozenFeed(publish_dataset(tmp_path / "prefix", shortened)), 1)
    assert full.manifest_hash != prefix.manifest_hash
    assert full.screen_key == prefix.screen_key
    assert full.watchlist == prefix.watchlist
    assert full.coverage == prefix.coverage
    assert full.tie_groups == prefix.tie_groups
