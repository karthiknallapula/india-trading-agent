"""Immutable market observations; as-of safety is explicit."""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self

from pydantic import model_validator

from .common import (
    Count,
    Identifier,
    Model,
    PositiveCount,
    Price,
    Provenance,
    ReplayContext,
    SourceKind,
    UtcTimestamp,
)


class QualityFlag(StrEnum):
    INCOMPLETE = "INCOMPLETE"
    MISSING_INTERVAL = "MISSING_INTERVAL"
    LATE = "LATE"
    CORRECTED = "CORRECTED"
    UNKNOWN_SOURCE_TIME = "UNKNOWN_SOURCE_TIME"
    UNKNOWN_VOLUME = "UNKNOWN_VOLUME"
    SUSPECT = "SUSPECT"


class Candle(Model):
    context: ReplayContext
    instrument_id: Identifier
    interval_sec: PositiveCount
    start_at: UtcTimestamp
    end_at: UtcTimestamp
    available_at: UtcTimestamp
    open: Price
    high: Price
    low: Price
    close: Price
    volume: Count
    provenance: Provenance
    revision: Count = 0
    is_complete: bool
    quality_flags: tuple[QualityFlag, ...] = ()

    @model_validator(mode="after")
    def validate_candle(self) -> Self:
        if self.end_at - self.start_at != timedelta(seconds=self.interval_sec):
            raise ValueError("Candle boundaries must match the declared fixed interval")
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("Invalid OHLC bounds")
        if self.available_at < self.start_at or self.context.recorded_at < self.available_at:
            raise ValueError("Candle availability is inconsistent with its observation time")
        if self.is_complete and self.available_at < self.end_at:
            raise ValueError("A completed candle cannot be known before its end")
        if self.is_complete and QualityFlag.INCOMPLETE in self.quality_flags:
            raise ValueError("Completed candle cannot have an incomplete flag")
        if len(set(self.quality_flags)) != len(self.quality_flags):
            raise ValueError("Duplicate quality flags")
        if (
            self.provenance.source_kind != SourceKind.SYNTHETIC
            and self.interval_sec < 86400
        ):
            raise ValueError("M1 intraday candles must be synthetic")
        synthetic = self.provenance.source_kind == SourceKind.SYNTHETIC
        if synthetic != self.instrument_id.startswith("syn:"):
            raise ValueError("Candle provenance must match instrument identity kind")
        return self

    def visible_as_of(self, decision_as_of: datetime) -> bool:
        """A completed observation is visible only once the actual publication time passed."""
        if decision_as_of.utcoffset() is None:
            raise ValueError("Decision time must be timezone-aware")
        return (
            self.is_complete
            and self.end_at <= decision_as_of
            and self.available_at <= decision_as_of
        )


class EventKind(StrEnum):
    QUOTE = "QUOTE"
    TRADE = "TRADE"


class VolumeSemantics(StrEnum):
    INCREMENTAL = "INCREMENTAL"
    CUMULATIVE = "CUMULATIVE"
    UNKNOWN = "UNKNOWN"


class MarketEvent(Model):
    context: ReplayContext
    instrument_id: Identifier
    kind: EventKind
    provenance: Provenance
    exchange_time: UtcTimestamp | None = None
    received_at: UtcTimestamp
    available_at: UtcTimestamp
    source_sequence: Count | None = None
    last: Price | None = None
    bid: Price | None = None
    ask: Price | None = None
    volume: Count | None = None
    volume_semantics: VolumeSemantics = VolumeSemantics.UNKNOWN
    quality_flags: tuple[QualityFlag, ...] = ()

    @model_validator(mode="after")
    def validate_event(self) -> Self:
        if (
            self.provenance.source_kind != SourceKind.SYNTHETIC
            or not self.instrument_id.startswith("syn:")
        ):
            raise ValueError("M1 market events must be synthetic")
        if self.exchange_time is not None and self.exchange_time > self.received_at:
            raise ValueError("Exchange timestamp cannot be after receipt")
        if not self.received_at <= self.available_at <= self.context.recorded_at:
            raise ValueError("Event availability is inconsistent with its observation time")
        if self.kind is EventKind.TRADE and self.last is None:
            raise ValueError("Trade requires a last price")
        if self.kind is EventKind.QUOTE and self.bid is None and self.ask is None:
            raise ValueError("Quote requires a bid or ask")
        if self.bid is not None and self.ask is not None and self.bid > self.ask:
            raise ValueError("Crossed bid and ask")
        if self.volume is None and self.volume_semantics is not VolumeSemantics.UNKNOWN:
            raise ValueError("Volume semantics require a volume observation")
        if len(set(self.quality_flags)) != len(self.quality_flags):
            raise ValueError("Duplicate quality flags")
        return self
