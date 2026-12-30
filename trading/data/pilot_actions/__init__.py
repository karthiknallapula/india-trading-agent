"""Retrospective corporate-action evidence for the fixed NSE equity pilot."""

import gzip
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime

from trading.domain.encoding import canonical_json
from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.scope import DAYS
from ..pilot_securities import _read, _stocks
from ..revisions.events import _date, _invalid, _unique

REVIEWED_AT = datetime(2026, 12, 30, 6, 31, 1, tzinfo=UTC)
START = date(2026, 12, 14)
END = date(2026, 12, 30)
PINS = {
    "18014.json": ("ffc95015461d07063828f472c449bf398e1c7be4ba883a7bc8c5768d838ae017"),
    "19658.json": ("041248f0b99ba73b82fde771cb90a7d16f568f7dcf7aadd6d41fd691517967a3"),
    "HDFCBANK.json": ("7411b655d69e74410334e6c33b10ad792afc37d2dd6c8fb6f6b69a2fa8679c74"),
    "ICICIBANK.json": ("82053cdf0832b85b6fe9814085e720828f7ed9233747378cc9259b08970c466d"),
    "INFY.json": ("ed106961d22330b2430e7dad717b3315aa6b9c3d8aee4d2e125080a89f534bf3"),
    "NSE_CM_security_03082026.csv.gz": (
        "c61c505973befcf041acd8900339b6c3b595aae18283726b4725661c29be8359"
    ),
    "NSE_CM_security_19062026.csv.gz": (
        "ac94d7a7c1316243a3c0027f1bfe8ff6066e1d80df56ac177aa594fe4dad05a0"
    ),
    "NSE_CM_security_30112026.csv.gz": (
        "d48ed9489ad1e31caa76b6f54096d9357496af01b82b3e43a3d72f9db4bf1ef9"
    ),
    "RELIANCE.json": ("1e27456011c2449033829c9665a2e5d20f2a27993639d23d10c9e99c685d88f5"),
    "TCS.json": ("9120b683708e87e394f3fa5df11b02e5e4b5a0cdf61de6d229be3c9f25080365"),
    "actions01.json": ("2261c1376c525fc4c8ca9f3180d017c9b88a35e6fe61cce8b9414ee1efd1d127"),
    "actions14.json": ("66d85f0fd749a9ac596190ab3f655a978c9381264048aa880bed43ac75610a49"),
}


def _rows(raw, first):
    records = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
    if not isinstance(records, list) or not records:
        raise ValueError("Empty action source")
    for row in records:
        if not isinstance(row, dict) or any(
            not isinstance(row.get(k), str) or not row[k].strip() or row[k] != row[k].strip()
            for k in ("symbol", "isin", "series", "exDate", "subject")
        ):
            raise ValueError("Invalid corporate action")
        day = date.fromisoformat(_date(row["exDate"].replace("-", " ")))
        if not first <= day <= END:
            raise ValueError("Unexpected ex-date")
        yield day, row


def _overlap(records):
    return Counter(canonical_json(r) for day, r in records if day >= START)


def _screen(files):
    month = list(_rows(files["actions01.json"], date(2026, 12, 1)))
    window = list(_rows(files["actions14.json"], START))
    if _overlap(month) != _overlap(window):
        raise ValueError("Overlapping queries disagree")
    # Screen both symbols and identifiers. A stale identifier must not hide a match.
    ids = set(reader.SAMPLE.values())
    earlier = 0
    conflicts = []
    by_symbol = []
    for symbol, isin in reader.SAMPLE.items():
        for day, row in _rows(files[f"{symbol}.json"], date(2026, 1, 1)):
            if row["symbol"] != symbol or row["series"] != "EQ":
                raise ValueError("Unexpected symbol query result")
            ids.add(row["isin"])
            if day >= START:
                by_symbol.append((day, row))
                continue
            earlier += 1
            if row["isin"] != isin:
                name = f"NSE_CM_security_{day:%d%m%Y}.csv.gz"
                master = _stocks(gzip.decompress(files[name]))
                if master[symbol]["ISIN"] != isin:
                    raise ValueError("Unexpected dated identity")
                conflicts.append(dict(symbol=symbol, ex_date=day.isoformat()))
    hits = [(day, r) for day, r in window if r["symbol"] in reader.SAMPLE or r["isin"] in ids]
    if hits or by_symbol:
        raise ValueError("Pilot event needs individual review")
    return dict(
        earlier_records=earlier,
        earlier_identity_conflicts=conflicts,
        market_rows=len(window),
        pilot_ex_dates_observed=0,
    )


SUMMARY_PIN = "2b869c92358147d5faaf917a5122fb9ac262257ecae5c8cca17e7098a450fa3a"


def _report(result):
    return dict(
        schema_version=1,
        scope="NSE-CM-pilot",
        status="REVIEW",
        reviewed_at=REVIEWED_AT.isoformat(),
        retrospective_only=True,
        ex_dates_from=START.isoformat(),
        ex_dates_through=END.isoformat(),
        symbols=sorted(reader.SAMPLE),
        source_sha256=PINS,
        provider_guidance=dict(
            splits_and_bonuses="ADJUSTED", dividends="UNADJUSTED", demergers="CONFLICTING"
        ),
        capture_price_basis="UNVERIFIED",
        **result,
    )


def reviewed(directory=None):
    """Return the fixed reviewed findings or reproduce them from exact local copies."""
    if tuple(d.isoformat() for d in DAYS) != tuple(f"2026-12-{i}" for i in range(14, 19)):
        raise ValueError("Unexpected pilot dates")
    if directory is None:
        findings = dict(
            earlier_records=9,
            earlier_identity_conflicts=[
                dict(symbol="HDFCBANK", ex_date="2026-06-19"),
                dict(symbol="ICICIBANK", ex_date="2026-08-03"),
            ],
            market_rows=15,
            pilot_ex_dates_observed=0,
        )
    else:
        findings = _screen({name: _read(directory / name, pin) for name, pin in PINS.items()})
    report = _report(findings)
    if hashlib.sha256(canonical_json(report)).hexdigest() != SUMMARY_PIN:
        raise ValueError("Changed findings")
    return report


def for_capture(received, reviewed_at):
    if reviewed_at < REVIEWED_AT:
        return dict(status="NOT_AVAILABLE_AT_CUTOFF")
    day = received.astimezone(IST).date()
    # December 30 was still in progress when the snapshots were collected.
    if not DAYS[-1] <= day < END or received > reviewed_at:
        return dict(status="OUTSIDE_REVIEW_WINDOW")
    report = reviewed()
    return dict(
        status="REVIEW",
        retrospective_only=True,
        source_bytes_checked=False,
        receipt_date_ist=day.isoformat(),
        review_sha256=SUMMARY_PIN,
        pilot_ex_dates_observed=report["pilot_ex_dates_observed"],
        earlier_identity_conflicts=report["earlier_identity_conflicts"],
        provider_guidance=report["provider_guidance"],
        capture_price_basis="UNVERIFIED",
    )
