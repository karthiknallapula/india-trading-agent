"""Dated observations of local Upstox corporate action responses for the pilot."""

import base64
import hashlib
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import pairwise

from trading.domain.encoding import canonical_json

from .. import private_store
from ..analytics_reader import __main__ as reader

MAX_INPUT = 2_000_000
STORE = ("private-actions", ".ita-actions", 6_000_000)
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate field")
    return obj


def _invalid(_):
    raise ValueError("Nonfinite number")


def _date(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9]{1,2} [A-Za-z]{3} [0-9]{4}", value):
        raise ValueError("Invalid ex-date")
    day, month, year = value.split()
    return date(int(year), MONTHS.index(month) + 1, int(day)).isoformat()


def _event(row):
    if not isinstance(row, dict) or set(row) != {
        "name",
        "expiry_date",
        "ratio",
        "amount",
        "event_details",
    }:
        raise ValueError("Invalid event")
    name = row["name"]
    amount = row["amount"]
    ratio = row["ratio"]
    details = row["event_details"]
    if (
        not isinstance(name, str)
        or not name.strip()
        or not name.isprintable()
        or (amount is not None and (type(amount) not in (int, Decimal) or amount < 0))
        or (
            ratio is not None
            and (
                not isinstance(ratio, str)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)? *: *[0-9]+(?:\.[0-9]+)?", ratio)
                or any(Decimal(n) <= 0 for n in ratio.split(":"))
            )
        )
        or not isinstance(details, list)
        or any(
            not isinstance(item, dict)
            or set(item) != {"name", "value"}
            or not all(isinstance(v, str) for v in item.values())
            for item in details
        )
    ):
        raise ValueError("Invalid event fields")
    kind = {
        "bonus": "BONUS",
        "split": "SPLIT",
        "stock split": "SPLIT",
        "dividend": "DIVIDEND",
        "demerger": "DEMERGER",
        "de-merger": "DEMERGER",
        "rights": "RIGHTS",
    }.get(name.strip().lower(), "UNKNOWN")
    return dict(
        kind=kind,
        ex_date=_date(row["expiry_date"]),
        ratio=ratio,
        amount=None if amount is None else str(amount),
        details_sha256=hashlib.sha256(canonical_json([name, details])).hexdigest(),
    )


def _document(raw, isin, observed_at):
    if (
        isin not in reader.SAMPLE.values()
        or observed_at.utcoffset() is None
        or len(raw) > MAX_INPUT
    ):
        raise ValueError("Invalid action scope")
    body = json.loads(
        raw.decode("utf-8"), parse_float=Decimal, object_pairs_hook=_unique, parse_constant=_invalid
    )
    if (
        not isinstance(body, dict)
        or set(body) != {"status", "data"}
        or body["status"] != "success"
        or not isinstance(body["data"], list)
    ):
        raise ValueError("Invalid response")
    events = sorted((_event(row) for row in body["data"]), key=canonical_json)
    if any(a == b for a, b in pairwise(events)):
        raise ValueError("Duplicate event")
    return dict(
        schema_version=1,
        scope="upstox-pilot-actions",
        isin=isin,
        identity="CALLER_SUPPLIED",
        expected_path=f"/v2/fundamentals/{isin}/corporate-actions",
        usage="PRIVATE_RESEARCH_ONLY",
        observed_utc=observed_at.astimezone(UTC).isoformat(),
        publication_time=None,
        source_sha256=hashlib.sha256(raw).hexdigest(),
        raw_base64=base64.b64encode(raw).decode("ascii"),
        events=events,
    )


def capture(raw: bytes, isin: str, expected_sha256: str, observed_at: datetime) -> str:
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Source mismatch")
    return private_store.publish(canonical_json(_document(raw, isin, observed_at)), *STORE)


def verify(pin: str, as_of: datetime) -> dict:
    data = private_store.read(pin, *STORE)
    doc = json.loads(data)
    at = datetime.fromisoformat(doc["observed_utc"])
    if as_of.utcoffset() is None or at.utcoffset() is None or at > as_of:
        raise ValueError("Unavailable observation")
    raw = base64.b64decode(doc["raw_base64"], validate=True)
    if canonical_json(_document(raw, doc["isin"], at)) != data:
        raise ValueError("Invalid observation")
    return doc


def compare(before, after, as_of):
    a, b = verify(before, as_of), verify(after, as_of)
    if a["isin"] != b["isin"] or datetime.fromisoformat(
        a["observed_utc"]
    ) >= datetime.fromisoformat(b["observed_utc"]):
        raise ValueError("Incomparable observations")
    old, new = ({canonical_json(event): event for event in doc["events"]} for doc in (a, b))
    return dict(
        status="REVIEW",
        before=before,
        after=after,
        first_observed_utc=a["observed_utc"],
        last_observed_utc=b["observed_utc"],
        isin=a["isin"],
        source_changed=a["source_sha256"] != b["source_sha256"],
        removed=[old[k] for k in sorted(old.keys() - new.keys())],
        added=[new[k] for k in sorted(new.keys() - old.keys())],
    )
