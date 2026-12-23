"""Cross-record validation and a pure point-in-time reference selector."""

import hashlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from trading.domain import (
    Candle,
    InstrumentStatus,
    Provenance,
    QualityFlag,
    RightsStatus,
    SegmentKind,
    SourceKind,
    SourceRecord,
)

from .synthetic import (
    EXTENDED,
    GENERATOR_VERSION,
    INTERVAL_SEC,
    LIFECYCLE,
    SESSION,
    SOURCE_ARTIFACT_ID,
    SyntheticDataset,
    run_name,
    source_specification,
)

Key = tuple[str, str, int, datetime]
BAD_FLAGS = frozenset(
    {
        QualityFlag.INCOMPLETE,
        QualityFlag.MISSING_INTERVAL,
        QualityFlag.SUSPECT,
        QualityFlag.UNKNOWN_SOURCE_TIME,
        QualityFlag.UNKNOWN_VOLUME,
    }
)


@dataclass(frozen=True)
class CoverageReport:
    expected_slots: int
    observed_slots: int
    candle_rows: int
    missing: tuple[Key, ...]
    incomplete: tuple[Key, ...]
    suspect: tuple[Key, ...]


def candle_key(candle: Candle) -> Key:
    return (
        candle.instrument_id,
        candle.context.session_id,
        candle.interval_sec,
        candle.start_at,
    )


def usable(candle: Candle) -> bool:
    return candle.is_complete and not BAD_FLAGS.intersection(candle.quality_flags)


def _unique(records, field: str) -> dict:
    values = {getattr(record, field): record for record in records}
    if len(values) != len(records):
        raise ValueError(f"Duplicate {field}")
    return values


def _on_tick(price: Decimal, tick: Decimal) -> bool:
    p, q = price.as_integer_ratio()
    a, b = tick.as_integer_ratio()
    return (p * b) % (q * a) == 0


def instruments_as_of(records, at, known_at):
    """Resolve published, effective instrument states by stable ID, independent of file order."""
    result = {}
    for item in records:
        if item.known_and_effective(at, known_at):
            prior = result.get(item.instrument_id)
            if prior is None or prior.effective_from < item.effective_from:
                result[item.instrument_id] = item
    return result


def _instrument_history(dataset):
    if dataset.source.generator_version != LIFECYCLE:
        if any(i.split_factor is not None for i in dataset.instruments):
            raise ValueError("Split requires lifecycle fixture")
        return _unique(dataset.instruments, "instrument_id")
    opens = {s.open_at for s in dataset.sessions if s.open_at}
    if not opens:
        raise ValueError("Lifecycle requires a session open")
    history = defaultdict(list)
    for item in dataset.instruments:
        history[item.instrument_id].append(item)
    for records in history.values():
        records.sort(key=lambda i: i.effective_from)
        for idx, item in enumerate(records):
            if (
                item.available_at > item.effective_from
                or item.effective_to is not None
                or (item.effective_from not in opens and item.effective_from > min(opens))
                or item.status == InstrumentStatus.UNKNOWN
            ):
                raise ValueError("Expected published, open-aligned lifecycle state")
            if not idx:
                if item.status != InstrumentStatus.ACTIVE or item.split_factor is not None:
                    raise ValueError("Expected active initial listing")
                continue
            prev = records[idx - 1]
            if item.effective_from == prev.effective_from:
                raise ValueError("Duplicate lifecycle state")
            if prev.status != InstrumentStatus.ACTIVE:
                raise ValueError("Delisted ID cannot be reused")
            if item.split_factor is not None and item.status != InstrumentStatus.ACTIVE:
                raise ValueError("Split requires active instrument")
    return history


