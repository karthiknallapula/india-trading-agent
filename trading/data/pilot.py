"""Offline one-minute pilot. No transport, credentials or real-data source kinds."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Self

from pydantic import model_validator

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
from trading.domain.common import Count, Model, UtcTimestamp

from .validation import _on_tick, usable

MINUTE = timedelta(minutes=1)
DEADLINE = timedelta(seconds=5)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Observation(Model):
    """Evidence for a completed traded minute. Never infer units or turnover."""

    candle: Candle
    label: Literal["start", "end"]
    unit: Literal["s", "ms"]
    epoch: Count
    received_at: UtcTimestamp
    uncertainty_ms: Count
    volume_kind: Literal["interval_shares"]

    @model_validator(mode="after")
    def verify(self) -> Self:
        c = self.candle
        if c.interval_sec != 60 or not usable(c) or not c.volume:
            raise ValueError("Expected a usable traded minute")
        expected = c.start_at if self.label == "start" else c.end_at
        # Compare integers rather than guessing epoch scale or rounding a float.
        if (expected - EPOCH) // timedelta(microseconds=1) != self.epoch * (
            1_000_000 if self.unit == "s" else 1000
        ):
            raise ValueError("Source timestamp disagrees with candle label or unit")
        if not c.end_at <= self.received_at <= c.available_at <= c.context.recorded_at:
            raise ValueError("Invalid receipt or availability order")
        if (c.revision > 0) != (QualityFlag.CORRECTED in c.quality_flags):
            raise ValueError("Revision and correction flag disagree")
        if self.uncertainty_ms > 5000:
            raise ValueError("Clock uncertainty exceeds pilot deadline")
        return self


class Window(Model):
    """One continuous instrument window, containing only evidence known by as_of."""

    source: SourceRecord
    instrument: Instrument
    session: MarketSession
    start: UtcTimestamp
    end: UtcTimestamp
    as_of: UtcTimestamp
    observations: tuple[Observation, ...]

    @model_validator(mode="after")
    def verify(self) -> Self:
        src, inst, session = self.source, self.instrument, self.session
        prov = inst.provenance
        if src.kind != SourceKind.SYNTHETIC or src.rights_status != RightsStatus.PERMITTED:
            raise ValueError("Only permitted synthetic evidence is supported")
        if (prov.source_id, prov.source_kind, prov.sha256) != (
            src.source_id,
            src.kind,
            src.source_sha256,
        ) or session.provenance != prov:
            raise ValueError("Reference provenance mismatch")
        if not self.start < self.end <= self.as_of or (self.end - self.start) % MINUTE:
            raise ValueError("Expected a closed whole-minute window")
        if not any(
            seg.kind == SegmentKind.CONTINUOUS
            and seg.open_at <= self.start < self.end <= seg.close_at
            and not (self.start - seg.open_at) % MINUTE
            for seg in session.segments
        ):
            raise ValueError("Window outside continuous calendar grid")
        if (
            inst.status != InstrumentStatus.ACTIVE
            or not inst.known_and_effective(self.start, self.start)
            or (inst.effective_to is not None and inst.effective_to < self.end)
            or src.retrieved_at > self.as_of
            or session.available_at > self.start
        ):
            raise ValueError("Inactive, stale or unknown reference")
        traces = set()
        contracts = set()
        previous = {}
        for row in sorted(self.observations, key=lambda r: (r.candle.start_at, r.candle.revision)):
            c = row.candle
            ctx = c.context
            contracts.add((ctx.scope_id, ctx.run_id, row.label, row.unit))
            if (
                len(contracts) != 1
                or ctx.session_id != session.session_id
                or c.instrument_id != inst.instrument_id
                or c.provenance != prov
                or not self.start <= c.start_at < self.end
                or (c.start_at - self.start) % MINUTE
            ):
                raise ValueError("Mixed contract, provenance, identity or grid")
            if not all(_on_tick(p, inst.tick_size) for p in (c.open, c.high, c.low, c.close)):
                raise ValueError("Off-tick price")
            if ctx.recorded_at > self.as_of:
                raise ValueError("Future observation")
            prior = previous.get(c.start_at)
            if (
                ctx.trace_id in traces
                or c.revision != (prior.revision + 1 if prior else 0)
                or (prior and c.available_at <= prior.available_at)
            ):
                raise ValueError("Duplicate trace or invalid revision sequence")
            previous[c.start_at] = c
            traces.add(ctx.trace_id)
        return self


@dataclass(frozen=True)
class Assessment:
    missing: tuple[datetime, ...]
    late: tuple[datetime, ...]
    candles: tuple[Candle, ...]


def assess(window: Window) -> Assessment:
    """Release an entire ordered window or none. Never fall back to a superseded row."""
    w = Window.model_validate(window)
    latest = {}
    for row in sorted(w.observations, key=lambda r: r.candle.revision):
        latest[row.candle.start_at] = row
    missing, late, accepted = [], [], []
    slot = w.start
    while slot < w.end:
        row = latest.get(slot)
        if row is None:
            missing.append(slot)
        else:
            c = row.candle
            margin = timedelta(milliseconds=row.uncertainty_ms)
            if (
                QualityFlag.LATE in c.quality_flags
                or c.available_at - c.end_at + margin > DEADLINE
                or w.as_of - c.available_at < margin
            ):
                late.append(slot)
            else:
                accepted.append(c)
        slot += MINUTE
    return Assessment(tuple(missing), tuple(late), () if missing or late else tuple(accepted))
