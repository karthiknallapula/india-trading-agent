"""No real market data or network calls."""

import hashlib
import json
import sys
from datetime import datetime

import pytest
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_pilot_reconciliation import LATER, batch

from trading.data import pilot_alignment
from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS, OPEN
from trading.data.history_quality import MINUTE
from trading.data.pilot_alignment import __main__ as cli
from trading.data.pilot_alignment.intraday import compare
from trading.data.pilot_review.aggregation import regular_sessions
from trading.domain.reference import IST


@pytest.fixture(scope="module")
def retained(tmp_path_factory):
    root = tmp_path_factory.mktemp("private")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("LOCALAPPDATA", str(root))
        capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
        report = pilot._save(*pilot._batch(batch(), AT), AT)
        pin = archive.store(batch(), LATER)
        received, quality, decoded = archive.verified_batch(pin)
        daily, _ = regular_sessions(quality, decoded)
        return root, report, (pin, received, LATER, daily)


def minute(symbol="TCS", day=DAYS[0], i=0):
    return dict(
        symbol=symbol,
        isin=reader.SAMPLE[symbol],
        start=(datetime.combine(day, OPEN, IST) + i * MINUTE).isoformat(),
        prices=["100.00", "101", "99", "100"],
        volume=400 + i,
    )


@pytest.fixture
def manifest(retained):
    return synthetic_manifest(retained[2][0])


def synthetic_manifest(history):
    return dict(
        history_sha256=history,
        as_of=LATER.isoformat(),
        scope="NSE-CM-EQ",
        session="CONTINUOUS_ONLY",
        interval="ONE_MINUTE_START_IST",
        price_basis="RAW_INR",
        volume_unit="SHARES",
        source=dict(
            kind="SYNTHETIC",
            source_id="fixture",
            generator_id="fixture",
            generator_version="1",
            seed=42,
            rights_status="PERMITTED",
            terms_reference="tests",
            retrieved_at=AT.isoformat(),
        ),
    )


def save(folder, manifest, rows):
    raw = json.dumps(dict(rows=rows)).encode()
    pin = hashlib.sha256(raw).hexdigest()
    (folder / (pin + ".ita-minutes")).write_bytes(raw)
    manifest["source"]["source_sha256"] = pin
    path = folder / "intraday_reference.json"
    data = json.dumps(manifest).encode()
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def test_full_grid_cli(retained, manifest, tmp_path, monkeypatch, capsys):
    root, name, args = retained
    monkeypatch.setenv("LOCALAPPDATA", str(root))

    class Clock:
        @staticmethod
        def now(tz):
            return LATER

    monkeypatch.setattr(cli, "datetime", Clock)
    rows = [minute(s, d, i) for d in DAYS for s in reader.SAMPLE for i in range(375)]
    path, pin = save(tmp_path, manifest, rows[::-1])
    monkeypatch.setattr(
        sys,
        "argv",
        ["alignment", name, "--readiness", "--intraday", str(path), "--intraday-sha256", pin],
    )
    assert cli.main() == 2
    raw = capsys.readouterr().out
    for secret in [
        str(path),
        name,
        pin,
        args[0],
        "fixture",
        "TCS",
        '"prices"',
        "100.00",
        manifest["source"]["source_sha256"],
    ]:
        assert secret not in raw
    result = json.loads(raw)
    check = result["intraday_reference"]
    assert check["matched"] == check["compared"] == 9375
    assert check["status"] == "REVIEW" and check["independence"] == "SYNTHETIC"
    assert result["independent_minutes_compared"] == 0 and not result["accepted"]
    assert "INDEPENDENT_INTRADAY_COMPARISON" in result["blockers"]
    path.write_bytes(b"{}")
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    out = capsys.readouterr()
    assert not out.out and str(path) not in out.err


