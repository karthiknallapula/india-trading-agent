"""Independent calendar, coverage and point-in-time expectations for extended-v1."""

from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest

from trading.data.storage import load_dataset, publish_dataset, query_as_of
from trading.data.synthetic import generate_synthetic
from trading.data.validation import validate_dataset


def test_extended_calendar_and_seed():
    data = generate_synthetic(extended=True)
    assert data == generate_synthetic(42, extended=True)
    assert data.candles[0] != generate_synthetic(43, extended=True).candles[0]
    coverage = validate_dataset(data)
    assert (coverage.expected_slots, coverage.observed_slots, coverage.candle_rows) == (
        1100,
        1099,
        1101,
    )
    assert len(coverage.missing) == len(coverage.suspect) == 1
    assert not coverage.incomplete
    for symbol in ("syn:ALPHA", "syn:BETA"):
        rows = [c for c in data.candles if c.instrument_id == symbol]
        for day, minutes in [(5, range(375)), (6, [*range(47), *range(60, 98)])]:
            origin = datetime(2026, 1, day, 3, 45, tzinfo=UTC)
            bars = [c for c in rows if c.start_at.day == day]
            assert [c.start_at for c in bars] == [origin + timedelta(minutes=m) for m in minutes]
            assert all(c.available_at == c.end_at + timedelta(seconds=2) for c in bars)
            if day == 5:
                assert all(a.close == b.open for a, b in pairwise(bars))
                assert all(c.volume > 0 for c in bars)
            elif symbol == "syn:BETA":
                assert all(
                    c.open == c.high == c.low == c.close and c.volume == 0 for c in bars[:47]
                )
                assert all(c.volume > 0 for c in bars[47:])


def test_extended_storage_and_replay(tmp_path):
    original = publish_dataset(tmp_path, generate_synthetic())
    data = generate_synthetic(extended=True)
    path = publish_dataset(tmp_path, data)
    assert original.name == "seed-42" and path.name == "extended-v1-seed-42"
    assert len(load_dataset(original)[0].candles) == 27
    loaded, manifest = load_dataset(path)
    assert manifest.artifact_version == path.name
    assert set(c.context.trace_id for c in loaded.candles) == {
        c.context.trace_id for c in data.candles
    }
    with pytest.raises(FileExistsError):
        publish_dataset(tmp_path, data)
    origin = datetime(2026, 1, 7, 3, 45, tzinfo=UTC)

    def snapshot(seconds, symbol):
        rows = query_as_of(
            path, origin + timedelta(seconds=seconds), "syn:" + symbol, start_at=origin
        )
        return {int((c.start_at - origin).total_seconds() // 60): c for c in rows}

    assert 14 not in snapshot(989, "ALPHA")
    assert 14 in snapshot(990, "ALPHA")
    before = snapshot(1379, "BETA")[19]
    after = snapshot(1380, "BETA")[19]
    assert (before.revision, after.revision) == (0, 1)
    assert after.volume == before.volume + 17 and after.close == before.high > before.close
    assert 49 in snapshot(3179, "BETA")
    assert 49 not in snapshot(3180, "BETA")
    assert set(snapshot(5500, "ALPHA")) == set(range(90)) - {34}
    assert set(snapshot(5500, "BETA")) == set(range(90)) - {49}
    assert len(query_as_of(path, origin + timedelta(hours=2))) == 1098
