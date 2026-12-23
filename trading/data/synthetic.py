"""Deterministic, fictional input scenarios; no market-data provider access."""

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext

from trading.domain import (
    Candle,
    Eligibility,
    EligibilitySnapshot,
    Instrument,
    InstrumentStatus,
    MarketSession,
    Provenance,
    QualityFlag,
    ReplayContext,
    RightsStatus,
    SegmentKind,
    SessionKind,
    SessionSegment,
    SourceKind,
    SourceRecord,
)

GENERATOR_VERSION = "v1"
EXTENDED = "extended-v1"
SESSION = "session-v1"
LIFECYCLE = "lifecycle-v1"
TICK = Decimal("0.05")
INTERVAL_SEC = 60
SOURCE_ID = "synthetic-fixture"
SOURCE_ARTIFACT_ID = "generator-spec"
REFERENCE_AT = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class SyntheticDataset:
    source_spec: bytes
    source: SourceRecord
    instruments: tuple[Instrument, ...]
    eligibility: tuple[EligibilitySnapshot, ...]
    sessions: tuple[MarketSession, ...]
    candles: tuple[Candle, ...]


def canonical_json(value: object) -> bytes:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return (encoded + "\n").encode()


def source_specification(seed: int, version: str = GENERATOR_VERSION) -> bytes:
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Seed must be an integer in [0, 2**32)")
    if version == LIFECYCLE:
        return canonical_json(
            dict(
                generator="nse-fictional-intraday",
                version=version,
                seed=seed,
                interval_sec=60,
                calendar="fictional-4x8",
                case="rename-split-delist-symbol-reuse",
                prices="raw",
                split_policy="skip-entry-session",
            )
        )
    if version == SESSION:
        return canonical_json(
            dict(
                generator="nse-fictional-intraday",
                version=version,
                seed=seed,
                interval_sec=60,
                calendar="fictional-8-24",
                case="paired-long-short",
            )
        )
    if version == EXTENDED:
        return canonical_json(
            dict(
                generator="nse-fictional-intraday",
                version=version,
                seed=seed,
                interval_sec=60,
                calendar="fictional-375-split-47-38-90",
                case="clean-split-flat-zero-volume-delayed-gap-corrected-invalidated",
            )
        )
    if version != GENERATOR_VERSION:
        raise ValueError("Unexpected generator identity/version")
    return canonical_json(
        {
            "generator": "nse-fictional-intraday",
            "version": GENERATOR_VERSION,
            "seed": seed,
            "interval_sec": INTERVAL_SEC,
            "case": "missing-incomplete-delayed-corrected-suspect",
            "calendar": "fictional-short-sessions-not-exchange-calendar",
        }
    )


def generate_synthetic(seed: int = 42, *, extended: bool = False) -> SyntheticDataset:
    with localcontext(Context(prec=34)):
        return _generate(seed, extended)


def _generate(seed: int, extended: bool) -> SyntheticDataset:
    version = EXTENDED if extended else GENERATOR_VERSION
    return _fixture(seed, version)


