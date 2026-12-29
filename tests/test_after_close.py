"""Synthetic after-close reconciliation, separate from regular OHLCV."""

import json
import sys
from datetime import datetime
from unittest.mock import Mock

import pytest
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_native_five import NOW, inputs, payload
from test_pilot_reconciliation import LATER

from trading.data import native_five as native
from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import CLOSE, DAYS
from trading.data.history_quality import MINUTE
from trading.data.native_five import __main__ as cli
from trading.data.native_five.after_close import reconcile
from trading.domain.reference import IST

START = datetime.combine(DAYS[0], CLOSE, IST)


@pytest.fixture
def volumes():
    minutes = {}
    bars = {}
    for symbol in reader.SAMPLE:
        for day in DAYS:
            start = datetime.combine(day, CLOSE, IST)
            for i in range(10):
                minutes[symbol, start + i * MINUTE] = 0 if i < 8 else i
            bars[symbol, start] = 0
            bars[symbol, start + 5 * MINUTE] = 17
    return minutes, bars


def test_complete_including_zero_and_multiple_positive(volumes):
    result = reconcile(*volumes)
    assert result["status"] == "REVIEW"
    assert result["minutes"] == dict(observed=250, positive=50, zero=200)
    assert result["native_bars"] == dict(observed=50, positive=25, zero=25)
    assert result["window_volume_outcomes"] == {"match": 50}
    assert result["session_volume_outcomes"] == {"match": 25}
    assert not result["exceptions"]


@pytest.mark.parametrize(
    ("minute", "volume", "outcome", "status"),
    [
        (7, 17, "partial_equal", "REVIEW"),
        (9, 17, "partial_below", "BLOCKED"),
        (8, 8, "partial_above", "BLOCKED"),
        (None, 18, "mismatch", "BLOCKED"),
        (None, None, "missing_native", "BLOCKED"),
        (9, None, "missing_native", "BLOCKED"),
    ],
)
def test_coverage_is_separate_from_amount(volumes, minute, volume, outcome, status):
    minutes, bars = volumes
    if minute is not None:
        del minutes["TCS", START + minute * MINUTE]
    key = "TCS", START + 5 * MINUTE
    if volume is None:
        del bars[key]
    else:
        bars[key] = volume
    result = reconcile(minutes, bars)
    assert result["status"] == status
    assert result["window_volume_outcomes"] == {"match": 49, outcome: 1}
    assert result["session_volume_outcomes"] == {"match": 24, outcome: 1}
    (issue,) = result["exceptions"]
    assert issue == dict(
        instrument="TCS",
        date=DAYS[0].isoformat(),
        start_ist="15:35",
        outcome=outcome,
        missing_minutes_ist=[] if minute is None else [f"15:3{minute}"],
    )


def test_absent_window_does_not_equal_zero(volumes):
    minutes, bars = volumes
    for i in range(5):
        del minutes["INFY", START + i * MINUTE]
    result = reconcile(minutes, bars)
    assert result["status"] == "BLOCKED"
    assert result["window_volume_outcomes"] == dict(match=49, no_minutes=1)
    assert len(result["exceptions"][0]["missing_minutes_ist"]) == 5


def test_offsetting_window_errors_do_not_cancel(volumes):
    minutes, bars = volumes
    bars["INFY", START] = 1
    bars["INFY", START + 5 * MINUTE] = 16
    result = reconcile(minutes, bars)
    assert result["session_volume_outcomes"] == dict(match=25)
    assert result["window_volume_outcomes"] == dict(match=48, mismatch=2)
    assert result["status"] == "BLOCKED"


@pytest.mark.parametrize(("source", "offset"), [(0, -1), (0, 10), (1, 1), (1, 10)])
def test_outside_slots_rejected(volumes, source, offset):
    volumes[source]["TCS", START + offset * MINUTE] = 0
    with pytest.raises(ValueError, match="Unexpected"):
        reconcile(*volumes)


def test_offline_replay(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    body = inputs()
    capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
    name = pilot._save(*pilot._batch(body, AT), AT)
    history = archive.store(body, LATER)
    ref = native.prepare(name, NOW)
    pin = native.store(payload(after_close_volume=1), ref, NOW)
    original = native.compare(pin, ref, NOW)
    assert "after_close" not in original

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW

    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli.subprocess, "run", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sys, "argv", ["native_five", "compare", name, "--after-close"])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert cli.main() == 0
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    output = capsys.readouterr().out
    assert all(secret not in output for secret in (pin, history, name, "raw_base64", "123456"))
    result = json.loads(output)
    extra = result.pop("after_close")
    assert result.pop("regular_status") == "REVIEW"
    assert result == original and result["matched"] == 1875
    assert extra["window_volume_outcomes"] == dict(match=45, partial_equal=5)
    assert extra["session_volume_outcomes"] == dict(match=20, partial_equal=5)
    assert extra["minutes"] == dict(observed=245, positive=25, zero=220)
    assert extra["missing_minutes_ist"] == {"15:39": 5}
    assert extra["missing_after_positive_ist"] == {"15:39": 5}
    assert extra["by_window_ist"]["15:30"]["match"] == 25
    assert extra["by_window_ist"]["15:35"]["partial_equal"] == 5
    # Same positive/zero counts, different actual amounts.
    other = native.store(payload(), ref, NOW)
    changed = native.compare(other, ref, NOW, after_close=True)
    assert changed["status"] == "BLOCKED" and changed["regular_status"] == "REVIEW"
    assert changed["after_close"]["window_volume_outcomes"] == dict(
        match=25, mismatch=20, partial_below=5
    )
    monkeypatch.setattr(
        sys, "argv", ["native_five", "capture", name, "--retain-private", "--after-close"]
    )
    with pytest.raises(SystemExit):
        cli.main()


def test_missing_after_zero_is_not_missing_after_positive(volumes):
    minutes, bars = volumes
    del minutes["INFY", START + 7 * MINUTE]
    result = reconcile(minutes, bars)
    assert result["missing_minutes_ist"] == {"15:37": 1}
    assert result["missing_after_positive_ist"] == {}


def test_regular_mismatch_cannot_be_overridden_by_after_close(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    body = inputs()
    capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
    name = pilot._save(*pilot._batch(body, AT), AT)
    archive.store(body, LATER)
    ref = native.prepare(name, NOW)

    def edit(rows):
        rows[0][5] += 1

    pin = native.store(payload(edit, after_close_volume=1), ref, NOW)
    result = native.compare(pin, ref, NOW, after_close=True)
    assert result["regular_status"] == result["status"] == "BLOCKED"
    assert result["after_close"]["status"] == "REVIEW"
    assert result["field_mismatches"] == {"volume": 1}
