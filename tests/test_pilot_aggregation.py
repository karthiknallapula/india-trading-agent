"""Offline five-minute verification on synthetic pilot archives."""

import base64
import json
import sys
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_pilot_reconciliation import LATER, batch

from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS, OPEN
from trading.data.history_quality import MINUTE
from trading.data.pilot_review import __main__ as cli
from trading.data.pilot_review import aggregation as agg
from trading.data.pilot_review import review
from trading.data.upstox_mock import HistoricalMinute
from trading.domain.reference import IST


@pytest.fixture
def rows():
    start = datetime.combine(DAYS[0], OPEN, IST)
    return [
        HistoricalMinute(
            "INFY",
            start + i * MINUTE,
            tuple(map(Decimal, (100 + i, 110 + i, 90 + i, 101 + i))),
            i + 1,
            AT,
        )
        for i in range(375)
    ]


def test_exact_bars(rows):
    rows[2] = replace(rows[2], prices=tuple(map(Decimal, (102, 999, 1, 103))))
    bars = agg.session_bars("INFY", DAYS[0], rows, AT)
    assert len(bars) == 75
    assert bars[0].prices == (100, 999, 1, 105)
    assert bars[0].volume == 15 and bars[0].retrieved_at == AT
    assert bars[-1].prices == (470, 484, 460, 475)
    assert bars[-1].start.strftime("%H:%M") == "15:25"
    assert sum(b.volume for b in bars) == sum(range(1, 376))


@pytest.mark.parametrize(
    "fault", ["missing", "duplicate", "shift", "symbol", "receipt", "zero", "overflow", "tail"]
)
def test_bad_grid(rows, fault):
    match fault:
        case "missing":
            rows.pop(2)
        case "duplicate":
            rows[4] = rows[3]
        case "shift":
            rows[0] = replace(rows[0], start=rows[0].start - MINUTE)
        case "symbol":
            rows[5] = replace(rows[5], instrument_id="TCS")
        case "receipt":
            rows[5] = replace(rows[5], retrieved_at=LATER)
        case "zero":
            rows[5] = replace(rows[5], volume=0)
        case "overflow":
            rows[5] = replace(rows[5], volume=2**63 - 1)
        case "tail":
            rows.append(replace(rows[-1], start=rows[-1].start + MINUTE))
    with pytest.raises(ValueError):
        agg.session_bars("INFY", DAYS[0], rows, AT)


@pytest.mark.parametrize("field", range(5))
def test_detects_corrupt_bar_even_with_conserved_volume(monkeypatch, rows, field):
    bars = list(agg._bars(rows))
    if field == 4:
        bars[0] = replace(bars[0], volume=bars[0].volume + 1)
        bars[1] = replace(bars[1], volume=bars[1].volume - 1)
    else:
        prices = list(bars[0].prices)
        prices[field] += 1
        bars[0] = replace(bars[0], prices=tuple(prices))
    monkeypatch.setattr(agg, "_bars", lambda _: bars)
    with pytest.raises(ValueError, match="OHLCV"):
        agg.session_bars("INFY", DAYS[0], rows, AT)


def test_move_boundaries(rows):
    volumes = [100, 999, 9990, 999, 1000, 25000, 250, 25000]
    observations = [replace(row, volume=v) for row, v in zip(rows, volumes, strict=False)]
    assert [move[1:] for move in agg._moves(observations)] == [
        ("up", "10_to_under_25x", False),
        ("down", "10_to_under_25x", True),
        ("up", "25_to_under_100x", False),
        ("down", "100x_or_more", True),
        ("up", "100x_or_more", True),
    ]


def synthetic():
    lines = batch().splitlines()
    name, encoded = lines[0].split()
    body = json.loads(base64.b64decode(encoded))
    candles = body["data"]["candles"]
    regular = sorted(
        (c for c in candles if c[0][:10] == str(DAYS[0]) and c[0][11:16] < "15:30"),
        key=lambda c: c[0],
    )
    for i in range(1, 205, 3):
        regular[i][5] = 100000
    lines[0] = name + b" " + base64.b64encode(json.dumps(body).encode())
    return b"\n".join(lines)


def test_offline_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    payload = synthetic()
    name = pilot._save(*pilot._batch(payload, AT), AT)
    snapshot = capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return LATER

    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli.subprocess, "run", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sys, "argv", ["pilot_review", "reconcile", name, "--five-minute"])
    assert cli.main() == 2
    assert not capsys.readouterr().out
    pin = archive.store(payload, LATER)
    before = set(tmp_path.rglob("*"))
    assert cli.main() == 0
    assert before == set(tmp_path.rglob("*"))
    out = capsys.readouterr().out
    for private in (snapshot, pin, name, "100000", "prices", "candles"):
        assert private not in out
    result = json.loads(out)
    assert result["status"] == "REVIEW"
    summary = result["aggregation"]
    assert summary["five_minute_bars"] == 1875
    assert summary["regular_minutes"] == 9375
    assert summary["sessions"] == 25 and summary["bars_per_session"] == 75
    assert summary["independent_bars_compared"] == 0
    assert summary["excluded_minutes"] == 245
    assert summary["volume_conserved"] and summary["ohlcv_checked"]
    moves = summary["volume_moves"]
    assert moves["total"] == result["history"]["warnings"]["VOLUME_MOVE"] == 136
    assert moves["affected_sessions"] == 1
    assert moves["by_instrument"] == {"RELIANCE": 136}
    assert moves["by_date"] == {str(DAYS[0]): 136}
    assert moves["direction"] == dict(up=68, down=68)
    assert moves["magnitude"] == {"100x_or_more": 136}
    assert moves["immediate_reversals"] == 68
    assert sum(moves["by_hour_ist"].values()) == 136
    other = archive.store(batch(), LATER)
    assert cli.main() == 2
    assert not capsys.readouterr().out
    mismatch = review(snapshot, LATER, report=name, history_pin=other, aggregate=True)
    assert mismatch["status"] == "BLOCKED" and "aggregation" not in mismatch
    next(tmp_path.rglob(pin + ".ita-history")).write_bytes(b"broken")
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--history", pin])
    assert cli.main() == 2
    assert pin not in capsys.readouterr().err
