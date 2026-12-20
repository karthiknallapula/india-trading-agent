"""Deterministic, fictional input scenarios; no market-data provider access."""

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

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


def source_specification(seed: int) -> bytes:
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Seed must be an integer in [0, 2**32)")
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


def generate_synthetic(seed: int = 42) -> SyntheticDataset:
    spec = source_specification(seed)
    source = SourceRecord(
        source_id=SOURCE_ID,
        kind=SourceKind.SYNTHETIC,
        retrieved_at=REFERENCE_AT,
        source_sha256=hashlib.sha256(spec).hexdigest(),
        generator_id="nse-fictional-intraday",
        generator_version=GENERATOR_VERSION,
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
) -> Candle:
    details = fields | (changes or {})
    context = ReplayContext(
        scope_id="synthetic:m1",
        run_id=f"seed-{seed}",
        session_id=session_id,
        trace_id=f"{trace}-r{revision}",
        recorded_at=details["available_at"],
    )
    return Candle(context=context, revision=revision, **details)
