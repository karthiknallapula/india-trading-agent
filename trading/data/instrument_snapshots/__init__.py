"""Private observations of locally supplied Upstox NSE beginning-of-day files."""

import base64
import gzip
import hashlib
import io
import json
import re
from datetime import UTC, datetime
from decimal import Decimal

from trading.domain.encoding import canonical_json
from trading.domain.reference import IST

from .. import private_store

SOURCE = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
MAX_INPUT = 32 * 1024**2
MAX_EXPANDED = 192 * 1024**2
STORE = ("private-instruments", ".ita-instruments", 64 * 1024**2)


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return value


def _reject_constant(_):
    raise ValueError("Nonfinite number")


def _equities(raw):
    if not raw or len(raw) > MAX_INPUT:
        raise ValueError("Invalid size")
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        content = stream.read(MAX_EXPANDED + 1)
    if len(content) > MAX_EXPANDED:
        raise ValueError("Expanded size limit")
    rows = json.loads(
        content.decode("utf-8"),
        object_pairs_hook=_unique,
        parse_float=Decimal,
        parse_constant=_reject_constant,
    )
    if not isinstance(rows, list):
        raise ValueError("Expected instrument list")
    equities = {}
    symbols = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("segment"), str):
            raise ValueError("Invalid instrument row")
        # The public NSE bundle also carries currency derivatives outside NSE_*.
        if row["segment"] == "NCD_FO":
            continue
        if not row["segment"].startswith("NSE_"):
            raise ValueError("Invalid instrument row")
        if row["segment"] != "NSE_EQ":
            continue
        if row.get("exchange") != "NSE" or not isinstance(row.get("instrument_type"), str):
            raise ValueError("Invalid cash segment")
        if not row["instrument_type"].strip():
            raise ValueError("Missing cash type")
        if row["instrument_type"] != "EQ":
            continue
        isin = row.get("isin")
        key = row.get("instrument_key")
        symbol = row.get("trading_symbol")
        lot = row.get("lot_size")
        tick = row.get("tick_size")
        cas = row.get("cas_eligible")
        if (
            not isinstance(isin, str)
            or not re.fullmatch("IN[A-Z0-9]{9}[0-9]", isin)
            or key != f"NSE_EQ|{isin}"
            or key in equities
            or not isinstance(symbol, str)
            or not symbol.isprintable()
            or not symbol
            or symbol.strip() != symbol
            or len(symbol) > 128
            or symbol in symbols
            or type(lot) is not int
            or not 0 < lot < 2**63
            or type(tick) not in (Decimal, int)
            or not 0 < tick < 10**12
            or Decimal(tick).as_tuple().exponent < -12
            or (cas is not None and type(cas) is not bool)
        ):
            raise ValueError("Invalid or ambiguous EQ reference")
        symbols.add(symbol)
        value = format(Decimal(tick), "f")
        equities[key] = dict(
            isin=isin,
            symbol=symbol,
            lot_size=lot,
            tick_size_provider=value.rstrip("0").rstrip(".") if "." in value else value,
            cas_eligible=cas,
        )
    if not equities:
        raise ValueError("No EQ instruments")
    return equities


def _document(raw, observed_at):
    if observed_at.utcoffset() is None:
        raise ValueError("Missing observation timezone")
    return dict(
        schema_version=1,
        scope="upstox-nse-eq-observation",
        status="REVIEW",
        expected_source=SOURCE,
        source_authenticity="NOT_CHECKED",
        usage="PRIVATE_RESEARCH_ONLY",
        source_sha256=hashlib.sha256(raw).hexdigest(),
        observed_utc=observed_at.astimezone(UTC).isoformat(),
        observation_date_ist=observed_at.astimezone(IST).date().isoformat(),
        effective_date=None,
        publication_time=None,
        tick_unit="UNVERIFIED",
        equities=_equities(raw),
        raw_gzip_base64=base64.b64encode(raw).decode("ascii"),
    )


def encode_snapshot(raw: bytes, expected_sha256: str, observed_at: datetime) -> bytes:
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Source pin mismatch")
    return canonical_json(_document(raw, observed_at))


def capture(raw: bytes, expected_sha256: str, observed_at: datetime) -> str:
    return private_store.publish(encode_snapshot(raw, expected_sha256, observed_at), *STORE)


def verify(pin: str, as_of: datetime) -> dict:
    data = private_store.read(pin, *STORE)
    doc = json.loads(data)
    stamp = datetime.fromisoformat(doc["observed_utc"])
    if as_of.utcoffset() is None or stamp.utcoffset() is None or stamp > as_of:
        raise ValueError("Observation unavailable at cutoff")
    raw = base64.b64decode(doc["raw_gzip_base64"], validate=True)
    if canonical_json(_document(raw, stamp)) != data:
        raise ValueError("Invalid snapshot")
    return doc


def compare(before: str, after: str, as_of: datetime) -> dict:
    old = verify(before, as_of)
    new = verify(after, as_of)
    if datetime.fromisoformat(old["observed_utc"]) >= datetime.fromisoformat(new["observed_utc"]):
        raise ValueError("Snapshots out of order")
    a, b = old["equities"], new["equities"]
    changed = {}
    for key in sorted(a.keys() & b.keys()):
        fields = sorted(field for field in a[key] if a[key][field] != b[key][field])
        if fields:
            changed[key] = fields
    prior = {r["symbol"]: key for key, r in a.items()}
    reassigned = sorted(
        r["symbol"] for key, r in b.items() if r["symbol"] in prior and prior[r["symbol"]] != key
    )
    return dict(
        status="REVIEW",
        before=before,
        after=after,
        before_date_ist=old["observation_date_ist"],
        after_date_ist=new["observation_date_ist"],
        identical_source_bytes=old["source_sha256"] == new["source_sha256"],
        appeared=sorted(b.keys() - a.keys()),
        disappeared=sorted(a.keys() - b.keys()),
        changed=changed,
        symbol_reassigned=reassigned,
    )