def _fixture(seed, version):
    spec = source_specification(seed, version)
    source = SourceRecord(
        source_id=SOURCE_ID,
        kind=SourceKind.SYNTHETIC,
        retrieved_at=REFERENCE_AT,
        source_sha256=hashlib.sha256(spec).hexdigest(),
        generator_id="nse-fictional-intraday",
        generator_version=version,
        seed=seed,
        rights_status=RightsStatus.PERMITTED,
        terms_reference="Locally generated synthetic data; timestamp is fixed fixture metadata.",
    )
    provenance = Provenance(
        source_id=source.source_id,
        source_kind=source.kind,
        artifact_id=SOURCE_ARTIFACT_ID,
        sha256=source.source_sha256,
    )
    instruments = tuple(
        Instrument(
            instrument_id=f"syn:{symbol}",
            symbol=f"SYN{symbol}",
            series="EQ",
            tick_size=TICK,
            lot_size=1,
            status=InstrumentStatus.ACTIVE,
            effective_from=REFERENCE_AT,
            available_at=REFERENCE_AT,
            provenance=provenance,
        )
        for symbol in ("ALPHA", "BETA")
    )
    eligibility = tuple(
        EligibilitySnapshot(
            instrument_id=instrument.instrument_id,
            long=Eligibility.ELIGIBLE,
            short=Eligibility.ELIGIBLE if i == 0 else Eligibility.UNKNOWN,
            short_research_screen=Eligibility.ELIGIBLE if i == 0 else Eligibility.UNKNOWN,
            reason="Fictional research eligibility only",
            effective_from=REFERENCE_AT,
            available_at=REFERENCE_AT,
            provenance=provenance,
        )
        for i, instrument in enumerate(instruments)
    )
    if version == SESSION:
        return _session(spec, source, instruments, eligibility, provenance, seed)
    if version == LIFECYCLE:
        return _lifecycle(spec, source, instruments, eligibility, provenance, seed)
    if version == EXTENDED:
        return _extended(spec, source, instruments, eligibility, provenance, seed)
    sessions = []
    for day, hour, minute, duration, kind in (
        (5, 3, 45, 8, SessionKind.REGULAR),
        (6, 4, 30, 5, SessionKind.SPECIAL),
        (7, 0, 0, 0, SessionKind.NON_TRADING),
        (8, 0, 0, 0, SessionKind.UNKNOWN),
    ):
        start = datetime(2026, 1, day, hour, minute, tzinfo=UTC)
        end = start + timedelta(minutes=duration)
        segments = (
            (SessionSegment(kind=SegmentKind.CONTINUOUS, open_at=start, close_at=end),)
            if duration
            else ()
        )
        sessions.append(
            MarketSession(
                session_id=f"fixture-{day}",
                trade_date=start.date(),
                kind=kind,
                available_at=REFERENCE_AT,
                provenance=provenance,
                segments=segments,
                open_at=start if duration else None,
                close_at=end if duration else None,
            )
        )
    rng = random.Random(seed)
    candles = []
    for index, instrument in enumerate(instruments):
        ticks = 2000 + index * 1000
        for session in sessions:
            if not session.segments:
                continue
            segment = session.segments[0]
            minutes = int((segment.close_at - segment.open_at).total_seconds()) // 60
            for i in range(minutes):
                start = segment.open_at + timedelta(minutes=i)
                end = start + timedelta(minutes=1)
                opening = ticks
                closing = max(100, opening + rng.randint(-7, 7))
                low = min(opening, closing) - rng.randint(0, 3)
                high = max(opening, closing) + rng.randint(1, 3)
                ticks = closing
                volume = rng.randint(100, 1000)
                regular = session.kind == SessionKind.REGULAR
                if index == 0 and regular and i == 3:
                    continue  # intentionally missing
                incomplete = index == 1 and regular and i == 2
                delayed = index == 0 and regular and i == 1
                available = end + timedelta(seconds=90 if delayed else 2)
                flags = (QualityFlag.INCOMPLETE,) if incomplete else ()
                if delayed:
                    flags = (QualityFlag.LATE,)
                fields = dict(
                    instrument_id=instrument.instrument_id,
                    interval_sec=INTERVAL_SEC,
                    start_at=start,
                    end_at=end,
                    available_at=available,
                    open=TICK * opening,
                    high=TICK * high,
                    low=TICK * low,
                    close=TICK * closing,
                    volume=volume,
                    provenance=provenance,
                    is_complete=not incomplete,
                    quality_flags=flags,
                )

                trace = f"{instrument.symbol}-{session.session_id}-{i}"
                candles.append(_record(fields, seed, session.session_id, trace, 0))
                if index == 0 and regular and i == 4:
                    candles.append(
                        _record(
                            fields,
                            seed,
                            session.session_id,
                            trace,
                            1,
                            {
                                "available_at": end + timedelta(minutes=3),
                                "volume": volume + 17,
                                "quality_flags": (QualityFlag.CORRECTED,),
                            },
                        )
                    )
                if index == 1 and regular and i == 5:
                    candles.append(
                        _record(
                            fields,
                            seed,
                            session.session_id,
                            trace,
                            1,
                            {
                                "available_at": end + timedelta(minutes=4),
                                "quality_flags": (QualityFlag.CORRECTED, QualityFlag.SUSPECT),
                            },
                        )
                    )
    return SyntheticDataset(spec, source, instruments, eligibility, tuple(sessions), tuple(candles))


