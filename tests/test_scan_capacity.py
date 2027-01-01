"""Offline capacity measurements use a real scanner and synthetic clocks for visibility."""

import pytest

from trading.simulation.scan_load import _latency, benchmark


def test_staged_scan_delays_and_recovery(tmp_path):
    result = benchmark(tmp_path, 50, cycles=2)
    assert len(result["bounded_scan_ms"]) == 6
    assert min(result["bounded_scan_ms"]) >= 0
    assert result["latency_ms"] == _latency(result["bounded_scan_ms"])
    assert result["first_scan_ms"] == result["bounded_scan_ms"][0]
    assert result["warm_latency_ms"] == _latency(result["bounded_scan_ms"][1:])
    assert result["overflow_rejected"]
    reference = result["reference"]
    assert reference["coverage"]["universe"] == 50
    assert reference["coverage"]["candidates"] == 46
    assert reference["behind_latest_bar"] == []
    first, before, recovered = result["samples"]
    assert [s["seconds_after_bar"] for s in result["samples"]] == [2, 11, 12]
    for sample in result["samples"]:
        assert sample["capacity"] == sample["coverage"]["watched"] == 25
        assert sample["coverage"]["monitor_only"] == 2
        assert sample["coverage"]["capacity_omissions"] == sample["missed_capacity"] == 23
        assert sample["pending_bar_age_seconds"] == sample["seconds_after_bar"]
    for sample in (first, before):
        assert sample["behind_latest_bar"] == ["syn:LOAD0000", "syn:LOAD0046"]
        assert sample["held_bar_age_seconds"] == 60 + sample["seconds_after_bar"]
        assert sample["coverage"]["gaps"] == sample["missed_delayed"] == 1
        assert sample["coverage"]["candidates"] == 22
    assert recovered["behind_latest_bar"] == []
    assert recovered["held_bar_age_seconds"] == 12
    assert recovered["missed_delayed"] == 0
    assert recovered["coverage"]["candidates"] == 23


@pytest.mark.parametrize("limit", [2, 3, 8])
def test_capacity_boundaries(tmp_path, limit):
    result = benchmark(tmp_path, 8, limit)
    for sample in result["samples"]:
        assert sample["coverage"]["monitor_only"] == 2
        assert sample["missed_capacity"] == max(0, 6 - limit)
        # A delayed name outside the watchlist counts only as a capacity omission.
        delayed = int(limit > 2 and sample["seconds_after_bar"] < 12)
        assert sample["missed_delayed"] == delayed
        assert sample["coverage"]["candidates"] == min(4, limit - 2) - delayed


@pytest.mark.parametrize("size,limit", [(7, 2), (51, 3), (2050, 2), (8, 1), (8, 9), (8, True)])
def test_invalid_plan_never_publishes(tmp_path, size, limit):
    with pytest.raises(ValueError):
        benchmark(tmp_path, size, limit)
    assert not list(tmp_path.iterdir())


def test_nearest_rank_percentiles():
    assert _latency(list(range(102, 0, -1))) == {"p50": 51, "p95": 97, "p99": 101}
