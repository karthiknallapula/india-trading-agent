"""Immutable execution messages. Only a later gateway can dispatch approved intents."""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Annotated, Literal, Protocol

from pydantic import Field, model_validator

from trading.domain.common import (
    Count,
    Identifier,
    Model,
    PositiveCount,
    Price,
    Sha256,
    UtcTimestamp,
)

Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Side = Literal["BUY", "SELL"]
Purpose = Literal["ENTRY", "PROTECT", "REDUCE"]
Status = Literal[
    "ACCEPTED",
    "WORKING",
    "TRIGGER_PENDING",
    "TRIGGERED_UNFILLED",
    "PARTIAL",
    "FILLED",
    "CANCEL_PENDING",
    "CANCELLED",
    "EXPIRED",
    "REJECTED",
    "UNKNOWN",
]
Outcome = Literal[
    "OK",
    "INVALID",
    "THROTTLED",
    "UNAVAILABLE",
    "AUTH_REQUIRED",
    "UNSUPPORTED",
    "UNKNOWN_SIDE_EFFECT",
]
Reference = Annotated[str, Field(pattern="^S[A-F0-9]{23}$")]


class Capabilities(Model):
    submit: bool = False
    cancel: bool = False
    reconcile: bool = False
    lookup: bool = False
    epoch_fence: bool = False
    stop_limit: bool = False
    partial_fills: bool = False
    short: bool = False
    max_reference_length: Count = 0


class Proposal(Model):
    proposal_id: Sha256
    decision_key: Sha256
    snapshot_key: Sha256
    instrument_id: Identifier
    action: Literal["OPEN_LONG", "OPEN_SHORT", "CLOSE_LONG", "CLOSE_SHORT"]
    as_of: UtcTimestamp
    valid_until: UtcTimestamp
    policy: Identifier

    @model_validator(mode="after")
    def lifetime(self):
        if self.as_of >= self.valid_until:
            raise ValueError("Expired proposal")
        return self


class RiskVerdict(Model):
    proposal_id: Sha256
    at: UtcTimestamp
    watermark: UtcTimestamp
    state_version: Identifier
    policy: Identifier
    allowed: bool
    reason: Identifier
    quantity: Count
    reserve: Amount

    @model_validator(mode="after")
    def check(self):
        if (
            self.watermark > self.at
            or self.allowed != (self.quantity > 0)
            or (not self.allowed and self.reserve)
        ):
            raise ValueError("Inconsistent verdict")
        return self


class Write(Model):
    intent_id: Sha256
    client_ref: Reference
    scope: Identifier
    session_id: Identifier
    instrument_id: Identifier
    owner_epoch: PositiveCount

    @model_validator(mode="after")
    def reference(self):
        if self.client_ref != "S" + self.intent_id[:23].upper():
            raise ValueError("Reference mismatch")
        return self


class AuthorizedOrder(Write):
    exchange: Literal["NSE"] = "NSE"
    segment: Literal["CASH"] = "CASH"
    product: Literal["INTRADAY"] = "INTRADAY"
    validity: Literal["DAY"] = "DAY"
    purpose: Purpose
    side: Side
    order_type: Literal["LIMIT", "STOP_LIMIT"]
    quantity: PositiveCount
    limit: Price
    trigger: Price | None = None
    child_trigger: Price | None = None
    child_limit: Price | None = None
    reserve_id: Sha256
    policy: Identifier
    expires_at: UtcTimestamp

    @model_validator(mode="after")
    def levels(self):
        child = self.purpose == "PROTECT"
        if child != (self.order_type == "STOP_LIMIT") or child != (self.trigger is not None):
            raise ValueError("Protective stop-limit required")
        if child and (
            self.limit > self.trigger if self.side == "SELL" else self.limit < self.trigger
        ):
            raise ValueError("Inverted stop")
        if self.purpose == "ENTRY":
            t, child_price = self.child_trigger, self.child_limit
            if (
                t is None
                or child_price is None
                or not (
                    child_price <= t < self.limit
                    if self.side == "BUY"
                    else child_price >= t > self.limit
                )
            ):
                raise ValueError("Invalid frozen protection")
        elif self.child_trigger is not None or self.child_limit is not None:
            raise ValueError("Only entries carry child prices")
        return self