def test_partial_and_disagreement(retained, manifest, tmp_path, monkeypatch):
    root, name, _ = retained
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    a, b = minute(), minute(i=1)
    b.update(prices=["100.001", "102", "98", "99"], volume=400)
    path, pin = save(tmp_path, manifest, [a, b])
    result = pilot_alignment.review(name, LATER, readiness=True, intraday=path, intraday_sha256=pin)
    check = result["intraday_reference"]
    assert check["status"] == "BLOCKED" and check["missing"] == 9373
    assert check["matched"] == check["mismatched"] == 1
    assert check["field_mismatches"] == dict(open=1, high=1, low=1, close=1, volume=1)
    assert {"INTRADAY_REFERENCE_CONFLICT", "INTRADAY_REFERENCE_INCOMPLETE"} <= set(
        result["blockers"]
    )


@pytest.mark.parametrize(
    "change",
    [
        dict(isin="wrong"),
        dict(symbol="UNKNOWN"),
        dict(start=minute(i=375)["start"]),
        dict(start="2026-12-14T03:45:00Z"),
        dict(start="2026-12-14T09:15:01+05:30"),
        dict(volume=True),
        dict(volume=0),
        dict(volume=2**63),
        dict(prices=["100", "99", "98", "100"]),
        dict(prices=[100, "101", "99", "100"]),
        dict(prices=["NaN", "101", "99", "100"]),
        dict(extra=1),
    ],
)
def test_invalid_rows(retained, manifest, tmp_path, change):
    with pytest.raises(ValueError):
        compare(*save(tmp_path, manifest, [minute() | change]), *retained[2])


@pytest.mark.parametrize(
    "key,value",
    [
        ("session", "ALL"),
        ("scope", "NSE-FO"),
        ("interval", "FIVE"),
        ("volume_unit", "LOTS"),
        ("price_basis", "ADJUSTED"),
        ("history_sha256", "a" * 64),
        ("rights_status", "DENIED"),
        ("rights_status", "UNCLEAR"),
        ("as_of", "2027-01-01T00:00:00Z"),
        ("retrieved_at", "2026-12-18T09:59:59Z"),
        ("retrieved_at", "2027-01-01T00:00:00Z"),
    ],
)
def test_contract(retained, manifest, tmp_path, key, value):
    (manifest if key in manifest else manifest["source"])[key] = value
    with pytest.raises(ValueError):
        compare(*save(tmp_path, manifest, [minute()]), *retained[2])


def test_origin(retained, manifest, tmp_path):
    src = manifest["source"]
    for key in ("generator_id", "generator_version", "seed"):
        del src[key]
    src.update(kind="PUBLIC_REFERENCE", source_url="https://api.upstox.com./data")
    with pytest.raises(ValueError):
        compare(*save(tmp_path, manifest, [minute()]), *retained[2])
    src["source_url"] = "https://example.invalid/minutes"
    result = compare(*save(tmp_path, manifest, [minute()]), *retained[2])
    assert result["independence"] == "UNVERIFIED" and result["matched"] == 1


def test_integrity(retained, manifest, tmp_path):
    for rows in [[], [minute(), minute()]]:
        with pytest.raises(ValueError):
            compare(*save(tmp_path, manifest, rows), *retained[2])
    path, pin = save(tmp_path, manifest, [minute()])
    (tmp_path / (manifest["source"]["source_sha256"] + ".ita-minutes")).write_bytes(b"changed")
    with pytest.raises(ValueError):
        compare(path, pin, *retained[2])
    for opts in [
        dict(intraday=path, readiness=True),
        dict(intraday_sha256=pin, readiness=True),
        dict(intraday=path, intraday_sha256=pin),
    ]:
        with pytest.raises(ValueError):
            pilot_alignment.review(retained[1], LATER, **opts)


def test_duplicate_key(retained, manifest, tmp_path):
    path, _ = save(tmp_path, manifest, [minute()])
    raw = b'{"scope":"NSE-CM-EQ",' + path.read_bytes()[1:]
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="Duplicate key"):
        compare(path, hashlib.sha256(raw).hexdigest(), *retained[2])
