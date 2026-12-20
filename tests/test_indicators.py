"""Hand-calculated examples and verified replay integration."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from fractions import Fraction
from itertools import pairwise
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain.reference import Direction, SegmentKind, SessionSegment
from trading.research.aggregation import Bar, Window, _windows, aggregate_as_of
from trading.research.indicators import GAP, WARMUP, indicators
from trading.research.snapshot import Feature, FeatureSpec
from trading.research.strategy import rsi_fixture


def series(prices, volumes):
    template = generate_synthetic().candles[0]
    windows = []
    for i, (p, v) in enumerate(zip(prices, volumes, strict=True)):
        start = template.start_at + timedelta(minutes=i)
        end = start + timedelta(minutes=1)
        price = D(p)
        fields = dict(
            open=price, high=price + 1, low=price - 1, close=price, volume=v, available_at=end
        )
        c = template.model_copy(update=dict(**fields, start_at=start, end_at=end))
        windows.append(
            Window(
                c.instrument_id,
                c.context.session_id,
                template.start_at,
                1,
                start,
                end,
                Bar(**fields, inputs=(c,)),
                (),
            )
        )
    return tuple(windows)


def test_hand_calculated():
    rows = series([10, 12, 14, 12, 16], [10, 20, 30, 40, 50])
    with localcontext() as ctx:
        ctx.prec = 5
        a, b, c, d, e = indicators(rows, 3)
    assert a.sma == b.atr == c.rsi == c.volume_ratio == WARMUP
    assert c.sma.value == c.ema.value == 12
    assert c.atr.value == D("2.666666666666666666666666666666667")
    assert d.sma.value == D("12.66666666666666666666666666666667")
    assert d.ema.value == 12 and e.ema.value == 14
    assert d.volume_ratio.value == 2 and d.vwap_proxy.value == D("12.4")
    # True ranges 2,3,3,3,5. Wilder means at the fifth bar are 95/27,
    # 20/9 and 4/9 for ATR, gains and losses respectively.
    assert abs(e.atr.value * 27 - 95) < D("1e-24")
    assert abs(d.rsi.value * 3 - 200) < D("1e-24")
    assert abs(e.rsi.value * 6 - 500) < D("1e-24")
    assert indicators(rows, 3) == (a, b, c, d, e)


@pytest.mark.parametrize("prices,expected", [([1, 2, 3], 100), ([3, 2, 1], 0), ([2, 2, 2], 50)])
def test_rsi_edges(prices, expected):
    result = indicators(series(prices, [0, 0, 3]), 2)
    assert result[-1].rsi.value == expected
    assert result[1].vwap_proxy.reason == "ZERO_VOLUME"
    assert result[2].volume_ratio.reason == "ZERO_BASELINE"
    assert result[2].vwap_proxy.value == prices[-1]


def test_invalid_requests():
    rows = series([1, 2, 3], [1, 1, 1])
    for n in (True, 0, -1, 1.5):
        with pytest.raises(ValueError):
            indicators(rows, n)
    for invalid in (
        rows[1:],
        rows[:1] + rows[2:],
        rows + rows,
        (rows[0], replace(rows[1], instrument_id="other")),
    ):
        with pytest.raises(ValueError):
            indicators(invalid, 1)
    assert indicators((), 1) == ()
    assert indicators(rows, 1)[-1].ema.value == 3


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("features"), generate_synthetic(extended=True))


def replay(path, day, seconds, symbol="ALPHA"):
    t = datetime(2026, 1, day, 3, 45, tzinfo=UTC) + timedelta(seconds=seconds)
    return aggregate_as_of(path, "syn:" + symbol, f"extended-{day}", t)


def test_vwap_matches_source_minutes(path):
    data = replay(path, 5, 375 * 60 + 2)
    minutes = indicators(data[1], 3)
    for n in (5, 15, 30):
        for i, x in enumerate(indicators(data[n], 14)):
            assert x.vwap_proxy == minutes[(i + 1) * n - 1].vwap_proxy
    assert indicators(data[30], 14)[-1].rsi == WARMUP


def test_segment_reset(path):
    result = indicators(replay(path, 6, 6000, "BETA")[5], 3)
    assert result[8].vwap_proxy.reason == "ZERO_VOLUME"
    assert result[9].ema == result[9].atr == result[9].rsi == WARMUP
    assert result[9].vwap_proxy.value is not None


def test_gap_and_late_repair(path):
    assert indicators(replay(path, 7, 989)[1], 3)[-1].ema == GAP
    assert indicators(replay(path, 7, 990)[1], 3)[-1].ema.value is not None
    result = indicators(replay(path, 7, 5500)[1], 3)
    assert result[36].sma == result[37].volume_ratio == GAP
    assert result[37].sma.value is not None and result[38].volume_ratio.value is not None
    last = result[-1]
    assert last.ema == last.rsi == last.atr == last.vwap_proxy == GAP


def test_revision_replay(path):
    before = indicators(replay(path, 7, 1379, "BETA")[5], 2)
    after = indicators(replay(path, 7, 1380, "BETA")[5], 2)
    assert before[:-1] == after[:-1]
    assert before[-1].ema != after[-1].ema
    assert before[-1].vwap_proxy != after[-1].vwap_proxy
    assert indicators(replay(path, 7, 3180, "BETA")[5], 2)[-1].ema == GAP


def test_rsi_comparison_policy():
    rows = series([10, 10, 8, 10], [1] * 4)
    reading = indicators(rows, 3)[-1].rsi
    f = Feature(
        spec=FeatureSpec(minutes=1, name="rsi", period=3),
        window_end=rows[-1].end_at,
        input_count=4,
        value=reading.value,
        reason=None,
    )
    assert rsi_fixture((f,)) is None
    for value, side in [
        ("50.0000000000000000005", None),
        ("49.9999999999999999995", None),
        ("50.00000000000000000051", Direction.LONG),
        ("49.99999999999999999949", Direction.SHORT),
        ("0", Direction.SHORT),
        ("100", Direction.LONG),
    ]:
        assert rsi_fixture((f.model_copy(update={"value": D(value)}),)) == side


def smoothed(values, n, weight):
    # Exact closed-form weighted sum, independent of the incremental Decimal update.
    tail = values[n:]
    decay = 1 - weight
    return Fraction(sum(values[:n]), n) * decay ** len(tail) + sum(
        weight * x * decay**i for i, x in enumerate(reversed(tail))
    )


@settings(max_examples=64, derandomize=True, deadline=None)
@given(
    st.lists(st.tuples(st.integers(2, 10**7), st.integers(1, 10**5)), min_size=10, max_size=20),
    st.integers(1, 8),
)
def test_fraction_oracle(points, n):
    prices, volumes = zip(*points, strict=True)
    rows = series(prices, volumes)
    result = indicators(rows, n)[-1]
    deltas = [b - a for a, b in pairwise(prices)]
    gains = smoothed([max(0, x) for x in deltas], n, Fraction(1, n))
    losses = smoothed([max(0, -x) for x in deltas], n, Fraction(1, n))
    ranges = [2] + [max(2, 1 + abs(x)) for x in deltas]
    expected = dict(
        sma=Fraction(sum(prices[-n:]), n),
        ema=smoothed(prices, n, Fraction(2, n + 1)),
        atr=smoothed(ranges, n, Fraction(1, n)),
        rsi=100 * gains / (gains + losses) if gains + losses else Fraction(50),
        vwap_proxy=Fraction(sum(p * v for p, v in points), sum(volumes)),
        volume_ratio=Fraction(volumes[-1] * n, sum(volumes[-1 - n : -1])),
    )
    for name, exact in expected.items():
        actual = Fraction(getattr(result, name).value)
        assert abs(actual - exact) <= max(1, abs(exact)) * Fraction(1, 10**30), name


@settings(max_examples=32, derandomize=True, deadline=None)
@given(st.lists(st.integers(2, 10**6), min_size=10, max_size=10), st.integers(0, 9))
def test_aggregation_oracle(prices, hole):
    rows = series(prices, list(range(1, 11)))
    first = rows[0]
    end = rows[-1].end_at
    session = SimpleNamespace(
        session_id=first.session_id,
        segments=(
            SessionSegment(kind=SegmentKind.CONTINUOUS, open_at=first.start_at, close_at=end),
        ),
    )
    candles = {w.start_at: w.bar.inputs[0] for w in rows}

    def aggregate():
        return _windows(session, first.instrument_id, end, 5, candles)

    complete = aggregate()
    for i, w in enumerate(complete):
        ps = prices[i * 5 : i * 5 + 5]
        b = w.bar
        assert (b.open, b.high, b.low, b.close, b.volume, b.available_at) == (
            ps[0],
            max(ps) + 1,
            min(ps) - 1,
            ps[-1],
            15 + 25 * i,
            w.end_at,
        )
    del candles[rows[hole].start_at]
    partial = aggregate()
    assert partial[hole // 5].missing == (rows[hole].start_at,)
    assert partial[hole // 5].bar is None
    assert partial[1 - hole // 5] == complete[1 - hole // 5]
