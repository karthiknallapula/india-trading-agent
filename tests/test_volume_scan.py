"""Integration checks from counter receipts through the published feed and scanner."""

from datetime import timedelta
from decimal import Context, Decimal, localcontext

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation.volume_recovery import MINUTE, fixture
from trading.simulation.volume_scan import (
    OTHER,
    TARGET,
    counter_dataset,
    delayed_stream,
    inspect,
    rehearse,
)

SESSIONS, READINGS, _ = fixture()
START = SESSIONS[-1].open_at
BOUNDARY = START + 5 * MINUTE
US = timedelta(microseconds=1)


def test_staggered_feature_recovery(tmp_path):
    samples = rehearse(tmp_path)["samples"]
    assert [s["missing_minutes"] for s in samples] == [0, 1, 2, 2, 2, 2, 0]
    assert all(s["candidates"] == [OTHER] for s in samples[1:-1])
    assert samples[0]["candidates"] == samples[-1]["candidates"] == [TARGET, OTHER]
    assert samples[3]["features"]["volume_ratio"] == "INPUT_GAP"
    assert samples[4]["features"]["volume_ratio"] == samples[-1]["features"]["volume_ratio"]
    assert samples[-2]["features"]["vwap_proxy"] == "INPUT_GAP"


def test_recovered_arithmetic_and_no_lookahead(tmp_path):
    readings, receipt = delayed_stream()
    feed = FrozenFeed(publish_dataset(tmp_path, counter_dataset(reversed(readings))))
    row = inspect(feed, receipt)[TARGET]
    assert [ref.available_at for ref in row.snapshot.inputs[4:6]] == [receipt, receipt]
    bars = sorted(
        (
            c
            for c in generate_session().candles
            if c.instrument_id == TARGET and START <= c.start_at < receipt and c.end_at <= receipt
        ),
        key=lambda c: c.end_at,
    )
    assert len(bars) == 10
    with localcontext(Context(prec=34)):
        ratio = Decimal(3 * bars[-1].volume) / sum(c.volume for c in bars[-4:-1])
        vwap = sum((c.high + c.low + c.close) / 3 * c.volume for c in bars) / sum(
            c.volume for c in bars
        )
    assert {f.spec.name: f.value for f in row.snapshot.features} == {
        "volume_ratio": ratio,
        "vwap_proxy": vwap,
    }
    early = inspect(feed, receipt - US)[TARGET]
    assert not early.candidates
    assert [g.start_at for g in early.snapshot.gaps] == [BOUNDARY - MINUTE, BOUNDARY]
    assert all(ref.available_at < receipt for ref in early.snapshot.inputs)


@pytest.mark.parametrize("conflict", [True, False])
def test_late_retransmission(tmp_path, conflict):
    original = next(r for r in READINGS if r.instrument_id == TARGET and r.boundary == BOUNDARY)
    receipt = START + 11 * MINUTE + timedelta(seconds=10)
    extra = original.model_copy(
        update={"received": receipt, "shares": original.shares + int(conflict)}
    )
    feed = FrozenFeed(publish_dataset(tmp_path, counter_dataset([*READINGS, extra])))
    assert inspect(feed, receipt - US)[TARGET].candidates
    rows = inspect(feed, receipt)
    assert rows[OTHER].candidates
    assert bool(rows[TARGET].candidates) == (not conflict)
    if conflict:
        assert [(g.revision, g.reason) for g in rows[TARGET].snapshot.gaps] == [
            (1, "INCOMPLETE")
        ] * 2
    else:
        assert not rows[TARGET].snapshot.gaps


@pytest.mark.parametrize("mode", ["reset", "missing", "zero"])
def test_unresolved_and_zero_are_distinct(tmp_path, mode):
    stream = []
    for r in READINGS:
        if r.instrument_id == TARGET and r.boundary >= BOUNDARY:
            if mode == "missing" and r.boundary == BOUNDARY:
                continue
            if mode == "reset":
                r = r.model_copy(update={"epoch": 1})
            if mode == "zero":
                previous = next(
                    v
                    for v in READINGS
                    if v.instrument_id == TARGET and v.boundary == BOUNDARY - MINUTE
                )
                r = r.model_copy(update={"shares": previous.shares})
        stream.append(r)
    feed = FrozenFeed(publish_dataset(tmp_path, counter_dataset(stream)))
    end = START + 12 * MINUTE
    assert inspect(feed, end)[TARGET].snapshot.gaps[-1].start_at == end - MINUTE
    row = inspect(feed, end + timedelta(seconds=2))[TARGET]
    assert not row.candidates
    features = {f.spec.name: f for f in row.snapshot.features}
    if mode == "zero":
        assert not row.snapshot.gaps
        assert features["volume_ratio"].reason == "ZERO_BASELINE"
        assert features["vwap_proxy"].value is not None
        first = inspect(feed, BOUNDARY + timedelta(seconds=2))[TARGET]
        assert first.candidates
        assert next(f.value for f in first.snapshot.features if f.spec.name == "volume_ratio") == 0
    else:
        assert len(row.snapshot.gaps) == (1 if mode == "reset" else 2)
        assert features["volume_ratio"].value is not None
        assert features["vwap_proxy"].reason == "INPUT_GAP"
