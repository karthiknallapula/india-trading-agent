"""Offline quality audit for a synthetic archive, one instrument and session at a time."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
from typing import Literal

from trading.domain import (
    Candle,
    Instrument,
    InstrumentStatus,
    MarketSession,
    QualityFlag,
    RightsStatus,
    SegmentKind,
    SourceKind,
    SourceRecord,
)

from .storage import exact_price
from .upstox_mock import HistoricalMinute
from .validation import BAD_FLAGS, _on_tick

MINUTE = timedelta(minutes=1)
WIDTHS = (1, 5, 15, 30)
OHLCV = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True, slots=True)
class ArchiveBar:
    """Retrieval marks archive visibility only. It cannot establish publication time."""

    instrument_id: str
    start: datetime
    prices: tuple[Decimal, Decimal, Decimal, Decimal]
    volume: int
    retrieved_at: datetime
    minutes: int = 1
    revision: int = 0
    flags: tuple[QualityFlag, ...] = ()

    @classmethod
    def from_minute(cls, row: HistoricalMinute):
        return cls(row.instrument_id, row.start, row.prices, row.volume, row.retrieved_at)


@dataclass(frozen=True, slots=True, order=True)
class Finding:
    start: datetime
    minutes: int
    code: str
    fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Audit:
    instrument_id: str
    session_id: str
    as_of: datetime
    intervals: tuple[int, ...]
    expected_minutes: int
    valid_minutes: int
    compared: int
    errors: tuple[Finding, ...]
    warnings: tuple[Finding, ...]

    @property
    def status(self) -> Literal["BLOCKED", "REVIEW", "CLEAN"]:
        if self.errors or not self.expected_minutes:
            return "BLOCKED"
        return "REVIEW" if self.warnings else "CLEAN"


def _utc(t):
    if type(t) is not datetime or t.utcoffset() is None:
        raise ValueError("An aware archive timestamp is required")
    return t.astimezone(UTC)


def _invalid(bar, tick):
    if type(bar.flags) is not tuple or any(type(f) is not QualityFlag for f in bar.flags):
        raise ValueError("Invalid archive quality flags")
    for flag in sorted(BAD_FLAGS.intersection(bar.flags)):
        yield flag.value
    prices = bar.prices
    if (
        type(prices) is not tuple
        or len(prices) != 4
        or any(type(p) is not Decimal or not p.is_finite() or p <= 0 for p in prices)
    ):
        yield "INVALID_PRICE"
    else:
        opening, high, low, close = prices
        if not low <= min(opening, close) <= max(opening, close) <= high:
            yield "OHLC_BOUNDS"
        try:
            normalized = tuple(exact_price(p) for p in prices)
        except ValueError:
            yield "PRICE_STORAGE_PRECISION"
        else:
            if tick is not None and not all(_on_tick(p, tick) for p in normalized):
                yield "OFF_TICK"
    if type(bar.volume) is not int or not 0 < bar.volume < 2**63:
        yield "UNVERIFIED_VOLUME"
    if _utc(bar.retrieved_at) - _utc(bar.start) < MINUTE * bar.minutes:
        yield "RETRIEVED_BEFORE_CLOSE"


def _compare(bar, children):
    expected = (
        children[0].prices[0],
        max(c.prices[1] for c in children),
        min(c.prices[2] for c in children),
        children[-1].prices[3],
        sum(c.volume for c in children),
    )
    actual = (*bar.prices, bar.volume)
    return tuple(name for name, a, b in zip(OHLCV, actual, expected, strict=True) if a != b)


def _anomalies(slots, valid):
    """Conservative review hints using only adjacent valid observations."""
    previous = None
    repeats = 0
    for start in slots:
        current = valid.get((start, 1))
        if current is not None and previous is not None:
            prior = Fraction(previous.prices[3])
            if any(abs(Fraction(p) - prior) * 10 >= prior for p in current.prices):
                yield Finding(start, 1, "PRICE_MOVE")
            if max(current.volume, previous.volume) >= 10 * min(current.volume, previous.volume):
                yield Finding(start, 1, "VOLUME_MOVE")
            if current.prices == previous.prices and current.volume == previous.volume:
                repeats += 1
                if repeats == 3:
                    yield Finding(start, 1, "POSSIBLY_STALE")
            else:
                repeats = 1
        else:
            repeats = 1
        previous = current


# Bump when the rules for archived synthetic minutes change.
AUDIT_VERSION = "history-quality-1"


def _checked_references(source, instrument, session, cutoff):
    src = SourceRecord.model_validate(source)
    inst = Instrument.model_validate(instrument)
    day = MarketSession.model_validate(session)
    prov = inst.provenance
    if (
        src.kind != SourceKind.SYNTHETIC
        or src.rights_status != RightsStatus.PERMITTED
        or src.retrieved_at > cutoff
        or prov != day.provenance
        or (src.kind, src.source_id, src.source_sha256)
        != (prov.source_kind, prov.source_id, prov.sha256)
    ):
        raise ValueError("Expected matching permitted synthetic references")
    if (
        day.open_at is None
        or day.available_at > cutoff
        or inst.status != InstrumentStatus.ACTIVE
        or not inst.known_and_effective(day.open_at, cutoff)
        or (inst.effective_to is not None and inst.effective_to < min(day.close_at, cutoff))
    ):
        raise ValueError("Unavailable or inactive session reference")
    return inst, day


def audit_history(
    rows: tuple[ArchiveBar | HistoricalMinute | Candle, ...],
    *,
    source: SourceRecord,
    instrument: Instrument,
    session: MarketSession,
    as_of: datetime,
    compare: tuple[int, ...] = (),
) -> Audit:
    """Audit closed slots through as_of. Pass every known revision and requested comparison bar."""
    cutoff = _utc(as_of)
    inst, day = _checked_references(source, instrument, session, cutoff)
    if (
        type(compare) is not tuple
        or any(type(m) is not int or m not in WIDTHS[1:] for m in compare)
        or len(set(compare)) != len(compare)
    ):
        raise ValueError("Choose unique comparison widths from 5, 15 and 30")
    tick = exact_price(inst.tick_size)
    widths = (1, *sorted(compare))
    expected = set()
    segments = []
    for segment in day.segments:
        if segment.kind != SegmentKind.CONTINUOUS:
            continue
        start = segment.open_at
        if start.second or start.microsecond or (segment.close_at - start) % MINUTE:
            raise ValueError("Unaligned session grid")
        count = max(0, (min(segment.close_at, cutoff) - start) // MINUTE)
        segments.append(tuple(start + i * MINUTE for i in range(count)))
        for width in widths:
            expected.update((start + i * MINUTE, width) for i in range(0, count - width + 1, width))

    return _audit_grid(
        rows,
        inst.instrument_id,
        day.session_id,
        day.open_at,
        cutoff,
        segments,
        expected,
        widths,
        tick,
        inst.provenance,
    )


def _audit_grid(
    rows, instrument_id, session_id, opening, cutoff, segments, expected, widths, tick, prov
):
    """Shared slot checks. An unverified tick can never produce CLEAN status."""
    errors = []
    warnings = [] if tick is not None else [Finding(opening, 1, "TICK_UNVERIFIED")]
    groups = defaultdict(list)
    runs = set()
    for row in rows:
        if type(row) is Candle:
            if _utc(row.context.recorded_at) > cutoff:
                continue
            c = Candle.model_validate(row)
            runs.add((c.context.run_id, c.context.scope_id))
            if (
                len(runs) != 1
                or c.context.session_id != session_id
                or c.provenance != prov
                or c.interval_sec % 60
            ):
                raise ValueError("Mixed run, session, provenance or non-minute candle")
            flags = c.quality_flags if c.is_complete else (*c.quality_flags, QualityFlag.INCOMPLETE)
            row = ArchiveBar(
                c.instrument_id,
                c.start_at,
                (c.open, c.high, c.low, c.close),
                c.volume,
                c.context.recorded_at,
                c.interval_sec // 60,
                c.revision,
                flags,
            )
        if type(row) is HistoricalMinute:
            row = ArchiveBar.from_minute(row)
        if type(row) is not ArchiveBar:
            raise ValueError("Unexpected archive row type")
        if _utc(row.retrieved_at) > cutoff:
            continue
        if (
            row.instrument_id != instrument_id
            or type(row.minutes) is not int
            or row.minutes not in widths
            or type(row.revision) is not int
            or row.revision < 0
        ):
            raise ValueError("Unexpected instrument, interval or revision")
        key = (_utc(row.start), row.minutes)
        if key not in expected:
            errors.append(Finding(*key, "OUTSIDE_GRID"))
            continue
        groups[key].append(row)

    valid = {}
    for key in sorted(expected):
        records = sorted(groups[key], key=lambda r: r.revision)
        if not records:
            errors.append(Finding(*key, "MISSING"))
            continue
        if len({r.revision for r in records}) != len(records):
            errors.append(Finding(*key, "DUPLICATE"))
            continue
        if records[-1].revision != len(records) - 1 or any(
            _utc(a.retrieved_at) >= _utc(b.retrieved_at) for a, b in pairwise(records)
        ):
            errors.append(Finding(*key, "REVISION_SEQUENCE"))
            continue
        latest = records[-1]
        issues = list(_invalid(latest, tick))
        if issues:
            errors.extend(Finding(*key, code) for code in issues)
        else:
            valid[key] = latest
        if QualityFlag.LATE in latest.flags:
            warnings.append(Finding(*key, "LATE"))
        if any(code for r in records[:-1] for code in _invalid(r, tick)):
            warnings.append(Finding(*key, "SUPERSEDED_INVALID"))

    compared = 0
    for (start, width), bar in valid.items():
        if width == 1:
            continue
        children = [valid.get((start + i * MINUTE, 1)) for i in range(width)]
        if None in children:
            errors.append(Finding(start, width, "UNVERIFIABLE_AGGREGATE"))
            continue
        compared += 1
        mismatch = _compare(bar, children)
        if mismatch:
            errors.append(Finding(start, width, "AGGREGATE_MISMATCH", mismatch))
    for slots in segments:
        warnings.extend(_anomalies(slots, valid))
    for width in widths:
        if not any(w == width for _, w in expected):
            errors.append(Finding(opening, width, "NO_CLOSED_WINDOW"))
    return Audit(
        instrument_id,
        session_id,
        cutoff,
        widths,
        sum(map(len, segments)),
        sum(w == 1 for _, w in valid),
        compared,
        tuple(sorted(errors)),
        tuple(sorted(warnings)),
    )
