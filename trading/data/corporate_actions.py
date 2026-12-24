"""Point-in-time, synthetic research views. Raw candles remain the execution evidence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from itertools import pairwise
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from trading.domain import Candle, Instrument, MarketSession, Provenance, SourceRecord
from trading.domain.common import Count, Identifier, Model, PositiveCount, Price, UtcTimestamp

from .history_quality import Audit, audit_history
from .storage import exact_price


class Shares(Model):
    """Split and reverse use total new shares. Bonus uses additional shares."""

    kind: Literal["split", "reverse", "bonus"]
    new: PositiveCount
    old: PositiveCount

    @model_validator(mode="after")
    def direction(self) -> Self:
        if self.kind == "split" and self.new <= self.old:
            raise ValueError("Split must increase shares")
        if self.kind == "reverse" and self.new >= self.old:
            raise ValueError("Reverse split must reduce shares")
        return self

    @property
    def multiplier(self) -> Fraction:
        return Fraction(self.new, self.old) + (1 if self.kind == "bonus" else 0)


class Dividend(Model):
    """Private research convention using a supplied unadjusted reference close."""

    kind: Literal["dividend"]
    amount: Price
    prior_close: Price
    close_at: UtcTimestamp
    close_known_at: UtcTimestamp

    @model_validator(mode="after")
    def check(self) -> Self:
        if exact_price(self.amount) >= exact_price(self.prior_close):
            raise ValueError("Dividend must be below reference price")
        if self.close_known_at < self.close_at:
            raise ValueError("Reference close cannot be known before close")
        return self


class Rename(Model):
    kind: Literal["rename"]
    old: Identifier
    new: Identifier

    @model_validator(mode="after")
    def changed(self) -> Self:
        if self.old == self.new:
            raise ValueError("Expected a symbol change")
        return self


class Action(Model):
    event_id: Identifier
    instrument_id: Identifier
    revision: Count = 0
    available_at: UtcTimestamp
    effective_at: UtcTimestamp
    provenance: Provenance
    terms: Annotated[Shares | Dividend | Rename, Field(discriminator="kind")]
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class AdjustedBar:
    raw: Candle
    prices: tuple[Fraction, Fraction, Fraction, Fraction]
    volume: Fraction


@dataclass(frozen=True, slots=True)
class ResearchView:
    audit: Audit
    original_symbol: str
    symbol_as_of: str
    price_factor: Fraction
    share_factor: Fraction
    applied: tuple[Action, ...]
    bars: tuple[AdjustedBar, ...]


def _visible(actions, inst, calendar, cutoff):
    versions = defaultdict(list)
    for record in actions:
        if type(record) is not Action or record.available_at.utcoffset() is None:
            raise ValueError("Invalid action record")
        if record.available_at > cutoff:
            continue
        a = Action.model_validate(record)
        if a.instrument_id != inst.instrument_id or a.provenance != inst.provenance:
            raise ValueError("Action identity or provenance mismatch")
        versions[a.event_id].append(a)
    active = []
    occupied = set()
    for records in versions.values():
        ordered = sorted(records, key=lambda a: a.revision)
        for index, a in enumerate(ordered):
            if (
                index != a.revision
                or a.terms.kind != ordered[0].terms.kind
                or (index and ordered[index - 1].available_at >= a.available_at)
                or (not index and a.cancelled)
            ):
                raise ValueError("Ambiguous action revision history")
        a = ordered[-1]
        if a.cancelled or a.effective_at > cutoff:
            continue
        if a.effective_at not in calendar:
            raise ValueError("Action must take effect at a known session open")
        # A rename may accompany one economic event. Never guess the order of two.
        key = (a.effective_at, isinstance(a.terms, Rename))
        if key in occupied:
            raise ValueError("Ambiguous simultaneous actions")
        occupied.add(key)
        if isinstance(a.terms, Dividend):
            d = a.terms
            previous = max((t for t in calendar if t < a.effective_at), default=None)
            if (
                previous is None
                or d.close_at != calendar[previous].close_at
                or d.close_at >= a.effective_at
                or d.close_known_at > cutoff
            ):
                raise ValueError("Unavailable or mismatched prior session close")
        active.append(a)
    return sorted(active, key=lambda a: (a.effective_at, a.event_id))


def adjust_session(
    rows: tuple[Candle, ...],
    *,
    source: SourceRecord,
    instrument: Instrument,
    sessions: tuple[MarketSession, ...],
    session_id: str,
    actions: tuple[Action, ...],
    as_of: datetime,
) -> ResearchView:
    """Restate one audited session in cutoff units using the supplied dated reference.

    Supply all revisions for this stable ID, the complete synthetic calendar,
    and the instrument reference effective on the raw session. No automatic
    adjustment from instrument.split_factor, which would apply a split twice.
    """
    if type(as_of) is not datetime or as_of.utcoffset() is None:
        raise ValueError("Expected aware cutoff")
    cutoff = as_of.astimezone(UTC)
    inst = Instrument.model_validate(instrument)
    calendar = {}
    by_id = {}
    dates = set()
    for item in sessions:
        if type(item) is not MarketSession or item.available_at.utcoffset() is None:
            raise ValueError("Invalid session record")
        if item.available_at > cutoff:
            continue
        day = MarketSession.model_validate(item)
        if (
            day.provenance != inst.provenance
            or (day.open_at is not None and day.open_at in calendar)
            or day.session_id in by_id
            or day.trade_date in dates
        ):
            raise ValueError("Ambiguous calendar or provenance")
        if day.open_at is not None:
            calendar[day.open_at] = day
        by_id[day.session_id] = day
        dates.add(day.trade_date)
    if session_id not in by_id:
        raise ValueError("Unknown session")
    day = by_id[session_id]
    if type(rows) is not tuple or any(type(c) is not Candle for c in rows):
        raise ValueError("Only raw synthetic candles may be adjusted")
    audit = audit_history(rows, source=source, instrument=inst, session=day, as_of=cutoff)
    if audit.status == "BLOCKED":
        raise ValueError("Blocked raw session")
    latest = {}
    for c in rows:
        if c.context.recorded_at <= cutoff:
            c = Candle.model_validate(c)
            prior = latest.get(c.start_at)
            if prior is None or c.revision > prior.revision:
                latest[c.start_at] = c

    price = shares = Fraction(1)
    symbol = inst.symbol
    applied = []
    events = _visible(actions, inst, calendar, cutoff)
    names = [a for a in events if isinstance(a.terms, Rename)]
    for before, after in pairwise(names):
        if before.terms.new != after.terms.old:
            raise ValueError("Broken symbol chain")
    past_names = [a.terms.new for a in names if a.effective_at <= day.open_at]
    if past_names and past_names[-1] != inst.symbol:
        raise ValueError("Stale symbol reference")
    for action in events:
        terms = action.terms
        if action.effective_at <= day.open_at:
            continue
        if action.effective_at < day.close_at:
            raise ValueError("Action inside raw session")
        if isinstance(terms, Shares):
            shares *= terms.multiplier
            price /= terms.multiplier
        elif isinstance(terms, Dividend):
            price *= 1 - Fraction(terms.amount) / Fraction(terms.prior_close)
        else:
            if terms.old != symbol:
                raise ValueError("Broken symbol chain")
            symbol = terms.new
        applied.append(action)
    bars = tuple(
        AdjustedBar(
            raw=c,
            prices=tuple(Fraction(p) * price for p in (c.open, c.high, c.low, c.close)),
            volume=shares * c.volume,
        )
        for _, c in sorted(latest.items())
    )
    return ResearchView(audit, inst.symbol, symbol, price, shares, tuple(applied), bars)