def validate_dataset(dataset: SyntheticDataset) -> CoverageReport:
    source = SourceRecord.model_validate(dataset.source.model_dump())
    if source.kind != SourceKind.SYNTHETIC or source.rights_status != RightsStatus.PERMITTED:
        raise ValueError("Only permitted locally generated sources are supported in M1")
    if source.seed is None or dataset.source_spec != source_specification(
        source.seed, source.generator_version
    ):
        raise ValueError("Generator specification does not match declared seed/version")
    if hashlib.sha256(dataset.source_spec).hexdigest() != source.source_sha256:
        raise ValueError("Source spec hash mismatch")
    if source.generator_id != "nse-fictional-intraday" or source.generator_version not in (
        GENERATOR_VERSION,
        EXTENDED,
        LIFECYCLE,
        SESSION,
    ):
        raise ValueError("Unexpected generator identity/version")
    provenance = Provenance(
        source_id=source.source_id,
        source_kind=source.kind,
        artifact_id=SOURCE_ARTIFACT_ID,
        sha256=source.source_sha256,
    )
    instruments = _instrument_history(dataset)
    # Publication timestamp versions each instrument's synthetic facts.
    seen = set()
    for fact in dataset.eligibility:
        if fact.instrument_id not in instruments:
            raise ValueError("Unknown eligibility instrument")
        key = (fact.instrument_id, fact.available_at)
        if key in seen:
            raise ValueError("Ambiguous eligibility publication")
        seen.add(key)
    sessions = _unique(dataset.sessions, "session_id")
    _unique(dataset.sessions, "trade_date")
    if not instruments or not sessions or not dataset.candles:
        raise ValueError("Missing instrument or session reference records")
    for record in (*dataset.instruments, *dataset.eligibility, *dataset.sessions, *dataset.candles):
        type(record).model_validate(record.model_dump())
        if record.provenance != provenance:
            raise ValueError("Record provenance mismatch")
    expected: set[Key] = set()
    reference = {}
    for session in sessions.values():
        for segment in session.segments:
            if segment.kind != SegmentKind.CONTINUOUS:
                continue
            visible = instruments_as_of(dataset.instruments, segment.open_at, segment.open_at)
            symbols = set()
            for instrument in visible.values():
                if instrument.status != InstrumentStatus.ACTIVE:
                    continue
                if instrument.symbol in symbols:
                    raise ValueError("Ambiguous active symbol")
                symbols.add(instrument.symbol)
                reference[instrument.instrument_id, session.session_id] = instrument
                start = segment.open_at
                while start + timedelta(seconds=INTERVAL_SEC) <= segment.close_at:
                    expected.add(
                        (instrument.instrument_id, session.session_id, INTERVAL_SEC, start)
                    )
                    start += timedelta(seconds=INTERVAL_SEC)
    groups: dict[Key, list[Candle]] = defaultdict(list)
    traces = set()
    for candle in dataset.candles:
        key = candle_key(candle)
        if key not in expected:
            raise ValueError("Unknown instrument/session, or candle outside aligned calendar slots")
        instrument = reference[candle.instrument_id, candle.context.session_id]
        session = sessions[candle.context.session_id]
        if not instrument.known_and_effective(candle.start_at, candle.available_at):
            raise ValueError(
                "Instrument reference not effective/known when candle became available"
            )
        if session.available_at > candle.available_at:
            raise ValueError("Session not known at candle availability")
        if candle.context.scope_id != "synthetic:m1" or candle.context.run_id != run_name(
            source.seed, source.generator_version
        ):
            raise ValueError("Incorrect synthetic run or scope")
        if candle.context.trace_id in traces:
            raise ValueError("Duplicate trace")
        traces.add(candle.context.trace_id)
        if not all(
            _on_tick(p, instrument.tick_size)
            for p in (
                candle.open,
                candle.high,
                candle.low,
                candle.close,
            )
        ):
            raise ValueError("OHLC does not conform to instrument tick")
        groups[key].append(candle)
    incomplete, suspect = [], []
    for key, revisions in groups.items():
        ordered = sorted(revisions, key=lambda c: c.revision)
        if [c.revision for c in ordered] != list(range(len(ordered))):
            raise ValueError("Duplicate or non-contiguous candle revisions")
        if any(a.available_at >= b.available_at for a, b in pairwise(ordered)):
            raise ValueError("Revision availability must strictly increase")
        latest = ordered[-1]
        if not latest.is_complete:
            incomplete.append(key)
        elif not usable(latest):
            suspect.append(key)
    return CoverageReport(
        expected_slots=len(expected),
        observed_slots=len(groups),
        candle_rows=len(dataset.candles),
        missing=tuple(sorted(expected - groups.keys())),
        incomplete=tuple(sorted(incomplete)),
        suspect=tuple(sorted(suspect)),
    )


def select_as_of(
    candles: tuple[Candle, ...],
    decision_as_of: datetime,
    instrument_id: str | None = None,
) -> tuple[Candle, ...]:
    """For an already-validated dataset, pick newest known revision, then filter quality.

    Filtering quality before choosing the latest revision would silently resurrect bad data.
    """
    if decision_as_of.utcoffset() is None:
        raise ValueError("Decision timestamp must be aware")
    latest: dict[Key, Candle] = {}
    for candle in candles:
        if instrument_id is not None and candle.instrument_id != instrument_id:
            continue
        if candle.end_at > decision_as_of or candle.available_at > decision_as_of:
            continue
        key = candle_key(candle)
        if key not in latest or latest[key].revision < candle.revision:
            latest[key] = candle
    return tuple(latest[key] for key in sorted(latest) if usable(latest[key]))
