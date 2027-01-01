"""Typed schema and canonical serialization. No journal writes in this module."""

import json
import unicodedata
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from trading.domain.common import (
    Count,
    Identifier,
    Model,
    PositiveCount,
    Price,
    Sha256,
    UtcTimestamp,
)
from trading.execution.contracts import Side, Status
from trading.research.identity import decimal_text

from .run import h

Finite = Annotated[Decimal, Field(allow_inf_nan=False)]


class Decision(Model):
    kind: Literal["DECISION"]
    decision: Sha256
    signal: Sha256 | None
    evidence: tuple[Sha256, ...]
    action: Identifier


class Verdict(Model):
    kind: Literal["VERDICT"]
    decision: Sha256
    state: Identifier
    policy: Identifier
    reason: Identifier


class Order(Model):
    kind: Literal["INTENT", "CANCEL", "ORDER"]
    side: Side
    quantity: PositiveCount
    limit: Price
    trigger: Price | None
    reference: Identifier
    status: Status | Literal["RESERVED", "CANCEL_REQUESTED"]
    cumulative: Count
    unresolved: Count

    @model_validator(mode="after")
    def balance(self):
        if self.cumulative + self.unresolved > self.quantity:
            raise ValueError("Excess quantity")
        return self


class Fill(Model):
    kind: Literal["FILL"]
    quantity: int
    price: Price
    evidence: Sha256
    cumulative: PositiveCount

    @model_validator(mode="after")
    def size(self):
        if not self.quantity or abs(self.quantity) > self.cumulative:
            raise ValueError("Invalid fill")
        return self


class Posting(Model):
    kind: Literal["POSTING"]
    lots: tuple[tuple[Sha256, int], ...]
    cash: Finite
    collateral: Finite
    restricted: Finite
    costs: tuple[tuple[Identifier, Finite], ...]
    realized: Finite


class Commitment(Model):
    kind: Literal["RESERVE", "PROTECTION"]
    owner: Sha256
    pending: Count
    verified: Count
    unknown: Count
    amount: Finite
    residual: Count
    reason: Identifier


class Slot(Model):
    kind: Literal["SLOT"]
    start: UtcTimestamp
    cutoff: UtcTimestamp
    revision: Count | None
    quality: Identifier
    used: Count


class Mark(Model):
    kind: Literal["MARK"]
    price: Price | None
    fresh: bool
    equity: Finite | None
    high_water: Finite


BLOCKS = {
    "FEED_INTERRUPTION": ("RUN", "CLEAR"),
    "SCANNER_FAILURE": ("RUN", "RUN_END"),
    "SIGN_FLIP": ("RUN", "RUN_END"),
    "CONFLICTING_DUPLICATE": ("RUN", "RUN_END"),
    "FUNDING_DEFICIT": ("RUN", "RUN_END"),
    "LOSS_CAP": ("RUN", "SESSION_END"),
    "DRAWDOWN_CAP": ("RUN", "SESSION_END"),
    "UNKNOWN_WRITE": ("RUN", "CLEAR"),
    "CAPACITY_EXCEEDED": ("RUN", "CLEAR"),
    "STALE_MARK": ("RUN", "CLEAR"),
    "TRIGGERED_UNFILLED": ("INSTRUMENT", "SESSION_END"),
    "FILL_THROUGH_STOP": ("INSTRUMENT", "SESSION_END"),
    "EXIT_BUDGET_EXHAUSTED": ("INSTRUMENT", "SESSION_END"),
    "COVERAGE_FAILURE": ("INSTRUMENT", "SESSION_END"),
    "RMS_ACTION": ("INSTRUMENT", "SESSION_END"),
    "UNKNOWN_BAND": ("INSTRUMENT", "CLEAR"),
    "EXIT_PREFLIGHT_FAILED": ("INSTRUMENT", "CLEAR"),
    "SYSTEM_UNCERTAINTY": ("RUN", "CLEAR"),
}


class Incident(Model):
    kind: Literal["INCIDENT"]
    code: Literal[*BLOCKS]
    scope: Literal["RUN", "INSTRUMENT"]
    release: Literal["RUN_END", "SESSION_END", "CLEAR"]
    transition: Literal["OPEN", "RESOLVED"]
    evidence: tuple[Sha256, ...]
    unresolved: Count

    @model_validator(mode="after")
    def scope_rule(self):
        if BLOCKS[self.code] != (self.scope, self.release):
            raise ValueError("Block scope or release mismatch")
        return self


