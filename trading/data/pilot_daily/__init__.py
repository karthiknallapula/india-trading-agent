"""Private NSE final CM bhavcopies and retrospective, scope-aware comparisons."""

import io
import json
import re
import zipfile
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.scope import CLOSE, DAYS
from ..pilot_securities import _read, _stocks

REVIEWED_AT = datetime(2026, 12, 30, 7, 6, 13, tzinfo=UTC)
# NSE instrument numbers cross-checked against the November 30 final file.
IDS = {"HDFCBANK": "1333", "ICICIBANK": "4963", "INFY": "1594", "RELIANCE": "2885", "TCS": "11536"}
PINS = {
    "BhavCopy_NSE_CM_0_0_0_20261214_F_0000.csv.zip": (
        "aa7b0e399c0de9c881645c7f619a7ce7afda04904be33648188dc9d67a421375"
    ),
    "BhavCopy_NSE_CM_0_0_0_20261215_F_0000.csv.zip": (
        "6e81fc78cb52d325279e9b60a94e73b168f5961066afadba5b2be2b98e407bed"
    ),
    "BhavCopy_NSE_CM_0_0_0_20261216_F_0000.csv.zip": (
        "d2185b610a39f4ca1c5aeb6033b68610a16d6af9ba55c6d6f7e29ec7b526e0e4"
    ),
    "BhavCopy_NSE_CM_0_0_0_20261217_F_0000.csv.zip": (
        "b9405960c18a10d0a271023b1d9613bc3ef495a2cedf5f9aa35bc0ad9cb776d3"
    ),
    "BhavCopy_NSE_CM_0_0_0_20261218_F_0000.csv.zip": (
        "b0e849d3e139a776f24a950f6885b50b05e2f205a143d2a5282881aec1a43d5f"
    ),
}


def _validate(row, symbol, day):
    expected = dict(
        TradDt=day,
        BizDt=day,
        Src="NSE",
        Sgmt="CM",
        SsnId="F1",
        FinInstrmTp="STK",
        FinInstrmId=IDS[symbol],
        NewBrdLotQty="1",
    )
    if any(row[key] != value for key, value in expected.items()):
        raise ValueError("Unexpected daily scope")
    values = [row[key] for key in ("OpnPric", "HghPric", "LwPric", "ClsPric", "LastPric")]
    if not all(re.fullmatch(r"[0-9]{1,10}\.[0-9]{2}", v) for v in values):
        raise ValueError("Unexpected precision")
    opening, high, low, close, last = map(Decimal, values)
    if low <= 0 or not all(low <= v <= high for v in (opening, close, last)):
        raise ValueError("Invalid daily range")
    volume = row["TtlTradgVol"]
    if not re.fullmatch(r"[1-9][0-9]{0,17}", volume):
        raise ValueError("Invalid volume")
    return dict(prices=values, volume=int(volume))


def build(directory):
    dates = {}
    for day in DAYS:
        name = f"BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
        raw = _read(directory / name, PINS[name])
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            member = name.removesuffix(".zip")
            if z.namelist() != [member] or z.getinfo(member).file_size > 3_000_000:
                raise ValueError("Unexpected daily archive")
            stocks = _stocks(z.read(member))
        dates[day.isoformat()] = {s: _validate(r, s, day.isoformat()) for s, r in stocks.items()}
    return dict(
        schema_version=1,
        scope="NSE-CM-EQ-F1",
        reviewed_at=REVIEWED_AT.isoformat(),
        source_sha256=PINS,
        dates=dates,
    )


REFERENCE_PIN = "45580a64b50d112e39b566a77936a970cb93f9847cba721c77da65b3b6c51022"


def _relation(value, target):
    return "equal" if value == target else "below" if value < target else "above"


