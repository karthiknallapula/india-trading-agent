"""Opt-in private pilot captures. Never a replay feed or an accepted snapshot."""

import base64
import json
from datetime import UTC, datetime

from trading.domain.encoding import canonical_json

from .. import private_store
from ..analytics_reader import __main__ as reader
from .assessment import assess
from .scope import CLOSE, OPEN

MAX_CAPTURE = 32_000_000


FOLDER = "private-history"
SUFFIX = ".ita-history"


def directory(*, create=False):
    return private_store.directory(FOLDER, create=create)


def _encode(cutoff, quality, responses, decoded):
    if quality.status == "BLOCKED" or tuple(decoded) != tuple(reader.SAMPLE):
        raise ValueError("Incomplete or blocked capture")
    raw = {}
    minutes = {}
    for symbol, (body, rows) in decoded.items():
        # The normal parser tolerates extensions. Never persist arbitrary message fields.
        envelope = json.loads(body, parse_float=str)
        if set(envelope) != {"status", "data"} or set(envelope["data"]) != {"candles"}:
            raise ValueError("Unsupported response extension")
        raw[symbol] = base64.b64encode(body).decode("ascii")
        minutes[symbol] = [
            dict(
                start_utc=row.start.astimezone(UTC).isoformat(),
                ohlc=[str(price) for price in row.prices],
                volume=row.volume,
            )
            for row in rows
            if OPEN <= row.start.time() < CLOSE
        ]
    return canonical_json(
        dict(
            schema_version=1,
            scope="private-upstox-history-pilot",
            host=reader.HOST,
            usage="PRIVATE_RESEARCH_ONLY",
            terms="https://upstox.com/developer/api-documentation/api-usage-policy",
            instrument_isins=reader.SAMPLE,
            interval_minutes=1,
            batch_received_utc=cutoff.astimezone(UTC).isoformat(),
            publication_time=None,
            price_basis="PROVIDER_AS_RECEIVED",
            responses=responses,
            raw_base64=raw,
            regular_minutes=minutes,
            quality=json.loads(quality.json_bytes()),
        )
    )


def store(payload: bytes, cutoff: datetime) -> str:
    if cutoff.utcoffset() is None:
        raise ValueError("Missing receipt timezone")
    cutoff = cutoff.astimezone(UTC)
    data = _encode(cutoff, *assess(payload, cutoff))
    return private_store.publish(data, FOLDER, SUFFIX, MAX_CAPTURE)


def verified_batch(pin):
    """Reconstruct every derived field from the original five body bytes."""
    data = private_store.read(pin, FOLDER, SUFFIX, MAX_CAPTURE)
    doc = json.loads(data)
    cutoff = datetime.fromisoformat(doc["batch_received_utc"])
    lines = []
    for symbol in reader.SAMPLE:
        encoded = doc["raw_base64"][symbol]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((reader.LIMIT + 2) // 3):
            raise ValueError("Invalid body")
        lines.append(symbol.encode() + b" " + encoded.encode("ascii"))
    quality, responses, decoded = assess(b"\n".join(lines), cutoff)
    if _encode(cutoff, quality, responses, decoded) != data:
        raise ValueError("Capture mismatch")
    return cutoff, quality, decoded


def verified_rows(pin):
    cutoff, quality, decoded = verified_batch(pin)
    return cutoff, quality.status, decoded


def verify(pin):
    return verified_rows(pin)[1]
