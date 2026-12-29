"""Synthetic minute grids and public source integrity tests, fully offline."""

import hashlib
import json
import sys
from datetime import datetime, time
from types import SimpleNamespace

import pytest

from trading.data import pilot_calendar as cal
from trading.data.pilot_calendar import __main__ as cli


@pytest.fixture
def daily():
    return {
        (symbol, day): [
            SimpleNamespace(start=datetime.combine(day, cal.OPEN, cal.IST) + i * cal.MINUTE)
            for i in range(375)
        ]
        for symbol in cal.reader.SAMPLE
        for day in cal.DAYS
    }


def test_calendar(daily):
    result = cal.compare(daily, cal.REVIEWED_AT, {"2026-12-16"})
    assert result["scheduled_dates"] == [f"2026-12-{d}" for d in range(14, 19)]
    assert result["continuous_ist"] == ["09:15", "15:30"]
    assert result["eligible_closing_auction_ist"] == ["15:30", "15:40"]
    assert sum(d["grid_matches"] for d in result["dates"]) == 25
    assert [d["dated_session_record"] for d in result["dates"]] == ["COVERED"] * 2 + [
        "UNVERIFIED"
    ] + ["COVERED"] * 2
    assert not result["source_bytes_checked"]
    assert (
        result["actual_interruptions"] == result["historical_auction_eligibility"] == "UNVERIFIED"
    )


def test_no_lookahead():
    assert cal.compare({}, cal.REVIEWED_AT - cal.MINUTE, set()) == {
        "status": "NOT_AVAILABLE_AT_CUTOFF"
    }


@pytest.mark.parametrize("change", ["missing_day", "duplicate", "missing_minute", "auction"])
def test_grid_failures(daily, change):
    rows = next(iter(daily.values()))
    if change == "missing_day":
        daily.popitem()
    elif change == "duplicate":
        rows[1] = rows[0]
    elif change == "missing_minute":
        rows.pop()
    else:
        rows[-1].start += cal.MINUTE
    with pytest.raises(ValueError):
        cal.compare(daily, cal.REVIEWED_AT, set())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("DAYS", cal.DAYS[:-1]),
        ("OPEN", time(9)),
        ("CLOSE", time(15, 20)),
        ("PILOT_EXCLUSION_END", time(16)),
    ],
)
def test_no_scope_drift(monkeypatch, field, value):
    monkeypatch.setattr(cal, field, value)
    with pytest.raises(ValueError):
        cal.schedule()


def test_source_snapshots(tmp_path, monkeypatch, capsys):
    assert len(cal.SOURCES) == 6
    for name, (url, pin) in cal.SOURCES.items():
        assert url.startswith(("https://www.nseindia.in/", "https://nsearchives.nseindia.in/"))
        assert len(bytes.fromhex(pin)) == 32
        raw = name.encode()
        (tmp_path / name).write_bytes(raw)
        monkeypatch.setitem(cal.SOURCES, name, (url, hashlib.sha256(raw).hexdigest()))
    monkeypatch.setattr(sys, "argv", ["review", "--evidence", str(tmp_path)])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)["source_bytes_checked"]
    (tmp_path / "notices").write_bytes(b"changed")
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    output = capsys.readouterr()
    assert not output.out and str(tmp_path) not in output.err
    (tmp_path / "notices").unlink()
    with pytest.raises(ValueError):
        cal.schedule(tmp_path)
