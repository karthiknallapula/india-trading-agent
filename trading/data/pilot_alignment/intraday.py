"""Exact retrospective comparison against a pinned, separately supplied minute series."""

import json
from collections import Counter
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from trading.domain.common import (
    Identifier,
    Model,
    PositiveCount,
    Price,
    Sha256,
    SourceKind,
    UtcTimestamp,
)
from trading.domain.manifest import RightsStatus, SourceRecord
from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.scope import CLOSE, DAYS
from ..history_quality import OHLCV
from ..pilot_references import _unique
from ..pilot_securities import _read


class Manifest(Model):
    history_sha256: Sha256
    as_of: UtcTimestamp
    source: SourceRecord
    scope: Literal["NSE-CM-EQ"]
    interval: Literal["ONE_MINUTE_START_IST"]
    session: Literal["CONTINUOUS_ONLY"]
    price_basis: Literal["RAW_INR"]
    volume_unit: Literal["SHARES"]


class Minute(Model):
    symbol: Identifier
    isin: Identifier
    start: str
    prices: tuple[Price, Price, Price, Price]
    volume: PositiveCount


class Series(Model):
    rows: tuple[Minute, ...]


def _load(model, path, pin):
    raw = _read(path, pin)
    json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    return model.model_validate_json(raw)


def compare(path, pin, history, received, reviewed_at, daily):
    manifest = _load(Manifest, path, pin)
    source = manifest.source
    if (
        manifest.history_sha256 != history
        or source.source_sha256 == history
        or source.rights_status != RightsStatus.PERMITTED
        or not received <= manifest.as_of <= reviewed_at
        or not datetime.combine(DAYS[-1], CLOSE, IST) <= source.retrieved_at <= manifest.as_of
    ):
        raise ValueError("Invalid reference provenance")
    synthetic = source.kind == SourceKind.SYNTHETIC
    if not synthetic:
        host = urlsplit(source.source_url).hostname.lower().rstrip(".")
        if (
            host == "upstox.com"
            or host.endswith(".upstox.com")
            or "upstox" in source.source_id.lower()
        ):
            raise ValueError("Same provider")
    series = _load(
        Series, path.parent / (source.source_sha256 + ".ita-minutes"), source.source_sha256
    )
    # The verified pilot supplies the grid. Require canonical labels, without rounding or shifting.
    expected = {
        (symbol, row.start.astimezone(IST).isoformat()): row
        for (symbol, _), rows in daily.items()
        for row in rows
    }
    if len(expected) != 9375 or not series.rows:
        raise ValueError("Invalid comparison scope")
    fields = Counter()
    mismatched = 0
    for row in series.rows:
        target = expected.pop((row.symbol, row.start), None)
        opening, high, low, close = row.prices
        if (
            target is None
            or reader.SAMPLE[row.symbol] != row.isin
            or not low <= opening <= high
            or not low <= close <= high
            or row.volume >= 2**63
        ):
            raise ValueError("Invalid reference minute")
        changed = [
            field
            for field, a, b in zip(
                OHLCV, (*target.prices, target.volume), (*row.prices, row.volume), strict=True
            )
            if a != b
        ]
        fields.update(changed)
        mismatched += bool(changed)
    compared = len(series.rows)
    return dict(
        status="BLOCKED" if expected or mismatched else "REVIEW",
        source_kind=source.kind.value,
        independence="SYNTHETIC" if synthetic else "UNVERIFIED",
        compared=compared,
        matched=compared - mismatched,
        missing=len(expected),
        mismatched=mismatched,
        field_mismatches=dict(fields),
    )