def recovery_only(
    *, reconcile_only: bool, same_instant: bool, cleared: bool, affected_work: bool
) -> bool:
    return reconcile_only and same_instant and cleared and not affected_work


class MissedExit(Model):
    instrument: Identifier
    start: UtcTimestamp
    quality: Identifier


class UnresolvedBand(Model):
    instrument: Identifier
    start: UtcTimestamp
    quality: Literal["UNRESOLVED_BAND"]


CAP_CONTROLS = ("LOSS_CAP", "DRAWDOWN_CAP")


class ResidualStress(Model):
    instrument: Identifier
    quantity: int
    opening_notional: Price
    mark: Price | None
    adverse_price: Price | None
    from_mark: Finite | None
    from_opening: Finite | None


class ExternalAction(Model):
    kind: Literal["RMS"]
    instrument: Identifier
    notice: UtcTimestamp
    price: Price
    survivor: Sha256 | None
    trade: Sha256 | None
    quantity: int | None
    charge: Annotated[Finite, Field(ge=0)] | None


Qualifier = Literal["QUALIFIED_RMS", "QUALIFIED_UNRESOLVED_BAND", "QUALIFIED_EXIT_DATA"]
QUALIFIERS = ("QUALIFIED_RMS", "QUALIFIED_UNRESOLVED_BAND", "QUALIFIED_EXIT_DATA")


