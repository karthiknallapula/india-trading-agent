"""Exact synthetic charge schedules, FIFO changes and projected loss calculations."""

from dataclasses import dataclass
from datetime import date
from decimal import Context, Inexact, localcontext
from decimal import Decimal as D
from functools import wraps
from typing import Annotated, Literal

from pydantic import Field, model_validator

from trading.domain.common import Count, Model, Price, UtcTimestamp

from .events import Posting
from .run import h

ZERO = D(0)
Amount = Annotated[D, Field(ge=0, allow_inf_nan=False)]


def exact(fn):
    @wraps(fn)
    def calculate(*args, **kwargs):
        with localcontext(Context(prec=80)) as ctx:
            ctx.traps[Inexact] = True
            return fn(*args, **kwargs)

    return calculate


class Schedule(Model):
    start: date
    end: date
    known: UtcTimestamp
    scenario: Literal["A", "B", "OFF"]

    @model_validator(mode="after")
    def interval(self):
        if self.start >= self.end:
            raise ValueError("Invalid fee period")
        return self

    @exact
    def charges(self, side, value, *, orders=1):
        if side not in ("BUY", "SELL") or value < 0 or type(orders) is not int or orders < 1:
            raise ValueError("Invalid order value")
        if not value or self.scenario == "OFF":
            return {}
        # For k orders, at most k minimums, or percentage brokerage on
        # aggregate turnover plus at most k-1 minimums. Cap each at 20.
        brokerage = min(D(20) * orders, D(5) * (orders - 1) + max(D(5), value * D("0.001")))
        exchange = value * D("0.0000307" if self.scenario == "A" else "0.0000297")
        levy = value * D("0.000001")
        gst = (brokerage + exchange + levy + levy) * D("0.18")
        return dict(
            brokerage=brokerage,
            exchange=exchange,
            sebi=levy,
            ipft=levy,
            gst=gst,
            stamp=value * D("0.00003") if side == "BUY" else ZERO,
            stt=value * D("0.00025") if side == "SELL" else ZERO,
        )

    @exact
    def delta(self, side, value, prior=ZERO):
        if value < 0:
            raise ValueError("Negative turnover")
        old = self.charges(side, prior)
        return tuple(
            (k, v - old.get(k, ZERO)) for k, v in self.charges(side, prior + value).items()
        )

    @exact
    def cost(self, side, value, prior=ZERO):
        return sum((v for _, v in self.delta(side, value, prior)), ZERO)


class Policy(Model):
    opening: Price
    schedules: tuple[Schedule, ...]
    fixed: Amount = ZERO
    rms_charge: Amount | None = Field(default=None, exclude_if=lambda value: value is None)
    daily_cap: Price
    drawdown_cap: Price
    gap_ticks: Count = 1
    horizon: Count = 3

    def fee_profile(self):
        if self.rms_charge is None:
            return h("fees", self.schedules, self.fixed)
        return h("fees", self.schedules, self.fixed, self.rms_charge)

    def select(self, day, as_of):
        valid = [s for s in self.schedules if s.start <= day < s.end and s.known <= as_of]
        if len(valid) != 1:
            raise ValueError("Missing or overlapping fee schedules")
        return valid[0]


@dataclass(frozen=True)
class Lot:
    trade: str
    quantity: int
    price: D


@exact
def pledged(lots):
    return sum((-lot.quantity * lot.price for lot in lots if lot.quantity < 0), ZERO)


@exact
def allocate(lots, trade, signed, price, costs):
    """Consume oldest opposing inventory and retain any genuine reversal."""
    if type(signed) is not int or not signed or price <= 0:
        raise ValueError("Invalid fill")
    left = signed
    remaining = []
    changes = []
    realized = ZERO
    for lot in lots:
        q = lot.quantity
        if left * q < 0:
            matched = min(abs(q), abs(left)) * (1 if q > 0 else -1)
            realized += matched * (price - lot.price)
            changes.append((lot.trade, -matched))
            q -= matched
            left += matched
        if q:
            remaining.append(Lot(lot.trade, q, lot.price))
    if left:
        remaining.append(Lot(trade, left, price))
        changes.append((trade, left))
    lock = pledged(remaining) - pledged(lots)
    posting = Posting(
        kind="POSTING",
        lots=tuple(changes),
        cash=-signed * price - sum(v for _, v in costs),
        collateral=lock,
        restricted=lock,
        costs=costs,
        realized=realized,
    )
    return remaining, posting


@exact
def exit_fees(side, n, lot, fees, orders, price):
    """Bound distinct fee-bearing exits by both orders and tradable lots."""
    if not n:
        return ZERO
    lots = n // lot
    if lots < 1 or n % lot or orders < 1:
        raise ValueError("Invalid exit projection")
    if orders >= lots:
        return lots * fees.cost(side, lot * price)
    return sum(fees.charges(side, n * price, orders=orders).values(), ZERO)


@exact
def entry_budget(order, n, band, fees, policy, prior=ZERO, *, max_orders=None, exit_price=None):
    if not n:
        return ZERO
    if order.purpose != "ENTRY" or n % band.lot:
        raise ValueError("Invalid entry quantity")
    buy = order.side == "BUY"
    distance = (order.limit - order.child_limit) * (1 if buy else -1)
    if distance <= 0:
        raise ValueError("Invalid protective distance")
    gap = band.tick * policy.gap_ticks * policy.horizon
    if max_orders is None:
        max_orders = n // band.lot
    fee_base = order.limit if buy else band.upper
    return (
        n * (distance + gap)
        + fees.cost(order.side, n * fee_base, prior)
        + exit_fees(
            "SELL" if buy else "BUY", n, band.lot, fees, max_orders, exit_price or order.child_limit
        )
    )


@exact
def open_price_risk(lot, mark, band, policy, verified_limit):
    long = lot.quantity > 0
    endpoint = band.lower if long else band.upper
    price = endpoint
    if verified_limit is not None:
        gap = band.tick * policy.gap_ticks * policy.horizon
        price = max(endpoint, verified_limit - gap) if long else min(endpoint, verified_limit + gap)
    return max(ZERO, lot.quantity * (mark - price))


@exact
def open_risk(lot, mark, band, fees, policy, verified_limit=None, prior=ZERO):
    long = lot.quantity > 0
    endpoint = band.lower if long else band.upper
    cost = fees.cost(
        "SELL" if long else "BUY",
        abs(lot.quantity) * (verified_limit if verified_limit is not None else endpoint),
        prior,
    )
    return open_price_risk(lot, mark, band, policy, verified_limit) + cost


@dataclass(frozen=True)
class Balance:
    cash: D
    restricted: D
    collateral: D
    pending: D
    free: D
    realized: D
    unrealized: D | None
    fees: D
    fixed: D
    equity: D | None
    high_water: D
    daily_loss: D | None
    drawdown: D | None
    gross: D | None
    fresh: bool
    stress: D | None
    finalized: bool

    @exact
    def permits(self, policy, candidate):
        if (
            candidate is None
            or candidate < 0
            or self.finalized
            or not self.fresh
            or self.stress is None
            or self.daily_loss is None
            or self.drawdown is None
        ):
            return False
        extra = self.stress + candidate
        return (
            self.daily_loss < policy.daily_cap
            and self.drawdown < policy.drawdown_cap
            and self.daily_loss + extra <= policy.daily_cap
            and self.drawdown + extra <= policy.drawdown_cap
        )
