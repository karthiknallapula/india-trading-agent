"""Synthetic volume tests with exact turnover bounds."""

import hashlib
import io
import zipfile
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from trading.data.pilot_daily import volume as v
from trading.domain.encoding import canonical_json


def bar(n, low="10", high="10"):
    return SimpleNamespace(
        volume=n, prices=(Decimal(low), Decimal(high), Decimal(low), Decimal(high))
    )


@pytest.mark.parametrize(
    ("value", "total", "result"),
    [
        (1, 3, "33.333333"),
        (-1, 3, "-33.333333"),
        (1, 200000000, "0.000001"),
        (0, 1, "0.000000"),
        (10**25, 10**25, "100.000000"),
    ],
)
def test_percent(value, total, result):
    assert v._percent(value, total) == result


@pytest.mark.parametrize(
    ("gap", "paise", "expected"),
    [
        (1, 2900, "open_only_possible"),
        (1, 3100, "close_only_possible"),
        (1, 3000, "neither_endpoint"),
        (1, 3200, "inconsistent"),
        (-1, 0, "excess_volume"),
        (0, 2000, "no_gap"),
        (0, 2001, "inconsistent"),
    ],
)
def test_turnover(gap, paise, expected):
    ref = dict(prices=["9", "11", "9", "11", "11"])
    assert v._bounds([bar(2)], ref, gap, paise) == expected
    assert v._bounds([bar(2, "9", "11")], ref, 1, 3000) == "both_possible"


def test_moving_baseline():
    assert v._sensitivity([bar(1)] * 375, 1) == {"could_move_above_mean": 72}
    assert v._sensitivity([bar(1)] * 375, 0) == {"unchanged_side": 72}
    rows = [bar(1)] * 19 + [bar(2)]
    assert v._sensitivity(rows, 2) == {"unchanged_side": 1}
    assert v._sensitivity(rows, 3) == {"could_lose_above_mean": 1}
    assert v._sensitivity([bar(0)] * 15 + [bar(1)] * 5, 5) == {"zero_baseline": 1}


def test_signed_totals_and_partial_windows():
    day = v.DAYS[0]
    regular = {(s, day): [bar(1)] * 375 for s in ("TCS", "INFY")}
    later = defaultdict(list, {("TCS", day): [bar(0)] * 8 + [bar(5)]})
    ref = dict(prices=["10"] * 5, volume=400)
    other = dict(prices=["10"] * 5, volume=370)
    doc = dict(
        daily=dict(dates={str(day): dict(TCS=ref, INFY=other)}),
        turnover_paise={str(day): dict(TCS=400000, INFY=370000)},
    )
    report = v.analyze(regular, later, doc)
    assert report["status"] == "BLOCKED"
    assert report["regular_gap_shares"] == 20 and report["later_shares"] == 5
    assert report["residual_shares"] == 15 and report["residual_pct"] == "1.948052"
    first, second = report["sessions"]
    assert first["residual_shares"] == -5 and first["sensitive_windows"] is None
    assert second["later_minutes"] == 9 and second["residual_pct"] == "5.000000"
    assert second["later_pct"] == "1.250000" and second["sensitive_windows"] == 72
    assert report["signals_evaluated"] is False
    assert len(regular["TCS", day]) == 375


def press(rows):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.writestr(
            "pd14122026.csv",
            "SYMBOL,SERIES,MKT,NET_TRDQTY,NET_TRDVAL\n"
            + "".join(f"{s},EQ,N,10, 100.00\n" for s in rows),
        )
    return stream.getvalue()


def test_press_roster():
    symbols = list(v.reader.SAMPLE)
    assert v._press(press(symbols), v.DAYS[0])["INFY"] == ("10", "100.00")
    for bad in [symbols[1:], symbols + symbols[:1]]:
        with pytest.raises(ValueError):
            v._press(press(bad), v.DAYS[0])


def test_pins_and_cutoff(tmp_path, monkeypatch):
    path = tmp_path / "volume"
    raw = canonical_json(dict(daily={}, press_sha256=v.PR_PINS))
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="Future"):
        v.load(path, v.REVIEWED_AT - timedelta(seconds=1))
    with pytest.raises(ValueError, match="bytes"):
        v.load(path, v.REVIEWED_AT)
    monkeypatch.setattr(v, "VOLUME_PIN", hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError, match="mismatch"):
        v.load(path, v.REVIEWED_AT)