def _compare_day(rows, later, ref):
    opening, high, low, close, last = map(Decimal, ref["prices"])
    regular_volume = sum(r.volume for r in rows)
    positive = sorted((r for r in later if r.volume), key=lambda r: r.start)
    all_volume = regular_volume + sum(r.volume for r in positive)
    observed = [*rows, *positive]
    outcomes = dict(
        regular_open=_relation(rows[0].prices[0], opening),
        regular_high=_relation(max(r.prices[1] for r in rows), high),
        regular_low=_relation(min(r.prices[2] for r in rows), low),
        regular_close_vs_official=_relation(rows[-1].prices[3], close),
        regular_close_vs_last=_relation(rows[-1].prices[3], last),
        regular_volume=_relation(regular_volume, ref["volume"]),
        observed_high=_relation(max(r.prices[1] for r in observed), high),
        observed_low=_relation(min(r.prices[2] for r in observed), low),
        observed_volume=_relation(all_volume, ref["volume"]),
        later_coverage="complete" if len(later) == 10 else "partial",
        later_positive="one" if len(positive) == 1 else "multiple" if positive else "none",
    )
    for field, target in (("later_close_vs_official", close), ("later_close_vs_last", last)):
        outcomes[field] = _relation(positive[-1].prices[3], target) if positive else "unavailable"
    if len(later) < 10 and outcomes["observed_volume"] == "equal":
        outcomes["observed_volume"] = "partial_equal"
    return outcomes


def compare(
    path,
    reviewed_at,
    daily,
    decoded,
    *,
    volume_reference=None,
    session_evidence=None,
    session_sha256=None,
):
    from . import sessions, volume

    if volume_reference is None and (session_evidence is not None or session_sha256 is not None):
        raise ValueError("Volume reference required")

    if reviewed_at < REVIEWED_AT:
        raise ValueError("Daily evidence unavailable at cutoff")
    if volume_reference is not None and path is not None:
        raise ValueError("Choose one daily reference")
    extended = volume.load(volume_reference, reviewed_at) if volume_reference is not None else None
    document = extended["daily"] if extended else json.loads(_read(path, REFERENCE_PIN))
    dates = document["dates"]
    keys = {(s, d) for s in reader.SAMPLE for d in DAYS}
    if (
        document["source_sha256"] != PINS
        or set(daily) != keys
        or set(dates) != {d.isoformat() for d in DAYS}
        or any(set(records) != reader.SAMPLE.keys() for records in dates.values())
    ):
        raise ValueError("Daily roster mismatch")
    # regular_sessions has already verified all later timestamps and exclusions.
    later = defaultdict(list)
    for symbol, (_, rows) in decoded.items():
        for row in rows:
            local = row.start.astimezone(IST)
            if local.time() >= CLOSE:
                later[symbol, local.date()].append(row)
    totals = defaultdict(Counter)
    conflicts = []
    for (symbol, day), rows in sorted(daily.items()):
        outcomes = _compare_day(rows, later[symbol, day], dates[day.isoformat()][symbol])
        for field, value in outcomes.items():
            totals[field][value] += 1
        issues = [
            field
            for field, limit in (
                ("observed_high", "above"),
                ("observed_low", "below"),
                ("observed_volume", "above"),
            )
            if outcomes[field] == limit
        ]
        if issues:
            conflicts.append(dict(symbol=symbol, day=day.isoformat(), fields=issues))
    details = volume.analyze(daily, later, extended) if extended else None
    if details is not None:
        assessment = sessions.reconcile(
            details["sessions"], dates, reviewed_at, session_evidence, session_sha256
        )
        details["session_review"] = assessment
        if assessment["status"] == "BLOCKED":
            details["status"] = "BLOCKED"
    blocked = conflicts or (details and details["status"] == "BLOCKED")
    return dict(
        **({"volume_review": details} if details else {}),
        status="BLOCKED" if blocked else "REVIEW",
        retrospective_only=True,
        daily_records_compared=len(daily),
        independent_minutes_compared=0,
        opening_auction_inclusion="UNVERIFIED",
        price_basis="UNVERIFIED",
        outcomes={k: dict(v) for k, v in totals.items()},
        conflicts=conflicts,
    )
