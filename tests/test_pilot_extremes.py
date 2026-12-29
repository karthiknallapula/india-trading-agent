"""Extreme volume diagnostics use synthetic, single-session observations only."""

import base64
import json
import sys
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, localcontext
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
from trading.data.pilot_review import extremes
from trading.data.upstox_mock import HistoricalMinute
from trading.domain.reference import IST


def session(changes):
    start = datetime.combine(DAYS[0], OPEN, IST)
    return [
        HistoricalMinute(
            "TCS",
            start + i * MINUTE,
            tuple(map(Decimal, (100, 102, 98, 100))),
            changes.get(i, 100),
            AT,
        )
        for i in range(375)
    ]


def detail(rows):
    bars = agg.session_bars("TCS", DAYS[0], rows, AT)
    return extremes.investigate(rows, bars, agg._moves(rows))


def test_boundary_spike_and_exact_price_returns():
    rows = session({15: 10000})
    rows[15] = replace(rows[15], prices=tuple(map(Decimal, (100, 102, 98, 101))))
    with localcontext() as ctx:
        ctx.prec = 2
        result = detail(rows)
    (group,) = result["groups"]
    assert group["start_ist"] == "09:29" and group["end_minute_ist"] == "09:31"
    assert group["next_three_levels"] == "BETWEEN"
    up, down = group["pairs"]
    assert up["after_pattern"] == down["before_pattern"] == "ISOLATED_HIGH"
    assert up["after_close_change_bps"] == 100 and down["after_close_change_bps"] == -99
    assert up["ratio_floor"] == 100 and up["direction"] == "up"
    assert result["comparison_windows"] == [
        dict(
            start_ist="09:25", volume_pct_of_prior_three_mean=None, extreme_endpoint_share_bps=2000
        ),
        dict(
            start_ist="09:30", volume_pct_of_prior_three_mean=2080, extreme_endpoint_share_bps=9712
        ),
    ]


@pytest.mark.parametrize(
    "changes,pattern",
    [
        ({20: 1}, "ISOLATED_LOW"),
        ({20: 1, 21: 1}, "TWO_MINUTE_LOW"),
        ({20: 10000, 21: 1000, 22: 2000}, "SUSTAINED_HIGH"),
        ({20: 1, 21: 2, 22: 10}, "SUSTAINED_LOW"),
        ({20: 10001, 21: 9999}, "TWO_MINUTE_HIGH"),
    ],
)
def test_context(changes, pattern):
    pair = detail(session(changes))["groups"][0]["pairs"][0]
    assert pair["after_pattern"] == pattern
    assert pair["before_pattern"] == "BETWEEN"


def test_quiet_denominator_and_shared_window():
    result = detail(session({21: 1, 24: 1}))
    first, second = result["groups"]
    assert first["pairs"][1]["before_pattern"] == "ISOLATED_LOW"
    assert first["pairs"][1]["direction"] == "up"
    assert first["warnings"] == second["warnings"] == 2
    assert [w["start_ist"] for w in result["comparison_windows"]] == ["09:35", "09:40"]


def test_full_run_includes_adjacent_lesser_warnings():
    (group,) = detail(session({20: 1000, 21: 10, 22: 100}))["groups"]
    assert group["warnings"] == 3
    (pair,) = group["pairs"]
    assert (pair["before_pattern"], pair["after_pattern"]) == ("ISOLATED_HIGH", "ISOLATED_LOW")


def test_open_and_close_never_borrow_context():
    result = detail(session({0: 1, 374: 10000}))
    first, last = result["groups"]
    (pair,) = first["pairs"]
    assert pair["before_pattern"] == "UNKNOWN" and pair["before_close_change_bps"] is None
    assert last["pairs"][0]["after_pattern"] == "BOUNDARY_HIGH"
    assert last["next_three_levels"] == "UNKNOWN"
    assert result["comparison_windows"][-1]["start_ist"] == "15:25"


def test_sustained_and_mixed_follow_up():
    (group,) = detail(session({i: 10000 for i in range(20, 375)}))["groups"]
    assert group["next_three_levels"] == "HIGH"
    group = detail(session({20: 10000, 23: 1}))["groups"][0]
    assert group["next_three_levels"] == "MIXED"


def test_below_threshold_and_count_guard():
    assert detail(session({10: 9999})) is None
    assert extremes.report([], 0)["pairs"] == 0
    with pytest.raises(ValueError):
        extremes.report([], 1)


def test_cli_five_extremes(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    lines = batch().splitlines()
    for i, line in enumerate(lines):
        name, encoded = line.split()
        body = json.loads(base64.b64decode(encoded))
        for candle in body["data"]["candles"]:
            if candle[0].startswith(f"{DAYS[i]}T15:29:"):
                candle[5] = 1234567
            if candle[0][11:16] >= "15:30":
                candle[5] = 87654321
        lines[i] = name + b" " + base64.b64encode(json.dumps(body).encode())
    payload = b"\n".join(lines)
    name = pilot._save(*pilot._batch(payload, AT), AT)
    snapshot = capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
    pin = archive.store(payload, LATER)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return LATER

    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli.subprocess, "run", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sys, "argv", ["pilot_review", "reconcile", name, "--extremes"])
    files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert all(key not in out for key in (name, snapshot, pin, "1234567", "87654321", "candles"))
    assert files == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = json.loads(out)
    assert result["status"] == "REVIEW"
    info = result["aggregation"]["extremes"]
    assert info["pairs"] == info["groups"] == info["five_minute_windows"] == 5
    assert info["retrospective_only"] and not info["signals_evaluated"]
    assert [s["instrument"] for s in info["sessions"]] == list(reader.SAMPLE)
    assert [s["date"] for s in info["sessions"]] == list(map(str, DAYS))
    assert all(s["groups"][0]["next_three_levels"] == "UNKNOWN" for s in info["sessions"])
    other = archive.store(batch(), LATER)
    sys.argv.extend(["--history", other])
    assert cli.main() == 2
    assert "aggregation" not in json.loads(capsys.readouterr().out)


def test_missing_extreme_warning():
    rows = session({50: 10000})
    with pytest.raises(ValueError, match="timestamps"):
        extremes.investigate(rows, agg.session_bars("TCS", DAYS[0], rows, AT), [])
