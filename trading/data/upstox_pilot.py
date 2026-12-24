"""Upstox-shaped fixtures only. No credentials, network transport or order operations."""

import re
from collections import deque
from datetime import timedelta
from typing import Literal, Self

from pydantic import Field, model_validator

from trading.domain import Candle, Provenance, QualityFlag, ReplayContext
from trading.domain.common import Identifier, Model, PositiveCount, Price, UtcTimestamp

from .pilot import EPOCH, MINUTE, Observation

# Symbolic operations only. There is deliberately no URL or arbitrary parameter input.
BATCH_LIMITS = {"full_quote": 500, "minute_history": 1, "minute_intraday": 1}
LIMITS = ((1000, 50), (60_000, 500), (1_800_000, 2000))


class ReadBudget:
    """Single owner per simulated user. Reserve again on each retry."""

    def __init__(self):
        self._last = -1
        self._times: deque[int] = deque()

    def reserve(self, method: str, operation: str, keys: int, now_ms: int) -> bool:
        if (
            type(method) is not str
            or method != "GET"
            or type(operation) is not str
            or operation not in BATCH_LIMITS
        ):
            raise ValueError("Outside pilot read scope")
        if type(keys) is not int or not 1 <= keys <= BATCH_LIMITS[operation]:
            raise ValueError("Invalid instrument count")
        if type(now_ms) is not int or now_ms < 0 or now_ms < self._last:
            raise ValueError("Expected nondecreasing monotonic milliseconds")
        self._last = now_ms
        while self._times and self._times[0] <= now_ms - LIMITS[-1][0]:
            self._times.popleft()
        for duration, limit in LIMITS:
            if len(self._times) >= limit and self._times[-limit] > now_ms - duration:
                return False
        self._times.append(now_ms)
        return True


class Socket(Model):
    ltpc: tuple[Identifier, ...] = ()
    full: tuple[Identifier, ...] = ()


class Subscriptions(Model):
    """Entire target state across a user's standard connections, including pending keys."""

    sockets: tuple[Socket, ...] = Field(max_length=2)

    @model_validator(mode="after")
    def check_capacity(self) -> Self:
        seen = set()
        ltpc = full = 0
        for socket in self.sockets:
            ltpc += len(socket.ltpc)
            full += len(socket.full)
            for key in socket.ltpc + socket.full:
                if not re.fullmatch(r"syn:[A-Z0-9._-]+", key) or key in seen:
                    raise ValueError("Expected unique synthetic subscriptions")
                seen.add(key)
        ltpc_cap, full_cap = (2000, 1500) if ltpc and full else (5000, 2000)
        if ltpc > ltpc_cap or full > full_cap:
            raise ValueError("User subscription limit exceeded")
        return self


class Minute(Model):
    """Synthetic projection of one Full feed OHLC entry. Always provisional."""

    instrument_id: Identifier
    interval: Literal["I1"]
    ts: str = Field(pattern=r"^[0-9]{13}$")
    vol: str = Field(pattern=r"^[1-9][0-9]{0,17}$")
    open: Price
    high: Price
    low: Price
    close: Price
    received_at: UtcTimestamp

    @model_validator(mode="after")
    def validate_update(self) -> Self:
        if not re.fullmatch(r"syn:[A-Z0-9._-]+", self.instrument_id):
            raise ValueError("Expected synthetic instrument")
        if int(self.ts) % 60_000 or self.start > self.received_at:
            raise ValueError("Expected an aligned start label observed after the start")
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("Invalid provisional prices")
        return self

    @property
    def start(self):
        return EPOCH + timedelta(milliseconds=int(self.ts))


class Confirmation(Model):
    """Independent closed intraday candle fixture, with explicit timezone and receipt."""

    instrument_id: Identifier
    start: UtcTimestamp
    received_at: UtcTimestamp
    open: Price
    high: Price
    low: Price
    close: Price
    volume: PositiveCount


def reconcile(
    update: Minute,
    confirmation: Confirmation,
    *,
    context: ReplayContext,
    provenance: Provenance,
    available_at: UtcTimestamp,
    uncertainty_ms: int,
    revision: int = 0,
) -> Observation:
    """A stream update alone never becomes a completed bar. Pass output through pilot.assess."""
    u = Minute.model_validate(update)
    proof = Confirmation.model_validate(confirmation)
    if (u.instrument_id, u.start, u.open, u.high, u.low, u.close, int(u.vol)) != (
        proof.instrument_id,
        proof.start,
        proof.open,
        proof.high,
        proof.low,
        proof.close,
        proof.volume,
    ):
        raise ValueError("Unreconciled minute")
    if proof.received_at < u.start + MINUTE or proof.received_at < u.received_at:
        raise ValueError("Confirmation predates close or latest update")
    candle = Candle(
        context=context,
        provenance=provenance,
        instrument_id=u.instrument_id,
        start_at=u.start,
        end_at=u.start + MINUTE,
        interval_sec=60,
        open=u.open,
        high=u.high,
        low=u.low,
        close=u.close,
        volume=int(u.vol),
        is_complete=True,
        available_at=available_at,
        revision=revision,
        quality_flags=(QualityFlag.CORRECTED,) if revision else (),
    )
    return Observation(
        candle=candle,
        label="start",
        unit="ms",
        epoch=int(u.ts),
        received_at=proof.received_at,
        uncertainty_ms=uncertainty_ms,
        volume_kind="interval_shares",
    )
