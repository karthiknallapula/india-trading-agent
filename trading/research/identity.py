"""Versioned, platform-independent logical identities for synthetic replay."""

import json
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256

from pydantic import BaseModel

from trading.domain import Candle


def decimal_text(value: Decimal) -> str:
    """Exact fixed-point form, independent of ambient precision."""
    if not value.is_finite():
        raise ValueError("Nonfinite decimal")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _encode(value):
    if isinstance(value, BaseModel):
        return _encode(value.model_dump())
    if isinstance(value, Decimal):
        return ["decimal", decimal_text(value)]
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("Naive timestamp")
        return ["utc", value.astimezone(UTC).isoformat(timespec="microseconds")]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise TypeError("Expected text keys")
        return ["map", [(k, _encode(value[k])) for k in sorted(value)]]
    if isinstance(value, (tuple, list)):
        return ["sequence", [_encode(v) for v in value]]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    raise TypeError("Unsupported identity value")


def _json(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True)


def logical_payload(kind: str, *parts) -> str:
    """Canonical ASCII input for a logical identity."""
    return _json(["replay-v1", kind, _encode(parts)])


def logical_key(kind: str, *parts) -> str:
    return sha256(logical_payload(kind, *parts).encode("ascii")).hexdigest()


def logical_key_with_rows(kind: str, *parts, rows: Iterable[object]) -> str:
    """Equivalent to logical_key(kind, *parts, list(rows)), retaining one row at a time."""
    # The last argument encodes as ["sequence",[]]. Reuse the canonical envelope,
    # including nested header fields, and fill only its final empty array.
    prefix, marker, suffix = logical_payload(kind, *parts, ()).rpartition("[]")
    if not marker or not prefix.endswith('["sequence",') or suffix != "]]]]":
        raise ValueError("Unexpected logical sequence encoding")
    digest = sha256(prefix.encode("ascii"))
    digest.update(b"[")
    for index, row in enumerate(rows):
        if index:
            digest.update(b",")
        digest.update(_json(_encode(row)).encode("ascii"))
    digest.update(b"]")
    digest.update(suffix.encode("ascii"))
    return digest.hexdigest()


def candle_key(c: Candle) -> str:
    fields = c.model_dump(exclude={"context", "provenance"})
    fields["quality_flags"] = sorted(c.quality_flags)
    return logical_key("minute", c.context.session_id, fields)
