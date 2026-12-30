"""Reconcile quantities without inferring the trading phase of a provider print."""

import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime, time
from typing import Literal

from trading.domain.common import Count, Identifier, Model, Sha256, UtcTimestamp
from trading.domain.manifest import SourceRecord
from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.scope import DAYS
from ..pilot_references import _unique, verified_sources
from ..pilot_securities import _read
from . import PINS, REFERENCE_PIN, volume
from .volume import PR_PINS, REVIEWED_AT

OBSERVED = datetime(2026, 12, 30, 8, 15, 29, tzinfo=UTC)
POST = "https://community.upstox.com/t/19649/2"
POST_SNAPSHOT = "c6bfa56062fdc28bd93cbd35a2f3d4d09561844a223503dcab043811a4882388"
# SHA-256 of the public example: symbol|date|all intraday shares|daily shares.
EXAMPLE = "0981997b38f19d8841650ffc43e24b753ff12c3b8eb4fa701081bc99528844fe"


class SessionRecord(Model):
    symbol: Identifier
    isin: Identifier
    day: date
    source_id: Identifier
    pre_open: Count
    continuous: Count
    closing_auction: Count
    post_close: Count


class SessionEvidence(Model):
    scope: Literal["NSE-CM-EQ-F1"]
    unit: Literal["SHARES"]
    as_of: UtcTimestamp
    volume_sha256: Sha256
    sources: tuple[SourceRecord, ...]
    records: tuple[SessionRecord, ...]


def _load(path, pin, reviewed_at, dates):
    raw = _read(path, pin)
    json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    bundle = SessionEvidence.model_validate_json(raw)
    if (
        not REVIEWED_AT <= bundle.as_of <= reviewed_at
        or bundle.volume_sha256 != volume.VOLUME_PIN
        or not bundle.records
    ):
        raise ValueError("Invalid session evidence scope")
    sources = verified_sources(bundle, path.parent)
    if {r.source_id for r in bundle.records} != sources.keys():
        raise ValueError("Invalid source mapping")
    result = {}
    for r in bundle.records:
        key = (r.symbol, r.day.isoformat())
        src = sources[r.source_id]
        if (
            key in result
            or r.day not in DAYS
            or reader.SAMPLE.get(r.symbol) != r.isin
            or src.retrieved_at < datetime.combine(r.day, time(16), IST)
            or src.source_sha256
            in {POST_SNAPSHOT, volume.VOLUME_PIN, REFERENCE_PIN, *PINS.values(), *PR_PINS.values()}
        ):
            raise ValueError("Invalid session identity or source")
        if (
            r.pre_open + r.continuous + r.closing_auction + r.post_close
            != dates[key[1]][r.symbol]["volume"]
        ):
            raise ValueError("Sessions do not sum to NSE volume")
        result[key] = r
    return result


def _outcome(row, record, total):
    if record is None:
        return "MISSING"
    regular = total - row["regular_gap_shares"]
    if row["later_shares"] > record.closing_auction:
        return "CONFLICT"
    if regular not in {record.continuous, record.continuous + record.pre_open}:
        return "CONFLICT"
    if row["later_minutes"] != 10:
        return "PARTIAL"
    if row["later_shares"] != record.closing_auction:
        return "CONFLICT"
    if not record.pre_open:
        return "ZERO_PRE_OPEN"
    if regular == record.continuous:
        return "PRE_OPEN_AND_POST_CLOSE_FIT"
    return "POST_CLOSE_FITS"


def reconcile(rows, dates, reviewed_at, path=None, pin=None):
    if (path is None) != (pin is None):
        raise ValueError("Both file and pin required")
    records = {} if path is None else _load(path, pin, reviewed_at, dates)
    keys = {(s, d.isoformat()) for s in reader.SAMPLE for d in DAYS}
    by_key = {(row["symbol"], row["day"]): row for row in rows}
    if len(rows) != len(keys) or by_key.keys() != keys:
        raise ValueError("Incomplete volume inventory")
    outcomes = {}
    for key, row in by_key.items():
        total = dates[key[1]][key[0]]["volume"]
        if row["regular_gap_shares"] - row["later_shares"] != row["residual_shares"]:
            raise ValueError("Inconsistent volume arithmetic")
        outcomes[key] = _outcome(row, records.get(key), total)
    example = "NOT_AVAILABLE_AT_CUTOFF"
    if reviewed_at >= OBSERVED:
        daily = dates["2026-12-17"]["RELIANCE"]["volume"]
        seen = daily - by_key["RELIANCE", "2026-12-17"]["residual_shares"]
        pair = f"RELIANCE|2026-12-17|{seen}|{daily}".encode()
        example = "MATCH" if hashlib.sha256(pair).hexdigest() == EXAMPLE else "DIFFERENT"
    positive = [key for key in keys if by_key[key]["residual_shares"] > 0]
    top = sorted(positive, key=lambda k: (-by_key[k]["residual_shares"], k))[:3]

    def describe(key):
        return dict(symbol=key[0], day=key[1], outcome=outcomes[key])

    conflicts = [describe(key) for key in sorted(keys) if outcomes[key] == "CONFLICT"]
    return dict(
        status="BLOCKED" if conflicts else "REVIEW",
        retrospective_only=True,
        provider_example=example,
        provider_url=POST if reviewed_at >= OBSERVED else None,
        session_records=len(records),
        source_authenticity="NOT_CHECKED",
        attribution="UNVERIFIED",
        priority=[describe(k) for k in top],
        outcomes=dict(Counter(outcomes.values())),
        conflicts=conflicts,
        reviewed_records=[describe(k) for k in sorted(records)],
    )
