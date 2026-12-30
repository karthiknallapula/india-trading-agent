"""Invented equity archives and minute observations."""

import csv
import hashlib
import io
import json
import sys
import zipfile
from datetime import timedelta
from types import SimpleNamespace

import pytest

from trading.data import pilot_daily as daily
from trading.data.pilot_daily import __main__ as cli


@pytest.fixture
def sources(tmp_path, monkeypatch):
    def write(change=None, duplicate=False, extra=False):
        for day, name in zip(daily.DAYS, sorted(daily.PINS), strict=True):
            rows = [
                dict(
                    TradDt=str(day),
                    BizDt=str(day),
                    Src="NSE",
                    Sgmt="CM",
                    SsnId="F1",
                    FinInstrmTp="STK",
                    FinInstrmId=daily.IDS[s],
                    NewBrdLotQty="1",
                    TckrSymb=s,
                    ISIN=i,
                    SctySrs="EQ",
                    OpnPric="100.00",
                    HghPric="102.00",
                    LwPric="98.00",
                    ClsPric="101.00",
                    LastPric="99.00",
                    TtlTradgVol="999",
                )
                for s, i in daily.reader.SAMPLE.items()
            ]
            rows[0].update(change or {})
            if duplicate:
                rows.append(rows[0])
            stream = io.StringIO()
            writer = csv.DictWriter(stream, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
            path = tmp_path / name
            with zipfile.ZipFile(path, "w") as z:
                z.writestr(name.removesuffix(".zip"), stream.getvalue())
                if extra:
                    z.writestr("other", "unexpected")
            monkeypatch.setitem(daily.PINS, name, hashlib.sha256(path.read_bytes()).hexdigest())
        return tmp_path

    return write


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TradDt", "2026-12-15"),
        ("BizDt", "2026-12-17"),
        ("Sgmt", "FO"),
        ("Src", "BSE"),
        ("SsnId", "F2"),
        ("FinInstrmTp", "ETF"),
        ("FinInstrmId", "wrong"),
        ("NewBrdLotQty", "2"),
        ("ISIN", "invalid"),
        ("SctySrs", "BE"),
        ("TtlTradgVol", "1.5"),
        ("TtlTradgVol", "0"),
        ("HghPric", "99.00"),
        ("LwPric", "0.00"),
        ("OpnPric", "NaN"),
        ("LastPric", "200.00"),
        ("ClsPric", "1e2"),
    ],
)
def test_bad_daily(sources, key, value):
    with pytest.raises(ValueError):
        daily.build(sources({key: value}))


@pytest.mark.parametrize("flag", ["duplicate", "extra"])
def test_ambiguous(sources, flag):
    with pytest.raises(ValueError):
        daily.build(sources(**{flag: True}))


def test_cli(sources, monkeypatch, capsys):
    directory = sources()
    path = directory / "reference"
    monkeypatch.setattr(sys, "argv", ["build", str(directory), str(path)])
    assert cli.main() == 0
    data = path.read_bytes()
    assert len(json.loads(data)["dates"]) == 5
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    assert path.read_bytes() == data
    (directory / next(iter(daily.PINS))).write_bytes(b"wrong")
    sys.argv[-1] = str(directory / "other")
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    assert not (directory / "other").exists()
    assert str(directory) not in capsys.readouterr().err


def test_cutoff_and_tampering(tmp_path):
    path = tmp_path / "ref"
    path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="cutoff"):
        daily.compare(path, daily.REVIEWED_AT - timedelta(seconds=1), {}, {})
    with pytest.raises(ValueError, match="bytes"):
        daily.compare(path, daily.REVIEWED_AT, {}, {})


def bar(price, volume, start=0):
    return SimpleNamespace(prices=(price,) * 4, volume=volume, start=start)


def test_price_and_volume_scope():
    ref = dict(prices=["100", "105", "95", "105", "95"], volume=20)
    regular = [bar(101, 10), bar(95, 5)]
    later = [bar(200, 0)] * 8 + [bar(105, 5)]
    outcome = daily._compare_day(regular, later, ref)
    assert outcome["regular_open"] == "above"
    assert outcome["regular_close_vs_official"] == "below"
    assert outcome["regular_close_vs_last"] == "equal"
    assert outcome["regular_high"] == "below" and outcome["observed_high"] == "equal"
    assert (
        outcome["later_close_vs_official"] == "equal" and outcome["later_close_vs_last"] == "above"
    )
    assert outcome["regular_volume"] == "below" and outcome["observed_volume"] == "partial_equal"
    assert daily._compare_day(regular, later + [bar(0, 0)], ref)["observed_volume"] == "equal"
    assert daily._compare_day(regular, [], ref)["later_close_vs_last"] == "unavailable"


def test_breaches(sources, monkeypatch):
    directory = sources()
    path = directory / "reference"
    path.write_bytes(json.dumps(daily.build(directory)).encode())
    monkeypatch.setattr(daily, "REFERENCE_PIN", hashlib.sha256(path.read_bytes()).hexdigest())
    rows = {(s, d): [bar(100, 998)] for s in daily.IDS for d in daily.DAYS}
    rows["TCS", daily.DAYS[-1]] = [bar(120, 500), bar(80, 501)]
    result = daily.compare(path, daily.REVIEWED_AT, rows, {s: (b"", []) for s in daily.IDS})
    assert result["status"] == "BLOCKED"
    assert result["conflicts"] == [
        dict(
            symbol="TCS",
            day="2026-12-18",
            fields=["observed_high", "observed_low", "observed_volume"],
        )
    ]