def _record(
    fields: dict,
    seed: int,
    session_id: str,
    trace: str,
    revision: int,
    changes: dict | None = None,
    *,
    version: str = GENERATOR_VERSION,
) -> Candle:
    details = fields | (changes or {})
    context = ReplayContext(
        scope_id="synthetic:m1",
        run_id=run_name(seed, version),
        session_id=session_id,
        trace_id=f"{trace}-r{revision}",
        recorded_at=details["available_at"],
    )
    return Candle(context=context, revision=revision, **details)


def run_name(seed: int, version: str) -> str:
    if version in (SESSION, LIFECYCLE):
        return f"{version}-seed-{seed}"
    return f"extended-v1-seed-{seed}" if version == EXTENDED else f"seed-{seed}"


def _extended(spec, source, instruments, eligibility, provenance, seed) -> SyntheticDataset:
    """Independent clean, split-session and revision scenarios. Offsets are zero-based."""
    sessions = []
    candles = []
    rng = random.Random(seed)
    for day, windows in ((5, ((0, 375),)), (6, ((0, 47), (60, 38))), (7, ((0, 90),))):
        origin = datetime(2026, 1, day, 3, 45, tzinfo=UTC)
        segments = tuple(
            SessionSegment(
                kind=SegmentKind.CONTINUOUS,
                open_at=origin + timedelta(minutes=start),
                close_at=origin + timedelta(minutes=start + length),
            )
            for start, length in windows
        )
        sid = f"extended-{day}"
        sessions.append(
            MarketSession(
                session_id=sid,
                trade_date=origin.date(),
                kind=SessionKind.SPECIAL if day == 6 else SessionKind.REGULAR,
                available_at=REFERENCE_AT,
                provenance=provenance,
                segments=segments,
                open_at=segments[0].open_at,
                close_at=segments[-1].close_at,
            )
        )
        for idx, instrument in enumerate(instruments):
            for offset, length in windows:
                ticks = 2000 + 1000 * idx + day * 10 + offset
                for i in range(length):
                    start = origin + timedelta(minutes=offset + i)
                    end = start + timedelta(minutes=1)
                    opening = ticks
                    flat = day == 6 and idx == 1 and offset == 0
                    ticks += 0 if flat else rng.randint(-6, 6)
                    volume = 0 if flat else rng.randint(100, 1000)
                    if day == 7 and idx == 0 and i == 34:
                        continue
                    late = day == 7 and idx == 0 and i == 14
                    fields = dict(
                        instrument_id=instrument.instrument_id,
                        interval_sec=INTERVAL_SEC,
                        start_at=start,
                        end_at=end,
                        available_at=end + timedelta(seconds=90 if late else 2),
                        open=TICK * opening,
                        close=TICK * ticks,
                        high=TICK * (max(opening, ticks) + int(not flat)),
                        low=TICK * (min(opening, ticks) - int(not flat)),
                        volume=volume,
                        provenance=provenance,
                        is_complete=True,
                        quality_flags=(QualityFlag.LATE,) if late else (),
                    )
                    trace = f"{instrument.symbol}-{sid}-{offset + i}"
                    candles.append(_record(fields, seed, sid, trace, 0, version=EXTENDED))
                    if day == 7 and idx == 1 and i in (19, 49):
                        changes = dict(
                            available_at=end + timedelta(minutes=3),
                            quality_flags=(QualityFlag.CORRECTED,),
                        )
                        if i == 19:
                            changes.update(volume=volume + 17, close=fields["high"])
                        else:
                            changes.update(
                                quality_flags=(QualityFlag.CORRECTED, QualityFlag.SUSPECT)
                            )
                        candles.append(
                            _record(fields, seed, sid, trace, 1, changes, version=EXTENDED)
                        )
    return SyntheticDataset(spec, source, instruments, eligibility, tuple(sessions), tuple(candles))


def generate_session(seed=42):
    """Controlled, shortened fictional sessions for integration and stress tests."""
    with localcontext(Context(prec=34)):
        return _fixture(seed, SESSION)


