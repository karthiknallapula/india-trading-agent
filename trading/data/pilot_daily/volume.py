"""Offline quantity, turnover bounds and volume-ratio sensitivity for the pilot."""

import csv
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import batched

from trading.domain.encoding import canonical_json

from ..analytics_reader import __main__ as reader
from ..connectivity.scope import DAYS
from ..pilot_securities import _read, _stocks
from . import PINS, REFERENCE_PIN, build

REVIEWED_AT = datetime(2026, 12, 30, 7, 51, tzinfo=UTC)
PR_PINS = {
    "PR141226.zip": "eae505fee9abe486b9c317e0a03e080ff5a56337af7829957b69a6a02228ffc6",
    "PR151226.zip": "57c602827da30474ee00ab56fd5a8ae15a7fc351cacebfe597253f43aa85802b",
    "PR161226.zip": "c3bd36667a13709927e1c6252efae4f518f9e9e2b644af11c52bcf242e10fb7d",
    "PR171226.zip": "a29c0c3e2dfe08984cd93c93e3010d00efa8526ab91cd95f508e09079794eb31",
    "PR181226.zip": "899b716fb8d6f51020ceb2ca49f52a7c8236df2070f1335258efadc8a6d50b11",
}


def _press(raw, day):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        data = z.read(f"pd{day:%d%m%Y}.csv")
    rows = csv.DictReader(io.StringIO(data.decode("ascii")), strict=True)
    records = {}
    for r in rows:
        symbol = r["SYMBOL"].strip()
        if symbol not in reader.SAMPLE or r["SERIES"].strip() != "EQ" or r["MKT"].strip() != "N":
            continue
        if symbol in records:
            raise ValueError("Duplicate press record")
        records[symbol] = (r["NET_TRDQTY"].strip(), r["NET_TRDVAL"].strip())
    if records.keys() != reader.SAMPLE.keys():
        raise ValueError("Missing press record")
    return records


def build_volume(directory):
    daily = build(directory)
    if hashlib.sha256(canonical_json(daily)).hexdigest() != REFERENCE_PIN:
        raise ValueError("Changed daily reference")
    turnover = {}
    for day in DAYS:
        name = f"PR{day:%d%m%y}.zip"
        press = _press(_read(directory / name, PR_PINS[name]), day)
        file = f"BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
        with zipfile.ZipFile(io.BytesIO(_read(directory / file, PINS[file]))) as z:
            stocks = _stocks(z.read(file.removesuffix(".zip")))
        amounts = {}
        for symbol, r in stocks.items():
            value = r["TtlTrfVal"]
            if not re.fullmatch(r"[0-9]+\.[0-9]{2}", value) or press[symbol] != (
                r["TtlTradgVol"],
                value,
            ):
                raise ValueError("Press totals disagree")
            amounts[symbol] = int(value.replace(".", ""))
        turnover[day.isoformat()] = amounts
    return dict(
        daily=daily,
        turnover_paise=turnover,
        press_sha256=PR_PINS,
        reviewed_at=REVIEWED_AT.isoformat(),
    )


VOLUME_PIN = "81496ee903039593f6804db90c5ead45218a38462f5c0b8470048b9f08050ace"


def load(path, reviewed_at):
    if reviewed_at < REVIEWED_AT:
        raise ValueError("Future reference")
    doc = json.loads(_read(path, VOLUME_PIN))
    if (
        doc["press_sha256"] != PR_PINS
        or hashlib.sha256(canonical_json(doc["daily"])).hexdigest() != REFERENCE_PIN
    ):
        raise ValueError("Reference mismatch")
    return doc


def _percent(value, total):
    # Integer half-up rounding, six decimal places. Share counts stay exact.
    units = (abs(value) * 100_000_000 + total // 2) // total
    return ("-" if value < 0 else "") + f"{units // 1_000_000}.{units % 1_000_000:06d}"


def _sensitivity(rows, gap):
    """Separate counterfactuals per window, never a reconstructed trading day."""
    bars = [sum(r.volume for r in group) for group in batched(rows, 5)]
    counts = Counter()
    for i, current in enumerate(bars[3:], 3):
        prior = sum(bars[i - 3 : i])
        if not prior:
            counts["zero_baseline"] += 1
        elif 3 * current <= prior < 3 * (current + gap):
            counts["could_move_above_mean"] += 1
        elif prior < 3 * current <= prior + gap:
            counts["could_lose_above_mean"] += 1
        else:
            counts["unchanged_side"] += 1
    return dict(counts)


def _bounds(rows, ref, gap, paise):
    if gap < 0:
        return "excess_volume"
    # An observed trade must lie within its own minute range. Avoid rounded VWAP.
    lower = 100 * sum(Fraction(r.prices[2]) * r.volume for r in rows)
    upper = 100 * sum(Fraction(r.prices[1]) * r.volume for r in rows)
    opening, high, low, closing, _ = [100 * Fraction(Decimal(v)) for v in ref["prices"]]
    if not lower + low * gap <= paise <= upper + high * gap:
        return "inconsistent"
    if not gap:
        return "no_gap"
    fits_open = lower + opening * gap <= paise <= upper + opening * gap
    fits_close = lower + closing * gap <= paise <= upper + closing * gap
    return {
        (True, True): "both_possible",
        (True, False): "open_only_possible",
        (False, True): "close_only_possible",
        (False, False): "neither_endpoint",
    }[fits_open, fits_close]


def analyze(daily, later, doc):
    sessions = []
    sensitivity = Counter()
    tests = Counter()
    total = regular = extra = 0
    for (symbol, day), rows in sorted(daily.items()):
        ref = doc["daily"]["dates"][day.isoformat()][symbol]
        expected = ref["volume"]
        if len(rows) != 375 or expected <= 0:
            raise ValueError("Invalid volume scope")
        tail = later[symbol, day]
        base = sum(r.volume for r in rows)
        added = sum(r.volume for r in tail)
        gap = expected - base - added
        bound = _bounds([*rows, *tail], ref, gap, doc["turnover_paise"][day.isoformat()][symbol])
        tests[bound] += 1
        impact = _sensitivity(rows, gap) if gap >= 0 else {}
        sensitivity.update(impact)
        sessions.append(
            dict(
                symbol=symbol,
                day=day.isoformat(),
                later_minutes=len(tail),
                regular_gap_shares=expected - base,
                later_shares=added,
                later_pct=_percent(added, expected),
                residual_shares=gap,
                residual_pct=_percent(gap, expected),
                turnover_test=bound,
                sensitive_windows=impact.get("could_move_above_mean", 0)
                + impact.get("could_lose_above_mean", 0)
                if impact
                else None,
            )
        )
        total += expected
        regular += base
        extra += added
    residual = total - regular - extra
    return dict(
        status="BLOCKED" if tests["inconsistent"] or tests["excess_volume"] else "REVIEW",
        retrospective_only=True,
        attribution="UNVERIFIED",
        signals_evaluated=False,
        regular_gap_shares=total - regular,
        later_shares=extra,
        later_pct=_percent(extra, total),
        residual_shares=residual,
        residual_pct=_percent(residual, total),
        turnover_tests=dict(tests),
        sensitivity=dict(sensitivity),
        sessions=sessions,
    )
