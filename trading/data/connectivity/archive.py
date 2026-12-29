"""Opt-in private pilot captures. Never a replay feed or an accepted snapshot."""

import base64
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from trading.domain.encoding import canonical_json

from ..analytics_reader import __main__ as reader
from .assessment import assess
from .scope import CLOSE, OPEN

MAX_CAPTURE = 32_000_000


def directory(*, create=False):
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    root = base / "IndiaTradingAgent" / "private-history"
    if not base.is_absolute() or base.drive.startswith("\\\\") or ".." in base.parts:
        raise ValueError("Unsafe archive root")
    for part in (root, *root.parents):
        if (
            part.is_symlink()
            or part.is_junction()
            or part.name.lower().startswith("onedrive")
            or (part / ".git").is_file()
            or (part / ".git" / "HEAD").is_file()
        ):
            raise ValueError("Unsafe archive location")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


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
    if len(data) > MAX_CAPTURE:
        raise ValueError("Oversize capture")
    pin = hashlib.sha256(data).hexdigest()
    root = directory(create=True)
    target = root / f"{pin}.ita-history"
    # Link a complete, flushed file without overwriting any existing version.
    with NamedTemporaryFile(dir=root, suffix=".ita-part", delete_on_close=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        try:
            os.link(tmp.name, target)
        except FileExistsError:
            if _read(pin) != data:
                raise ValueError("Conflicting capture") from None
    return pin


def _read(pin):
    if not re.fullmatch("[a-f0-9]{64}", pin):
        raise ValueError("Invalid archive pin")
    path = directory() / f"{pin}.ita-history"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CAPTURE:
        raise ValueError("Invalid capture")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != pin:
        raise ValueError("Capture changed")
    return data


def verify(pin):
    """Reconstruct every derived field from the original five body bytes."""
    data = _read(pin)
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
    return quality.status
