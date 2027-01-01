"""SYN-6. Exercise the actual scanner on a wide fictional EQ roster."""

import sys
import tracemalloc
from dataclasses import replace
from datetime import timedelta
from time import perf_counter

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.research.scanner import scan
from trading.simulation.scan_load import CONFIG
from trading.simulation.scan_load import load_key as _key
from trading.simulation.scan_load import wide_roster as _fixture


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


def test_index_preserves_lifecycle_and_limits_selector_work(tmp_path, monkeypatch):
    from trading.data import storage

    feed = FrozenFeed(publish_dataset(tmp_path, _fixture(64)))
    for key in ("syn:ALPHA", "syn:BETA", "syn:GAMMA", "syn:UNKNOWN"):
        assert feed.instrument_history(key) == tuple(
            r for r in feed.dataset.instruments if r.instrument_id == key
        )
        assert feed.candle_history(key) == tuple(
            r for r in feed.dataset.candles if r.instrument_id == key
        )
    cutoff = feed.dataset.sessions[2].open_at
    assert storage.query_as_of(feed, cutoff, "syn:UNKNOWN") == ()
    assert storage.query_as_of(feed, cutoff) == storage.select_as_of(feed.dataset.candles, cutoff)
    original = storage.select_as_of
    visited = []

    def counted(rows, at, instrument_id=None):
        assert rows is feed.candle_history(instrument_id)
        visited.append(len(rows))
        return original(rows, at, instrument_id)

    monkeypatch.setattr(storage, "select_as_of", counted)
    _scan(feed, 1)
    assert visited == [32] * 5
