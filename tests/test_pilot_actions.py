"""Synthetic action records, no live requests or downloaded files."""

import gzip
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta

import pytest

from trading.data import pilot_actions as actions
from trading.data.pilot_actions import __main__ as cli
from trading.domain.encoding import canonical_json

AT = actions.REVIEWED_AT


def row(symbol, isin, day):
    return dict(symbol=symbol, isin=isin, series="EQ", exDate=day, subject="Test")


@pytest.fixture
def sources():
    result = {
        f"{s}.json": canonical_json([row(s, i, "01-Jun-2026")])
        for s, i in actions.reader.SAMPLE.items()
    }
    unrelated = [row("OTHER", "EXAMPLE", "14-Dec-2026"), row("OTHER", "EXAMPLE", "30-Dec-2026")]
    result["actions01.json"] = canonical_json([row("INFY", "EARLIER", "13-Dec-2026"), *unrelated])
    result["actions14.json"] = canonical_json(unrelated[::-1])
    return result


def test_order_and_boundaries(sources):
    result = actions._screen(sources)
    assert result == dict(
        earlier_records=5, earlier_identity_conflicts=[], market_rows=2, pilot_ex_dates_observed=0
    )


def test_duplicate_overlap(sources):
    values = json.loads(sources["actions14.json"])
    sources["actions14.json"] = canonical_json(values + values)
    with pytest.raises(ValueError, match="disagree"):
        actions._screen(sources)


@pytest.mark.parametrize("date", ["14-Dec-2026", "18-Dec-2026", "29-Dec-2026", "30-Dec-2026"])
@pytest.mark.parametrize("origin", ["symbol", "market", "isin", "former"])
def test_event_blocks(sources, date, origin):
    symbol, isin = next(iter(actions.reader.SAMPLE.items()))
    if origin == "symbol":
        sources[symbol + ".json"] = canonical_json([row(symbol, isin, date)])
    else:
        if origin == "former":
            sources[symbol + ".json"] = canonical_json([row(symbol, "OLD", "01-Jun-2026")])
            sources["NSE_CM_security_01062026.csv.gz"] = master()
        event = row(
            symbol if origin == "market" else "OTHER", "OLD" if origin == "former" else isin, date
        )
        for key in ("actions01.json", "actions14.json"):
            sources[key] = canonical_json([event])
    with pytest.raises(ValueError, match="individual review"):
        actions._screen(sources)


def master():
    rows = [f"{s},{i},EQ" for s, i in actions.reader.SAMPLE.items()]
    return gzip.compress(("TckrSymb,ISIN,SctySrs\n" + "\n".join(rows)).encode())


def test_earlier_isin_not_merged(sources):
    sources["INFY.json"] = canonical_json([row("INFY", "DIFFERENT", "01-Jun-2026")])
    sources["NSE_CM_security_01062026.csv.gz"] = master()
    assert actions._screen(sources)["earlier_identity_conflicts"] == [
        dict(symbol="INFY", ex_date="2026-06-01")
    ]


@pytest.mark.parametrize(
    "bad",
    [
        b"[]",
        b"{}",
        b'[{"isin":"a","isin":"b"}]',
        b"[NaN]",
        canonical_json([row("INFY", "X", "31-Dec-2026")]),
        canonical_json([row("OTHER", "X", "03-Jan-2026")]),
    ],
)
def test_unusable(sources, bad):
    sources["INFY.json"] = bad
    with pytest.raises(ValueError):
        actions._screen(sources)


def test_pin_and_cli(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["review"])
    assert cli.main() == 0
    result = capsys.readouterr()
    assert hashlib.sha256(result.out.encode()).hexdigest() == actions.SUMMARY_PIN
    assert "not rechecked" in result.err
    (tmp_path / next(iter(actions.PINS))).write_bytes(b"changed")
    sys.argv.extend(["--evidence", str(tmp_path)])
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    output = capsys.readouterr()
    assert not output.out and str(tmp_path) not in output.err


def test_receipt_ist_and_cutoff():
    last = datetime(2026, 12, 29, 18, 29, 59, tzinfo=UTC)
    assert (
        actions.for_capture(last, AT - timedelta(seconds=1))["status"] == "NOT_AVAILABLE_AT_CUTOFF"
    )
    assert actions.for_capture(last + timedelta(seconds=1), AT)["status"] == "OUTSIDE_REVIEW_WINDOW"
    result = actions.for_capture(last, AT)
    assert result["provider_guidance"]["demergers"] == "CONFLICTING"
    assert result["capture_price_basis"] == "UNVERIFIED"
    assert result["receipt_date_ist"] == "2026-12-29"
