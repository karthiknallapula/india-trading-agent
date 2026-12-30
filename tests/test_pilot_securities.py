"""Invented rows for both NSE file layouts."""

import csv
import gzip
import hashlib
import io
import sys
import zipfile
from datetime import date, timedelta
from decimal import Decimal

import pytest

from trading.data import pilot_securities as nse
from trading.data.pilot_securities import __main__ as cli
from trading.domain.encoding import canonical_json


def encode(rows):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=rows[0])
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    base = [
        dict(TckrSymb=s, ISIN=i, SctySrs="EQ", FinInstrmId=str(n))
        for n, (s, i) in enumerate(nse.reader.SAMPLE.items(), 1)
    ]
    old = [
        dict(
            r,
            TradDt="2026-11-30",
            BizDt="2026-11-30",
            Sgmt="CM",
            Src="NSE",
            FinInstrmTp="STK",
            ClsPric="500.00",
        )
        for r in base
    ]
    current = [
        dict(
            r,
            NewBrdLotQty="1",
            DelFlg="N",
            BidIntrvl="5",
            TickSz="",
            ElgbltyNrmlMkt="1",
            SctyStsNrmlMkt="6",
            ElgbltyClsgAuctnSsn="1",
        )
        for r in base
    ]

    def publish():
        for name in nse.PINS:
            path = tmp_path / name
            if name == nse.MONTH_END:
                with zipfile.ZipFile(path, "w") as z:
                    z.writestr(name.removesuffix(".zip"), encode(old))
            elif name.endswith(".gz"):
                path.write_bytes(gzip.compress(encode(current)))
            else:
                path.write_bytes(name.encode())
            monkeypatch.setitem(nse.PINS, name, hashlib.sha256(path.read_bytes()).hexdigest())
        return tmp_path

    return old, current, publish


@pytest.mark.parametrize(
    ("close", "tick"),
    [
        ("249.99", 1),
        ("250", 5),
        ("1000", 5),
        ("1000.01", 10),
        ("5000", 10),
        ("5000.01", 50),
        ("10000", 50),
        ("10000.01", 100),
        ("20000", 100),
        ("20001", 500),
    ],
)
def test_bands(close, tick):
    assert nse.resolve(date(2026, 12, 14), date(2026, 11, 30)).tick(Decimal(close)) == tick


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("ISIN", "bad"),
        ("FinInstrmId", "0"),
        ("DelFlg", "Y"),
        ("SctySrs", "BE"),
        ("ElgbltyNrmlMkt", "0"),
        ("SctyStsNrmlMkt", "2"),
        ("NewBrdLotQty", "2"),
        ("TickSz", "5"),
        ("BidIntrvl", "10"),
        ("ElgbltyClsgAuctnSsn", ""),
        ("TradDt", "2026-12-01"),
        ("ClsPric", "0"),
        ("ClsPric", "NaN"),
        ("Src", "other"),
    ],
)
def test_conflicts(evidence, field, bad):
    old, current, publish = evidence
    (old if field in old[0] and field != "ISIN" else current)[0][field] = bad
    with pytest.raises(ValueError):
        nse.review(publish())


def test_duplicate(evidence):
    _, current, publish = evidence
    current.append(current[0])
    with pytest.raises(ValueError):
        nse.review(publish())


def test_summary(evidence, monkeypatch, capsys):
    _, current, publish = evidence
    current[0]["ElgbltyClsgAuctnSsn"] = "0"
    directory = publish()
    path = directory / "summary"
    monkeypatch.setattr(sys, "argv", ["review", str(directory)])
    assert cli.main() == 0
    raw = capsys.readouterr().out.encode()
    assert raw == canonical_json(nse.review(directory))
    assert b"500.00" not in raw and b"INE" not in raw
    path.write_bytes(raw)
    monkeypatch.setattr(nse, "SUMMARY_PIN", hashlib.sha256(raw).hexdigest())
    covered = {(current[0]["TckrSymb"], nse.DAYS[0]): dict(tick_size="0.0500")}
    result = nse.cross_check(path, nse.REVIEWED_AT, covered)
    assert result["observed_days"] == 25 and result["cas_eligible_days"] == 20
    assert result["reference_ticks_compared"] == 1
    with pytest.raises(ValueError):
        nse.cross_check(path, nse.REVIEWED_AT - timedelta(seconds=1), {})
    next(iter(covered.values()))["tick_size"] = "0.10"
    with pytest.raises(ValueError):
        nse.cross_check(path, nse.REVIEWED_AT, covered)
    path.write_bytes(raw + b" ")
    with pytest.raises(ValueError):
        nse.cross_check(path, nse.REVIEWED_AT, {})


@pytest.mark.parametrize("missing", [True, False])
def test_changed_pin(evidence, missing, monkeypatch, capsys):
    directory = evidence[2]()
    path = directory / nse.MONTH_END
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"bad")
    monkeypatch.setattr(sys, "argv", ["review", str(directory)])
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    output = capsys.readouterr()
    assert not output.out and str(directory) not in output.err


@pytest.mark.parametrize(
    "session,prior,ref,prices",
    [
        ("2024-06-10", "2024-05-31", "62174", (1, 5, 5, 5)),
        ("2025-01-02", "2024-12-31", "62174", (1, 5, 5, 5)),
        ("2025-04-11", "2025-03-28", "62174", (1, 5, 5, 5)),
        ("2025-04-15", "2025-03-28", "67133", (1, 5, 10, 500)),
        ("2026-12-18", "2026-11-30", "67133", (1, 5, 10, 500)),
    ],
)
def test_rule_transitions(session, prior, ref, prices):
    rule = nse.resolve(date.fromisoformat(session), date.fromisoformat(prior))
    assert rule.circular == f"NSE/CMTR/{ref}"
    assert tuple(rule.tick(Decimal(p)) for p in ("249.99", "250", "1000.01", "20000.01")) == prices


@pytest.mark.parametrize(
    "session,prior",
    [
        ("2024-06-07", "2024-05-31"),
        ("2024-06-10", "2024-05-30"),
        ("2025-04-11", "2025-03-31"),
        ("2025-04-15", "2025-03-31"),
        ("2026-12-14", "2026-12-01"),
        ("2026-12-14", "2026-10-30"),
        ("2026-12-19", "2026-11-30"),
        ("2027-01-04", "2026-12-31"),
    ],
)
def test_unsupported_reference_dates(session, prior):
    with pytest.raises(ValueError):
        nse.resolve(date.fromisoformat(session), date.fromisoformat(prior))


@pytest.mark.parametrize(
    "bad", [Decimal("NaN"), Decimal("Infinity"), Decimal("-1"), Decimal("0"), 1.0, None]
)
def test_invalid_close(bad):
    with pytest.raises(ValueError):
        nse.resolve(date(2026, 12, 14), date(2026, 11, 30)).tick(bad)
