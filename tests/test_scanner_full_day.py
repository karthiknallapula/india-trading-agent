"""SYN-7. Full-length fictional sessions with delayed minute publication."""

import sys
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from time import perf_counter

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.domain.reference import SessionKind
from trading.research.aggregation import aggregate_as_of
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec

MINUTE = timedelta(minutes=1)
LAG = timedelta(seconds=2)
LENGTH = 375
CONFIG = ScanConfig(
    version="syn7-v1",
    capacity=4,
    min_volume=1,
    min_turnover=Decimal(0),
    min_range_fraction=Decimal(0),
    specs=(FeatureSpec(minutes=1, name="sma", period=3),),
)


def _key(index):
    return f"syn:DAY{index:04d}"


def _full_day(template):
    close = template.open_at + LENGTH * MINUTE
    segment = template.segments[0].model_copy(update=dict(close_at=close))
    fields = dict(kind=SessionKind.REGULAR, close_at=close, segments=(segment,))
    return template.model_copy(update=fields)


def _fixture(size):
    base = generate_session()
    sessions = tuple(_full_day(s) for s in base.sessions)
    instruments, eligibility, candles = [], [], []
    sample = base.candles[0]
    for i in range(size):
        key = _key(i)
        fields = dict(instrument_id=key, symbol=f"SYNDAY{i:04d}")
        instruments.append(base.instruments[0].model_copy(update=fields))
        eligibility.append(base.eligibility[0].model_copy(update=dict(instrument_id=key)))
        for day, session in enumerate(sessions):
            # Today's reversed volume order must never replace yesterday's ranking.
            volume = 1000 + (size - i if day else i)
            for m in range(LENGTH):
                start = session.open_at + m * MINUTE
                available = start + MINUTE + LAG
                price = Decimal(100 + i + m) if day else Decimal(100)
                context = sample.context.model_copy(
                    update=dict(
                        session_id=session.session_id,
                        trace_id=f"day-{day}-{i}-{m}",
                        recorded_at=available,
                    )
                )
                fields = dict(
                    instrument_id=key,
                    context=context,
                    start_at=start,
                    end_at=start + MINUTE,
                    available_at=available,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=volume,
                )
                candles.append(sample.model_copy(update=fields))
    return replace(
        base,
        instruments=tuple(instruments),
        eligibility=tuple(eligibility),
        sessions=sessions,
        candles=tuple(candles),
    )


def _check_scan(feed, size, session, minute):
    at = session.open_at + minute * MINUTE + LAG
    started = perf_counter()
    report = scan(feed, session.session_id, at, CONFIG)
    seconds = perf_counter() - started
    assert report.coverage["ranked"] == size
    assert report.coverage["candidates"] == (4 if minute >= 3 else 0)
    assert report.watchlist == tuple(_key(size - j) for j in range(1, 5))
    rows = {r.instrument_id: r for r in report.rows}
    for i in range(size):
        row = rows[_key(i)]
        assert row.rank == size - i
        assert row.metrics.volume == (1000 + i) * LENGTH
        if not row.watched:
            assert row.snapshot is None
            continue
        snapshot = row.snapshot
        assert snapshot.watermark == at
        assert len(snapshot.inputs) == minute
        assert all(ref.available_at <= at for ref in snapshot.inputs)
        feature = snapshot.features[0]
        assert feature.window_end == at - LAG
        if minute < 3:
            assert feature.reason == "WARMUP"
        else:
            assert feature.value == Decimal(100 + i + minute - 2)
    return seconds


def _check_close(feed, session, size):
    close = session.close_at
    sid = session.session_id
    with pytest.raises(ValueError, match="No active continuous session"):
        scan(feed, sid, close, CONFIG)
    key = _key(size - 1)
    at_close = aggregate_as_of(feed, key, sid, close, (5,))[5]
    assert at_close[-1].missing == (close - MINUTE,)
    final = aggregate_as_of(feed, key, sid, close + LAG, (5,))[5]
    assert len(final) == 75
    assert all(w.status == "READY" for w in final)
    assert sum(w.bar.volume for w in final) == LENGTH * 1001
    assert final[-1].bar.close == Decimal(100 + size - 1 + LENGTH - 1)


@pytest.mark.parametrize(
    "size",
    [
        8,
        pytest.param(256, marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux load")),
    ],
)
def test_full_day_repeated_scans(tmp_path, capsys, size):
    feed = FrozenFeed(publish_dataset(tmp_path, _fixture(size)))
    assert len(feed.dataset.candles) == 2 * LENGTH * size
    session = feed.dataset.sessions[1]
    checkpoints = (2, 3, *range(30, LENGTH, 30), LENGTH - 1)
    times = [_check_scan(feed, size, session, minute) for minute in checkpoints]
    _check_close(feed, session, size)
    with capsys.disabled():
        print(
            f"SYN-7 size={size} scans={len(times)} seconds={sum(times):.3f} "
            f"slowest_seconds={max(times):.3f}"
        )