def _session(spec, source, instruments, eligibility, provenance, seed):
    sessions = []
    rows = []
    rng = random.Random(seed)
    for day, count in ((5, 8), (6, 24)):
        start = datetime(2026, 1, day, 3, 45, tzinfo=UTC)
        end = start + timedelta(minutes=count)
        sid = f"paired-{day}"
        sessions.append(
            MarketSession(
                session_id=sid,
                trade_date=start.date(),
                kind=SessionKind.SPECIAL,
                available_at=REFERENCE_AT,
                provenance=provenance,
                open_at=start,
                close_at=end,
                segments=(
                    SessionSegment(kind=SegmentKind.CONTINUOUS, open_at=start, close_at=end),
                ),
            )
        )
        for index, inst in enumerate(instruments):
            # ALPHA moves down to 100, BETA moves up to 150. Only ALPHA may short.
            sign = 1 if index == 0 else -1
            base = 2000 + 1000 * index
            for minute in range(count):
                t = start + timedelta(minutes=minute)
                opening = (base + sign * 2 * max(0, 3 - minute)) * TICK
                close = (base + sign * 2 * max(0, 2 - minute)) * TICK
                fields = dict(
                    instrument_id=inst.instrument_id,
                    interval_sec=60,
                    start_at=t,
                    end_at=t + timedelta(minutes=1),
                    available_at=t + timedelta(seconds=62),
                    open=opening,
                    high=max(opening, close) + 2 * TICK,
                    low=min(opening, close) - 2 * TICK,
                    close=close,
                    volume=rng.randint(150, 240),
                    provenance=provenance,
                    is_complete=True,
                )
                rows.append(
                    _record(fields, seed, sid, f"{inst.symbol}-{sid}-{minute}", 0, version=SESSION)
                )
    return SyntheticDataset(spec, source, instruments, eligibility, tuple(sessions), tuple(rows))


def generate_lifecycle(seed: int = 42) -> SyntheticDataset:
    """Four fictional opens with point-in-time names and unadjusted prices."""
    with localcontext(Context(prec=34)):
        return _fixture(seed, LIFECYCLE)


def _lifecycle(spec, source, instruments, eligibility, provenance, seed):
    rng = random.Random(seed)
    a, b = instruments
    starts = [datetime(2026, 1, day, 3, 45, tzinfo=UTC) for day in range(5, 9)]

    def transition(old, day, **changes):
        return old.model_copy(
            update=dict(
                effective_from=starts[day], available_at=starts[day] - timedelta(hours=1), **changes
            )
        )

    renamed = transition(a, 1, symbol="SYNGROW")
    split = transition(renamed, 2, split_factor=2)
    retired = transition(b, 2, status=InstrumentStatus.INACTIVE)
    new = transition(b, 2, instrument_id="syn:GAMMA")
    facts = (*instruments, renamed, split, retired, new)
    eligibility = (*eligibility, transition(eligibility[1], 2, instrument_id=new.instrument_id))
    sessions, rows = [], []
    for i, start in enumerate(starts):
        sid = f"life-{start.day}"
        end = start + timedelta(minutes=8)
        sessions.append(
            MarketSession(
                session_id=sid,
                trade_date=start.date(),
                kind=SessionKind.SPECIAL,
                available_at=REFERENCE_AT,
                provenance=provenance,
                open_at=start,
                close_at=end,
                segments=(
                    SessionSegment(kind=SegmentKind.CONTINUOUS, open_at=start, close_at=end),
                ),
            )
        )
        for inst, price in ((a, 200), (b, 80)) if i < 2 else ((split, 100), (new, 35)):
            for minute in range(8):
                t = start + timedelta(minutes=minute)
                p = Decimal(price)
                fields = dict(
                    instrument_id=inst.instrument_id,
                    interval_sec=60,
                    start_at=t,
                    end_at=t + timedelta(minutes=1),
                    available_at=t + timedelta(seconds=62),
                    open=p,
                    high=p + TICK,
                    low=p - TICK,
                    close=p,
                    volume=rng.randint(100, 200),
                    provenance=provenance,
                    is_complete=True,
                )
                rows.append(
                    _record(
                        fields,
                        seed,
                        sid,
                        f"{inst.instrument_id}-{sid}-{minute}",
                        0,
                        version=LIFECYCLE,
                    )
                )
    return SyntheticDataset(spec, source, facts, eligibility, tuple(sessions), tuple(rows))
