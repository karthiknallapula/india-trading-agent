"""Frozen limits and deterministic sizing for synthetic cash equity only."""

from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction

from trading.domain.common import Count, Identifier, Model, PositiveCount, Price
from trading.execution.contracts import AuthorizedOrder, Proposal
from trading.research.identity import candle_key

from .accounting import entry_budget, exact
from .clock import MIN, first_bar
from .ledger import Veto
from .run import client_ref, entry_id, h


class Limits(Model):
    version: Identifier
    per_trade: Price
    gross: Price
    quantity: PositiveCount
    positions: PositiveCount
    children: PositiveCount
    writes_per_second: PositiveCount
    scan_capacity: PositiveCount
    reconcile_us: PositiveCount
    atr_period: PositiveCount = 3
    multiplier: Price = D(1)
    cushion_ticks: PositiveCount = 2
    offset_ticks: Count = 0
    working_delay_us: Count = 0
    emergency_band: bool = False


def ticks(value, tick, up):
    units = Fraction(value) / Fraction(tick)
    return (-(-units // 1) if up else units // 1) * tick


@exact
def levels(band, side, close, atr, limits):
    if not atr or atr <= 0:
        raise Veto("ATR_UNAVAILABLE")
    buy = side == "BUY"
    limit = ticks(close, band.tick, not buy)
    direction = -1 if buy else 1
    trigger = ticks(limit + direction * atr * limits.multiplier, band.tick, not buy)
    stop = trigger + direction * limits.cushion_ticks * band.tick
    if not all(band.permits(p) for p in (limit, trigger, stop)):
        raise Veto("OUTSIDE_BAND")
    return limit, trigger, stop


@exact
def exit_price(band, side, mark, fresh, prior, limits, reason):
    if not band or not band.trading:
        raise Veto("UNKNOWN_BAND")
    buy = side == "BUY"
    if band.buy_locked if buy else band.sell_locked:
        raise Veto("BAND_LOCK")
    if not fresh or mark is None:
        if not limits.emergency_band or reason not in ("DEADLINE", "PROTECT"):
            raise Veto("STALE_MARK")
        anchor = band.upper if buy else band.lower
    else:
        anchor = ticks(mark, band.tick, buy) + (1 if buy else -1) * limits.offset_ticks * band.tick
    if prior is not None:
        anchor = max(anchor, prior + band.tick) if buy else min(anchor, prior - band.tick)
    price = max(band.lower, min(anchor, band.upper))
    if prior is not None and (price <= prior if buy else price >= prior):
        raise Veto("BAND_LOCK")
    return price


def preflight(clock, session, now, limits, *, cancel):
    us = clock.order_us
    if cancel:
        us += clock.cancel_us + clock.allowance_us + clock.max_delivery_us + limits.reconcile_us
    latest = now + timedelta(microseconds=us)
    if latest >= clock.deadlines(session)[2] or first_bar(session, latest) is None:
        raise Veto("INSUFFICIENT_TIME")


def proposal(run, c, policy):
    keys = run.project(
        c,
        state=c.state,
        screen_key=c.screen_key,
        session_id=c.session_id,
        snapshot_key=c.snapshot_key,
    )
    return keys, Proposal(
        proposal_id=h("proposal", keys.decision, keys.signal, policy),
        decision_key=keys.decision,
        snapshot_key=c.snapshot_key,
        instrument_id=c.instrument_id,
        action=c.action.replace("ENTER", "OPEN").replace("EXIT", "CLOSE"),
        as_of=c.created_at,
        valid_until=run.clock.deadline(c),
        policy=policy,
    )


def anchor(market, original, bar, period):
    end = original.segment_open + ((original.as_of - original.segment_open) // MIN) * MIN
    b = market.band(original.instrument_id, end - MIN, original.as_of, end)
    if (
        not b
        or not bar
        or bar.instrument_id != original.instrument_id
        or bar.end_at != end
        or not any(r.content_key == candle_key(bar) for r in original.inputs)
    ):
        raise Veto("INVALID_ANCHOR")
    _, _, quality, _ = market.evidence(original.instrument_id, end - MIN, original.as_of, [bar])
    if quality != "VALID":
        raise Veto("INVALID_ANCHOR")
    atr = next(
        (
            f.value
            for f in original.features
            if f.spec.key == (1, "atr", period) and f.window_end == end and f.input_count >= period
        ),
        None,
    )
    if not atr:
        raise Veto("ATR_UNAVAILABLE")
    return bar.close, atr


@exact
def size(engine, p, signal, close, atr):
    symbol = p.instrument_id
    band = engine.band(symbol)
    if not band or not band.trading:
        raise Veto("UNKNOWN_BAND")
    side = "BUY" if p.action == "OPEN_LONG" else "SELL"
    limits = engine.limits
    price, trigger, stop = levels(band, side, close, atr, limits)
    i = entry_id(engine.stores.experiment, signal)
    unit = AuthorizedOrder(
        intent_id=i,
        client_ref=client_ref(i),
        scope="synthetic",
        session_id=engine.market.session.session_id,
        instrument_id=symbol,
        owner_epoch=engine.epoch,
        purpose="ENTRY",
        side=side,
        order_type="LIMIT",
        quantity=band.lot,
        limit=price,
        child_trigger=trigger,
        child_limit=stop,
        reserve_id=i,
        policy=limits.version,
        expires_at=p.valid_until,
    )
    a = engine.balance()
    if a.gross is None or not a.fresh:
        raise Veto("UNVALUED")
    lo, hi = 0, limits.quantity // band.lot
    while lo < hi:
        mid = (lo + hi + 1) // 2
        n = mid * band.lot
        budget = entry_budget(unit, n, band, engine.fees, engine.policy)
        cash = n * (price if side == "BUY" else band.upper)
        if (
            budget <= limits.per_trade
            and a.permits(engine.policy, budget)
            and a.gross + n * price <= limits.gross
            and cash + engine.fees.cost(side, cash) <= a.free
        ):
            lo = mid
        else:
            hi = mid - 1
    if not lo:
        raise Veto("NO_FUNDED_LOT")
    return unit.model_copy(update={"quantity": lo * band.lot})
