"""Causal synthetic NSE cash matching rules. All quantities are shares."""

from datetime import datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Annotated, NamedTuple

from pydantic import Field, ValidationError, model_validator

from trading.domain.common import (
    Count,
    Identifier,
    Model,
    PositiveCount,
    Price,
    Sha256,
    UtcTimestamp,
)
from trading.domain.market import Candle, QualityFlag
from trading.domain.reference import MarketSession

from .clock import MIN, first_bar


def aligned(price, tick):
    return (Fraction(price) / Fraction(tick)).denominator == 1


class Band(Model):
    instrument: Identifier
    session: Identifier
    source: Identifier
    revision: Count
    published: UtcTimestamp
    effective: UtcTimestamp
    until: UtcTimestamp
    previous: Price
    lower: Price
    upper: Price
    tick: Price
    lot: PositiveCount
    trading: bool
    buy_locked: bool
    sell_locked: bool

    @model_validator(mode="after")
    def valid(self):
        if (
            not self.instrument.startswith("syn:")
            or self.effective >= self.until
            or not self.lower <= self.previous <= self.upper
            or not all(aligned(p, self.tick) for p in (self.previous, self.lower, self.upper))
        ):
            raise ValueError("Invalid synthetic price band")
        return self

    def permits(self, p):
        return self.lower <= p <= self.upper and aligned(p, self.tick)

    @property
    def terms(self):
        return (
            self.lower,
            self.upper,
            self.previous,
            self.lot,
            self.tick,
            self.trading,
            self.buy_locked,
            self.sell_locked,
        )


class RejectedCandle(NamedTuple):
    """Retain only safe metadata for the venue evaluation journal."""

    revision: int | None


class Market(Model):
    session: MarketSession
    bands: tuple[Band, ...]
    participation: Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)]
    offset_ticks: Count = 0
    entry_ttl_us: PositiveCount
    first_starts: tuple[tuple[Sha256, UtcTimestamp], ...] = ()

    @model_validator(mode="after")
    def valid(self):
        if len(dict(self.first_starts)) != len(self.first_starts):
            raise ValueError("Duplicate authorization")
        if any(b.session != self.session.session_id for b in self.bands):
            raise ValueError("Wrong band session")
        return self

    def band(self, instrument, start, known, end=None):
        facts = [b for b in self.bands if b.instrument == instrument and b.published <= known]
        # Split at every known change. Never project a later regime backwards.
        points = {start}
        if end is not None:
            points.update(t for b in facts for t in (b.effective, b.until) if start < t < end)
        selected = None
        for t in sorted(points):
            active = [b for b in facts if b.effective <= t < b.until]
            if not active:
                return None
            latest = max(b.effective for b in active)
            current = [b for b in active if b.effective == latest]
            leaders = [
                b
                for b in current
                if b.revision == max(x.revision for x in current if x.source == b.source)
            ]
            if selected is None:
                selected = min(leaders, key=lambda b: b.source)
            if any(b.terms != selected.terms for b in leaders):
                return None
        return selected

    def visible_minutes(self, instrument, cutoff, candles, *, start=None):
        latest = cutoff - MIN
        for c in candles:
            if (
                c.instrument_id == instrument
                and getattr(c.context, "session_id", None) == self.session.session_id
                and c.interval_sec == 60
                and (start is None or c.start_at == start)
                and isinstance(c.start_at, datetime)
                and c.start_at.utcoffset() is not None
                and c.start_at <= latest
                and (start is not None or first_bar(self.session, c.start_at) == c.start_at)
            ):
                # An unusable publication timestamp cannot authorize a fallback.
                if isinstance(c.available_at, datetime) and c.available_at.utcoffset() is not None:
                    if c.available_at > cutoff:
                        continue
                yield c

    def evidence(self, instrument, start, cutoff, candles):
        if first_bar(self.session, start) != start:
            raise ValueError("Outside continuous minute")
        band = self.band(instrument, start, cutoff, start + MIN)
        rows = list(self.visible_minutes(instrument, cutoff, candles, start=start))
        # Select before validation so a broken correction cannot resurrect an
        # older price, and a superseded bad observation cannot poison a repair.
        if any(type(c.revision) is not int or not 0 <= c.revision < 2**63 for c in rows):
            bar = RejectedCandle(None)
        else:
            revision = max((c.revision for c in rows), default=None)
            try:
                rows = [Candle.model_validate(c) for c in rows if c.revision == revision]
                bar = rows[0] if rows else None
            except ValidationError:
                bar = RejectedCandle(revision)
        if not band:
            return None, bar, "UNRESOLVED_BAND", 0
        if not band.trading:
            return band, bar, "HALTED", 0
        if not bar:
            return band, None, "MISSING", 0
        if isinstance(bar, RejectedCandle):
            return band, bar, "INVALID_CANDLE", 0
        if any(c != bar for c in rows):
            return band, bar, "CONFLICT", 0
        if not bar.is_complete:
            return band, bar, "INCOMPLETE", 0
        if set(bar.quality_flags) - {QualityFlag.CORRECTED, QualityFlag.LATE}:
            return band, bar, "SUSPECT", 0
        if not all(band.permits(p) for p in (bar.open, bar.high, bar.low, bar.close)):
            return band, bar, "INVALID_PRICE", 0
        if not bar.volume:
            return band, bar, "ZERO_VOLUME", 0
        budget = (bar.volume * Fraction(self.participation) // band.lot) * band.lot
        if budget >= 2**63:  # The venue persists the slot budget as a SQLite INTEGER.
            return band, RejectedCandle(bar.revision), "INVALID_CANDLE", 0
        return band, bar, "VALID", budget


def quote(side, limit, bar, band, offset_ticks):
    """Return price and whether the adverse offset had to be clamped."""
    buy = side == "BUY"
    if (band.buy_locked or bar.low >= limit) if buy else (band.sell_locked or bar.high <= limit):
        return None, False
    with localcontext() as ctx:
        ctx.prec = 64
        delta = band.tick * offset_ticks
        raw = min(bar.open, limit) + delta if buy else max(bar.open, limit) - delta
        price = min(limit, bar.high, raw) if buy else max(limit, bar.low, raw)
        return price, price != raw


def short_stress(shares, opening, upper, mark, fraction):
    """Unbooked synthetic stress. Undefined when either input is unavailable."""
    if upper is None or mark is None:
        return None
    if type(shares) is not int or shares <= 0 or fraction < 0:
        raise ValueError("Invalid stress")
    with localcontext() as ctx:
        ctx.prec = 64
        return max(Decimal(0), shares * max(upper, mark * (1 + fraction)) - opening)
