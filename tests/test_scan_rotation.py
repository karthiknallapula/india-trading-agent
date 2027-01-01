"""Partial publication gaps must not contaminate other scan slots."""

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.research.scanner import PriorSessionCache
from trading.simulation.scan_load import load_key, wide_roster
from trading.simulation.scan_rotation import (
    ARRIVALS,
    CHECKPOINTS,
    checkpoint,
    interrupted,
    rehearse,
)


def test_rotation_and_staggered_recovery(tmp_path):
    samples = rehearse(tmp_path)["samples"]
    assert [s["seconds"] for s in samples] == [182, 242, 302, 312, 362, 422, 431.999999, 432]
    held, pending, extra, rotated, delayed, healthy = map(load_key, (0, 1, 2, 10, 12, 13))
    for s in samples:
        assert s["watchlist"][:2] == (held, pending)
        assert len(s["watchlist"]) == 5
        assert healthy in s["candidates"]
        assert s["capacity_omissions"] == 9
    assert samples[1]["added"] == samples[2]["removed"] == [extra]
    assert samples[1]["removed"] == samples[2]["added"] == [rotated]
    assert samples[1]["research_gaps"] == [delayed]
    assert samples[2]["research_gaps"] == [rotated, delayed]
    assert samples[2]["monitor_gaps"] == [held, pending]
    assert samples[3]["monitor_gaps"] == [held]
    assert samples[4]["monitor_gaps"] == []
    assert [len(s["candidates"]) for s in samples] == [3, 1, 1, 2, 2, 2, 2, 3]
    assert samples[-1]["candidates"] == samples[0]["candidates"] == [rotated, delayed, healthy]


@pytest.mark.parametrize("arrival", [432, None])
def test_newer_minutes_cannot_repair_rsi_gap(tmp_path, arrival):
    key = load_key(10)
    feed = FrozenFeed(publish_dataset(tmp_path, interrupted(wide_roster(16), {key: arrival})))
    report, _ = checkpoint(feed, 431.999999)
    row = next(r for r in report.rows if r.instrument_id == key)
    assert not row.candidates and len(row.snapshot.gaps) == 1
    features = {f.spec.name: f for f in row.snapshot.features}
    assert features["sma"].value is not None
    assert features["rsi"].reason == "INPUT_GAP"
    report, _ = checkpoint(feed, 432)
    row = next(r for r in report.rows if r.instrument_id == key)
    assert bool(row.candidates) == (arrival is not None)
    if arrival is not None:
        assert row.snapshot.inputs[3].available_at == report.as_of
    else:
        assert "INPUT_GAP" in row.reasons


def test_cache_cannot_leak_later_recovery_into_earlier_scan(tmp_path):
    feed = FrozenFeed(publish_dataset(tmp_path, interrupted(wide_roster(16), ARRIVALS)))
    cache = PriorSessionCache()
    for seconds in reversed(CHECKPOINTS):
        assert checkpoint(feed, seconds, cache) == checkpoint(feed, seconds)
