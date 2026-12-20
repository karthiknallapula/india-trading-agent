"""Shared immutable, versioned types for offline research."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

Identifier = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
NonEmpty = Annotated[str, StringConstraints(min_length=1, max_length=2048, strip_whitespace=True)]
Count = Annotated[int, Field(ge=0)]
PositiveCount = Annotated[int, Field(gt=0)]


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return value.astimezone(UTC)


UtcTimestamp = Annotated[AwareDatetime, AfterValidator(_utc)]


def _decimal_price(value: object) -> Decimal:
    # Decimal strings are the JSON wire format. Never coerce binary floats.
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, str) and value and value == value.strip():
        try:
            amount = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("Invalid decimal price") from exc
    else:
        raise ValueError("Price must be Decimal or an exact decimal string")
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Price must be finite and positive")
    return amount


Price = Annotated[Decimal, BeforeValidator(_decimal_price)]


class Model(BaseModel):
    """No undeclared fields, no mutable collections, no implicit scalar coercion."""

    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        validate_default=True,
        revalidate_instances="always",
    )
    schema_version: Literal[1] = 1


class SourceKind(StrEnum):
    SYNTHETIC = "SYNTHETIC"
    PUBLIC_REFERENCE = "PUBLIC_REFERENCE"


class Provenance(Model):
    source_id: Identifier
    source_kind: SourceKind
    artifact_id: Identifier
    sha256: Sha256


class ReplayContext(Model):
    """M1 records have no paper/live execution context."""

    mode: Literal["REPLAY"] = "REPLAY"
    scope_id: Identifier
    run_id: Identifier
    session_id: Identifier
    trace_id: Identifier
    recorded_at: UtcTimestamp

    def model_post_init(self, __context: object) -> None:
        if not self.scope_id.startswith("synthetic:"):
            raise ValueError("M1 requires a synthetic scope_id")