class Final(Model):
    valuation_basis: Literal["CURRENT_MARK", "LAST_VALID_CLOSE", "NONE"]
    fee_status: Literal["FINAL", "PROVISIONAL"]
    kind: Literal["FINAL"]
    manifest: Sha256
    market_digest: Sha256
    actions_digest: Sha256
    run_id: Sha256
    result: Literal[
        "COMPLETE",
        "QUALIFIED_RMS",
        "QUALIFIED_UNRESOLVED_BAND",
        "QUALIFIED_EXIT_DATA",
        "INCOMPLETE_CRITICAL",
    ]
    controls: tuple[Literal["LOSS_CAP", "DRAWDOWN_CAP"], ...] = Field(
        default=(), exclude_if=lambda codes: not codes
    )
    qualifiers: tuple[Qualifier, ...]
    external_actions: tuple[ExternalAction, ...]
    stress_basis: Literal["MARK_TO_ADVERSE_PRICE"]
    stress_components: tuple[ResidualStress, ...]
    unresolved_bands: tuple[UnresolvedBand, ...] = Field(
        default=(), exclude_if=lambda rows: not rows
    )
    missed_exits: tuple[MissedExit, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    evidence: tuple[Sha256, ...]
    unresolved: Count
    stress: Finite | None

    @model_validator(mode="after")
    def status(self):
        if self.controls != tuple(code for code in CAP_CONTROLS if code in self.controls):
            raise ValueError("Duplicate or unordered cap controls")
        if self.qualifiers != tuple(q for q in QUALIFIERS if q in self.qualifiers):
            raise ValueError("Invalid qualifiers")
        if bool(self.external_actions) != ("QUALIFIED_RMS" in self.qualifiers):
            raise ValueError("Missing external action evidence")
        if self.result != "INCOMPLETE_CRITICAL" and self.result != (
            self.qualifiers[-1] if self.qualifiers else "COMPLETE"
        ):
            raise ValueError("Inconsistent primary result")
        if sum(abs(c.quantity) for c in self.stress_components) != self.unresolved:
            raise ValueError("Unreconciled stress exposure")
        values = [c.from_mark for c in self.stress_components]
        total = None if None in values else sum(map(Fraction, values))
        if self.stress != total:
            raise ValueError("Unreconciled stress total")
        if bool(self.unresolved_bands) != ("QUALIFIED_UNRESOLVED_BAND" in self.qualifiers):
            raise ValueError("Missing band evidence")
        keys = [(r.start, r.instrument) for r in self.unresolved_bands]
        if keys != sorted(set(keys)) or any(
            r.quality == "UNRESOLVED_BAND" or (r.start, r.instrument) in keys
            for r in self.missed_exits
        ):
            raise ValueError("Invalid band slots")
        if bool(self.missed_exits) != ("QUALIFIED_EXIT_DATA" in self.qualifiers):
            raise ValueError("Missing exit evidence")
        if self.missed_exits and self.result not in ("QUALIFIED_EXIT_DATA", "INCOMPLETE_CRITICAL"):
            raise ValueError("Unreported missed exit")
        if self.unresolved and self.result != "INCOMPLETE_CRITICAL":
            raise ValueError("Open exposure")
        return self


class Recovery(Model):
    kind: Literal["RECOVERY"]
    checkpoint: Identifier
    operation: Identifier
    watermark: UtcTimestamp | None
    result: Identifier
    links: tuple[Sha256, ...]


Payload = Annotated[
    Decision
    | Verdict
    | Order
    | Fill
    | Posting
    | Commitment
    | Slot
    | Mark
    | Incident
    | Final
    | Recovery,
    Field(discriminator="kind"),
]


class Record(
    BaseModel,
    validate_by_name=True,
    strict=True,
    frozen=True,
    extra="forbid",
    revalidate_instances="always",
):
    v: Literal[2]
    experiment: Sha256
    seq: PositiveCount
    phase: Annotated[int, Field(ge=1, le=5)]
    pass_no: Count = Field(alias="pass")
    at: UtcTimestamp
    effective_at: UtcTimestamp | None
    evaluated_at: UtcTimestamp | None
    reported_at: UtcTimestamp | None
    cause: Sha256
    source_key: Sha256 | Count
    occurrence: Count
    instrument: Identifier | None
    intent: Sha256 | None
    order: Sha256 | None
    trade: Sha256 | None
    payload: Payload

    @model_validator(mode="after")
    def check(self):
        times = [
            t
            for t in (self.effective_at, self.evaluated_at, self.reported_at, self.at)
            if t is not None
        ]
        if times != sorted(times):
            raise ValueError("Noncausal timestamps")
        if isinstance(self.payload, Final):
            final = self.payload
            run_id = h(
                "run", self.experiment, final.manifest, final.market_digest, final.actions_digest
            )
            if final.run_id != run_id or self.cause != h("final", run_id, final.evidence):
                raise ValueError("Final identity mismatch")
        if isinstance(self.payload, Order) and not (self.intent and self.instrument):
            raise ValueError("Order requires instrument and intent")
        if isinstance(self.payload, Fill) and not (self.instrument and self.order and self.trade):
            raise ValueError("Missing fill identity")
        if (
            isinstance(self.payload, Incident)
            and self.payload.scope == "INSTRUMENT"
            and not self.instrument
        ):
            raise ValueError("Missing block target")
        return self

    @property
    def event_id(self):
        tag = "recovery" if isinstance(self.payload, Recovery) else "event"
        return h(
            tag, self.experiment, self.payload.kind, self.cause, self.source_key, self.occurrence
        )

    def line(self):
        r = Record.model_validate(self)
        data = r.model_dump(by_alias=True)
        data.update(id=r.event_id, kind=r.payload.kind)
        return canonical(data)


def _normalize(value):
    if isinstance(value, Decimal):
        return decimal_text(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, (list, tuple)):
        return [_normalize(x) for x in value]
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    if value is None or type(value) in (int, bool):
        return value
    raise ValueError("Invalid wire value")


def canonical(data):
    return (
        json.dumps(
            _normalize(data),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode()


def schemas():
    """Discriminator mapping indexes per-kind payloads. Wire fields are mandatory."""
    schema = Record.model_json_schema(mode="serialization")
    schema["properties"].update(
        id=TypeAdapter(Sha256).json_schema(),
        kind={"enum": sorted(schema["properties"]["payload"]["discriminator"]["mapping"])},
    )
    schema["required"].extend(["kind", "id"])
    mapping = schema["properties"]["payload"]["discriminator"]["mapping"]
    schema["oneOf"] = [
        {
            "properties": {
                "kind": {"const": kind},
                "payload": {"$ref": ref, "properties": {"kind": {"const": kind}}},
            }
        }
        for kind, ref in sorted(mapping.items())
    ]
    return schema


def parse_line(raw: bytes) -> Record:
    """Reject noncanonical timestamps, duplicate fields, changed IDs or extra data."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected object")
    data.pop("id", None)
    data.pop("kind", None)
    record = Record.model_validate_json(json.dumps(data))
    if record.line() != raw:
        raise ValueError("Noncanonical record or wrong identity")
    return record


if __name__ == "__main__":
    print(json.dumps(schemas(), sort_keys=True, indent=2))
