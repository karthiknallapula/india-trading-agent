"""Invented NSE file shapes, with no broker credentials or HTTP."""

import base64
import gzip
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import localcontext

import pytest

from trading.data import instrument_snapshots as snapshots
from trading.data.instrument_snapshots import __main__ as cli

AT = datetime(2026, 12, 28, 18, 30, tzinfo=UTC)
NEXT = AT + timedelta(days=1)


@pytest.fixture(autouse=True)
def private(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def equity(symbol="ALPHA", isin="INE000A01010", **changes):
    return dict(
        dict(
            segment="NSE_EQ",
            exchange="NSE",
            instrument_type="EQ",
            isin=isin,
            instrument_key=f"NSE_EQ|{isin}",
            trading_symbol=symbol,
            lot_size=1,
            tick_size=5.0,
            cas_eligible=False,
            exchange_token="22",
        ),
        **changes,
    )


def pack(rows):
    return gzip.compress(json.dumps(rows).encode(), mtime=0)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def capture(rows, when=AT):
    raw = pack(rows)
    return snapshots.capture(raw, digest(raw), when)


def test_reproducible_and_retrospective(tmp_path):
    rows = [equity(), {"segment": "NSE_FO"}, equity(instrument_type="BE")]
    pin = capture(rows)
    assert pin == capture(rows)
    later = capture(rows, NEXT)
    assert pin != later
    assert snapshots.compare(pin, later, NEXT)["identical_source_bytes"]
    assert len(list(tmp_path.rglob("*.ita-instruments"))) == 2
    doc = snapshots.verify(pin, AT)
    assert doc["observation_date_ist"] == "2026-12-29"
    assert doc["effective_date"] is doc["publication_time"] is None
    assert doc["status"] == "REVIEW" and doc["tick_unit"] == "UNVERIFIED"
    assert base64.b64decode(doc["raw_gzip_base64"]) == pack(rows)
    assert list(doc["equities"]) == ["NSE_EQ|INE000A01010"]
    with pytest.raises(ValueError):
        snapshots.verify(pin, AT - timedelta(microseconds=1))
    with pytest.raises(ValueError):
        snapshots.verify(pin, AT.replace(tzinfo=None))


def test_comparison_identity_and_unknown():
    old = equity()
    del old["cas_eligible"]
    a = capture([old, equity("BETA", "INE000A01011")])
    b = capture([equity("BETA", "INE000A01012"), equity("RENAMED", tick_size=10, lot_size=5)], NEXT)
    result = snapshots.compare(a, b, NEXT)
    assert result["changed"] == {
        "NSE_EQ|INE000A01010": ["cas_eligible", "lot_size", "symbol", "tick_size_provider"]
    }
    assert result["appeared"] == ["NSE_EQ|INE000A01012"]
    assert result["disappeared"] == ["NSE_EQ|INE000A01011"]
    assert result["symbol_reassigned"] == ["BETA"]
    for first, second, cutoff in [(b, a, NEXT), (a, a, AT), (a, b, AT)]:
        with pytest.raises(ValueError):
            snapshots.compare(first, second, cutoff)


def test_exact_ticks_and_reusable_exchange_token():
    with localcontext() as ctx:
        ctx.prec = 2
        a = capture([equity(tick_size=10.0), equity("B", "INE000A01011", tick_size=0.012345)])
        b = capture(
            [
                equity("B", "INE000A01011", tick_size=0.012345, exchange_token="11"),
                equity(tick_size=10),
            ],
            NEXT,
        )
        assert not snapshots.compare(a, b, NEXT)["changed"]
        data = snapshots.verify(a, AT)["equities"]
        assert data["NSE_EQ|INE000A01011"]["tick_size_provider"] == "0.012345"
        assert data["NSE_EQ|INE000A01010"]["tick_size_provider"] == "10"


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {},
        [None],
        [{"segment": "NSE_FO"}],
        [equity(), equity()],
        [equity(), equity("ALPHA", "INE000A01011")],
        [equity(instrument_key="NSE_EQ|other")],
        [equity(exchange="BSE")],
        [equity(trading_symbol=" ")],
        [equity(isin="BAD")],
        [equity(lot_size=True)],
        [equity(lot_size=0)],
        [equity(cas_eligible=1)],
        [equity(tick_size=0)],
        [equity(tick_size="5")],
        [equity(tick_size=True)],
        [equity(tick_size=float("nan"))],
        [equity(tick_size=1e-14)],
        [equity(), equity(segment="BSE_EQ")],
    ],
)
def test_invalid_rows_never_publish(tmp_path, bad):
    with pytest.raises(ValueError):
        capture(bad)
    assert not list(tmp_path.rglob("*.ita-instruments"))


def test_wire_format_and_bounds(monkeypatch):
    raw = pack([equity()])
    with pytest.raises(ValueError):
        snapshots.capture(raw, "0" * 64, AT)
    with pytest.raises(ValueError):
        capture([equity()], AT.replace(tzinfo=None))
    with pytest.raises(EOFError):
        snapshots.capture(raw[:-3], digest(raw[:-3]), AT)
    duplicate = gzip.compress(
        gzip.decompress(raw).replace(b'"lot_size":', b'"lot_size":1,"lot_size":')
    )
    with pytest.raises(ValueError, match="Duplicate"):
        snapshots.capture(duplicate, digest(duplicate), AT)
    monkeypatch.setattr(snapshots, "MAX_EXPANDED", 20)
    with pytest.raises(ValueError, match="Expanded"):
        capture([equity()])
    monkeypatch.setattr(snapshots, "MAX_INPUT", 10)
    with pytest.raises(ValueError, match="size"):
        capture([equity()])


def test_integrity_and_rebuild(tmp_path):
    pin = capture([equity()])
    [path] = tmp_path.rglob("*.ita-instruments")
    doc = json.loads(path.read_bytes())
    doc["equities"]["NSE_EQ|INE000A01010"]["lot_size"] = 99
    altered = snapshots.canonical_json(doc)
    path.write_bytes(altered)
    with pytest.raises(ValueError, match="changed"):
        snapshots.verify(pin, AT)
    path.rename(path.with_name(digest(altered) + path.suffix))
    with pytest.raises(ValueError, match="Invalid snapshot"):
        snapshots.verify(digest(altered), AT)


def test_commands(tmp_path, monkeypatch, capsys):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NEXT

    monkeypatch.setattr(cli, "datetime", Clock)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["snapshots", *args])
        assert cli.main() == 0
        return json.loads(capsys.readouterr().out)

    file = tmp_path / "NSE.json.gz"
    raw = pack([equity(cas_eligible=None)])
    file.write_bytes(raw)
    report = run("capture", str(file), "--sha256", digest(raw).upper())
    assert report["cas_unknown"] == 1 and report["equities"] == 1
    assert run("verify", report["pin"]) == report
    assert run("compare", capture([equity()]), report["pin"])["changed"]
    assert "ALPHA" not in str(report)
    monkeypatch.setattr(sys, "argv", ["snapshots", "verify", "not-a-pin"])
    assert cli.main() == 2
    out = capsys.readouterr()
    assert not out.out and "not-a-pin" not in out.err
