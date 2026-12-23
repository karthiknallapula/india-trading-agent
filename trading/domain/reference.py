"""Point-in-time cash-equity reference records and session calendar."""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import Field, StringConstraints, model_validator

from .common import (
    Identifier,
    Model,
    NonEmpty,
    PositiveCount,
    Price,
    Provenance,
    SourceKind,
    UtcTimestamp,
)

IST = ZoneInfo("Asia/Kolkata")
Isin = Annotated[str, StringConstraints(pattern=r"^IN[A-Z0-9]{9}[0-9]$")]


class EffectiveReference(Model):
    effective_from: UtcTimestamp
    effective_to: UtcTimestamp | None = None
    available_at: UtcTimestamp
    provenance: Provenance

    @model_validator(mode="after")
    def validate_effective_interval(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be strictly after effective_from")
        return self

    def known_and_effective(self, effective_at: datetime, known_at: datetime) -> bool:
        if effective_at.utcoffset() is None or known_at.utcoffset() is None:
            raise ValueError("Query timestamps must be timezone-aware")
        return (
            self.available_at <= known_at
            and self.effective_from <= effective_at
            and (self.effective_to is None or effective_at < self.effective_to)
        )


class InstrumentStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    UNKNOWN = "UNKNOWN"


class Instrument(EffectiveReference):
    instrument_id: Identifier
    exchange: Literal["NSE"] = "NSE"
    segment: Literal["CASH"] = "CASH"
    symbol: Identifier
    isin: Isin | None = None
    tick_size: Price
    lot_size: PositiveCount
    series: Identifier
    status: InstrumentStatus
    # Integer forward splits only. Keep legacy references byte-compatible.
    split_factor: int | None = Field(default=None, ge=2, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def distinguish_synthetic_identity(self) -> Self:
        synthetic = self.provenance.source_kind == SourceKind.SYNTHETIC
        if synthetic and (not self.instrument_id.startswith("syn:") or self.isin is not None):
            raise ValueError("Synthetic instruments must use syn: IDs and no real ISIN")
        if not synthetic and (self.instrument_id.startswith("syn:") or self.isin is None):
            raise ValueError("Public reference instruments require a separate identity and ISIN")
        return self


class Eligibility(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    INELIGIBLE = "INELIGIBLE"
    UNKNOWN = "UNKNOWN"


class Direction(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class EligibilitySnapshot(EffectiveReference):
    instrument_id: Identifier
    long: Eligibility
    short: Eligibility
    short_research_screen: Eligibility
    reason: NonEmpty

    @model_validator(mode="after")
    def distinguish_synthetic_identity(self) -> Self:
        synthetic = self.provenance.source_kind == SourceKind.SYNTHETIC
        if synthetic != self.instrument_id.startswith("syn:"):
            raise ValueError("Eligibility provenance must match instrument identity kind")
        return self

    def permits_research(
        self, direction: Direction, effective_at: datetime, known_at: datetime
    ) -> bool:
        """A reference filter only, never permission to submit an order."""
        if not self.known_and_effective(effective_at, known_at):
            return False
        if direction is Direction.LONG:
            return self.long is Eligibility.ELIGIBLE
        if direction is Direction.SHORT:
            return (
                self.short is Eligibility.ELIGIBLE
                and self.short_research_screen is Eligibility.ELIGIBLE
            )
        return False


class SessionKind(StrEnum):
    REGULAR = "REGULAR"
    SPECIAL = "SPECIAL"
    NON_TRADING = "NON_TRADING"
    UNKNOWN = "UNKNOWN"


class SegmentKind(StrEnum):
    CONTINUOUS = "CONTINUOUS"
    AUCTION = "AUCTION"
    OTHER = "OTHER"


class SessionSegment(Model):
    kind: SegmentKind
    open_at: UtcTimestamp
    close_at: UtcTimestamp

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if self.open_at >= self.close_at:
            raise ValueError("Session segment must have a positive duration")
        return self


class MarketSession(Model):
    session_id: Identifier
    trade_date: date
    kind: SessionKind
    available_at: UtcTimestamp
    provenance: Provenance
    open_at: UtcTimestamp | None = None
    close_at: UtcTimestamp | None = None
    segments: tuple[SessionSegment, ...] = ()

    @model_validator(mode="after")
    def validate_calendar(self) -> Self:
        if self.kind in (SessionKind.NON_TRADING, SessionKind.UNKNOWN):
            if self.segments or self.open_at is not None or self.close_at is not None:
                raise ValueError("Non-trading or unknown session cannot have active segments")
            return self
        if not self.segments:
            raise ValueError("Trading session requires at least one segment")
        if self.open_at != self.segments[0].open_at or self.close_at != self.segments[-1].close_at:
            raise ValueError("Session boundaries must match its outer segments")
        previous_end = None
        for segment in self.segments:
            if (
                segment.open_at.astimezone(IST).date() != self.trade_date
                or segment.close_at.astimezone(IST).date() != self.trade_date
            ):
                raise ValueError("Cash session segments must match the IST trading date")
            if previous_end is not None and segment.open_at < previous_end:
                raise ValueError("Session segments must be ordered and nonoverlapping")
            previous_end = segment.close_at
        return self
