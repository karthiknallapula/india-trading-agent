"""Replay against actual fixture partitions and the DuckDB revision selector."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.research.aggregation import aggregate_as_of


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("bars"), generate_synthetic(extended=True))


def read(path, day, seconds, symbol="ALPHA"):
    t = datetime(2026, 1, day, 3, 45, tzinfo=UTC) + timedelta(seconds=seconds)
    return aggregate_as_of(path, "syn:" + symbol, f"extended-{day}", t)


def test_full_session(path):
    result = read(path, 5, 375 * 60 + 2)
    for n, count in [(1, 375), (5, 75), (15, 25), (30, 12)]:
        assert len(result[n]) == count
        for w in result[n]:
            assert w.status == "READY" and not w.missing
            assert len(w.bar.inputs) == n
            assert w.bar.available_at == w.end_at + timedelta(seconds=2)
            assert w.bar.inputs[0].start_at == w.start_at
            assert w.bar.inputs[-1].end_at == w.end_at
    b = result[5][0].bar
    assert (b.open, b.high, b.low, b.close) == tuple(
        map(Decimal, ("102.50", "102.75", "102.10", "102.40"))
    )
    assert b.volume == 1869


def test_release_and_open_window(path):
    assert not read(path, 5, 299)[5]
    w = read(path, 5, 300)[5][0]
    assert w.status == "INPUT_GAP" and w.missing == (w.start_at + timedelta(minutes=4),)
    assert read(path, 5, 302)[5][0] == read(path, 5, 599)[5][-1]


def test_break_and_tails(path):
    result = read(path, 6, 6000, "BETA")
    for n, count in [(1, 85), (5, 16), (15, 5), (30, 2)]:
        windows = result[n]
        assert len(windows) == count
        first = windows[0].start_at
        restart = first + timedelta(hours=1)
        assert windows[47 // n].start_at == restart
        for w in windows:
            if w.start_at < restart:
                assert w.end_at <= first + timedelta(minutes=47)
                assert w.bar.volume == 0
            else:
                assert w.segment_open == restart and w.bar.volume > 0


def test_delay_and_permanent_gap(path):
    early = read(path, 7, 989)
    late = read(path, 7, 990)
    for n in (1, 5, 15):
        assert early[n][14 // n].bar is None
        assert late[n][14 // n].bar.available_at == datetime(2026, 1, 7, 4, 1, 30, tzinfo=UTC)
    for n, windows in read(path, 7, 5500).items():
        assert [i for i, w in enumerate(windows) if w.bar is None] == [34 // n]


def test_revisions_and_invalidation(path):
    before = read(path, 7, 1379, "BETA")[5][3].bar
    after = read(path, 7, 1380, "BETA")[5][3].bar
    assert after.volume == before.volume + 17 and after.close > before.close
    assert (before.inputs[-1].revision, after.inputs[-1].revision) == (0, 1)
    assert read(path, 7, 3179, "BETA")[5][9].bar is not None
    for n, windows in read(path, 7, 5500, "BETA").items():
        assert [i for i, w in enumerate(windows) if w.bar is None] == [49 // n]


def test_bad_requests(path):
    t = datetime(2026, 1, 5, 5, tzinfo=UTC)
    for intervals in ((), (True,), (5, 5), (10,)):
        with pytest.raises(ValueError, match="intervals"):
            aggregate_as_of(path, "syn:ALPHA", "extended-5", t, intervals)
    with pytest.raises(ValueError, match="aware"):
        aggregate_as_of(path, "syn:ALPHA", "extended-5", t.replace(tzinfo=None))
    with pytest.raises(ValueError, match="instrument"):
        read(path, 5, 300, "UNKNOWN")
    with pytest.raises(ValueError, match="session"):
        read(path, 8, 300)