class CancelRequest(Write):
    target_intent: Sha256
    reason: Identifier


class BrokerEvent(Model):
    order_id: Sha256
    client_ref: Reference
    event_id: Sha256
    instrument_id: Identifier
    status: Status
    effective_at: UtcTimestamp
    reported_at: UtcTimestamp
    cumulative: Count
    trade_id: Sha256 | None = None
    fill_qty: Count = 0
    fill_price: Price | None = None

    @model_validator(mode="after")
    def check(self):
        if (
            self.reported_at < self.effective_at
            or self.fill_qty > self.cumulative
            or (
                bool(self.fill_qty) != (self.trade_id is not None)
                or bool(self.fill_qty) != (self.fill_price is not None)
            )
        ):
            raise ValueError("Invalid broker event")
        return self


class SubmissionResult(Model):
    outcome: Outcome
    observed_at: UtcTimestamp
    order_id: Sha256 | None = None
    retry_after_us: Count | None = None


class BrokerSnapshot(Model):
    outcome: Outcome
    registered_epoch: PositiveCount | None
    settled_through: UtcTimestamp
    observed_at: UtcTimestamp
    complete: bool
    cursor: Count
    events: tuple[BrokerEvent, ...]
    # Full accepted-reference index including orders still awaiting WORKING.
    accepted_refs: tuple[Reference, ...]
    fenced_at: UtcTimestamp | None

    @model_validator(mode="after")
    def check(self):
        if (
            self.settled_through > self.observed_at
            or (self.fenced_at is not None and self.fenced_at > self.observed_at)
            or (
                self.complete and not {e.client_ref for e in self.events} <= set(self.accepted_refs)
            )
            or (self.complete and self.outcome != "OK")
            or any(e.reported_at > self.observed_at for e in self.events)
        ):
            raise ValueError("Invalid reconciliation snapshot")
        return self


class LookupResult(Model):
    status: Literal["FOUND", "ABSENT_FENCED", "ABSENT_UNPROVEN", "UNKNOWN"]
    client_ref: Reference
    order_id: Sha256 | None = None
    prior_epoch: PositiveCount
    snapshot: BrokerSnapshot | None = None

    @model_validator(mode="after")
    def proof(self):
        if (self.status == "FOUND") != (self.order_id is not None):
            raise ValueError("Lookup identity mismatch")
        if self.status == "ABSENT_FENCED":
            s = self.snapshot
            if (
                not s
                or not s.complete
                or not s.registered_epoch
                or s.registered_epoch <= self.prior_epoch
                or s.fenced_at is None
                or self.client_ref in s.accepted_refs
                or any(e.client_ref == self.client_ref for e in s.events)
            ):
                raise ValueError("Missing authoritative epoch fence")
        return self

    def recovery(self, purpose: Literal["ENTRY", "PROTECT", "REDUCE", "CANCEL"]):
        LookupResult.model_validate(self)
        if self.status == "FOUND":
            return "RECONCILE"
        if self.status != "ABSENT_FENCED":
            return "HOLD_UNKNOWN"
        if purpose == "ENTRY":
            return "CLOSE_NOT_ACCEPTED"
        if purpose in ("PROTECT", "REDUCE", "CANCEL"):
            return "REVALIDATE_RESIDUAL"
        raise ValueError("Unknown purpose")


class ExecutionPort(Protocol):
    """Owner epoch bound at construction. No automatic write retries."""

    async def capabilities(self) -> Capabilities: ...
    async def reconcile(self, cursor: int | None = None) -> BrokerSnapshot: ...
    async def lookup(self, client_ref: str, broker_order_id: str | None = None) -> LookupResult: ...
    async def submit(self, order: AuthorizedOrder) -> SubmissionResult: ...
    async def cancel(self, order: CancelRequest) -> SubmissionResult: ...
    def events(self) -> AsyncIterator[BrokerEvent]: ...
