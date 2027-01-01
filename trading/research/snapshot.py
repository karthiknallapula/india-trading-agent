"""Immutable per-decision features for synthetic replay."""

from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from trading.data.storage import FrozenFeed, load_dataset, manifest_digest
from trading.domain import ReplayContext, SegmentKind
from trading.domain.common import Count, Identifier, Model, PositiveCount, Sha256, UtcTimestamp
from trading.domain.encoding import canonical_json

from .aggregation import INTERVALS, MINUTE, aggregate_as_of
from .identity import candle_key, logical_key
from .indicators import indicators

IndicatorVersion = Literal["indicators-v1"]


class FeatureSpec(Model):
    minutes: PositiveCount
    name: Literal["sma", "ema", "atr", "rsi", "volume_ratio", "vwap_proxy"]
    period: PositiveCount | None = None
    required: bool = True

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.minutes not in INTERVALS or (self.name == "vwap_proxy") != (self.period is None):
            raise ValueError("Supported interval and period required. Omit period for VWAP.")
        return self

    @property
    def key(self):
        return self.minutes, self.name, self.period or 0

    def feasible(self, segment_minutes: int) -> bool:
        """Earliest possible publication must precede the exclusive segment close."""
        bars = (self.period or 1) + int(self.name in ("rsi", "volume_ratio"))
        return bars * self.minutes < segment_minutes


class Feature(Model):
    spec: FeatureSpec
    window_end: UtcTimestamp | None
    input_count: Count
    value: Decimal | None = Field(allow_inf_nan=False, ge=0)
    reason: Literal["WARMUP", "INPUT_GAP", "ZERO_VOLUME", "ZERO_BASELINE"] | None

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.value is None) == (self.reason is None):
            raise ValueError("Provide a value or a reason")
        if self.window_end is None and (self.reason != "WARMUP" or self.input_count):
            raise ValueError("No closed window")
        return self


class InputRef(Model):
    start_at: UtcTimestamp
    available_at: UtcTimestamp
    revision: Count
    digest: Sha256
    content_key: Sha256


class Gap(Model):
    start_at: UtcTimestamp
    reason: Literal["NO_KNOWN_ROW", "INCOMPLETE", "SUSPECT"]
    revision: Count | None

    @model_validator(mode="after")
    def check(self):
        if (self.revision is None) != (self.reason == "NO_KNOWN_ROW"):
            raise ValueError("Invalid gap revision")
        return self


class Payload(Model):
    gaps: tuple[Gap, ...]
    identity_version: Literal["replay-v1"] = "replay-v1"
    context: ReplayContext
    instrument_id: Identifier
    segment_open: UtcTimestamp
    segment_close: UtcTimestamp
    as_of: UtcTimestamp
    available_at: UtcTimestamp
    expires_at: UtcTimestamp
    manifest_hash: Sha256
    config_version: Identifier
    algorithm_version: IndicatorVersion = "indicators-v1"
    features: tuple[Feature, ...]
    inputs: tuple[InputRef, ...]
    watermark: UtcTimestamp | None
    required_intervals: tuple[PositiveCount, ...]
    quality: Literal["READY", "BLOCKED"]

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        if not self.segment_open <= self.as_of < self.expires_at <= self.segment_close or (
            self.available_at != self.as_of or self.context.recorded_at != self.as_of
        ):
            raise ValueError("Invalid replay timing")
        next_tick = self.segment_open + ((self.as_of - self.segment_open) // MINUTE + 1) * MINUTE
        if self.expires_at != min(next_tick, self.segment_close):
            raise ValueError("Incorrect expiry")
        keys = [f.spec.key for f in self.features]
        required = [f for f in self.features if f.spec.required]
        if (
            not required
            or keys != sorted(set(keys))
            or self.required_intervals != tuple(sorted({f.spec.minutes for f in required}))
        ):
            raise ValueError("Invalid feature selection")
        if (self.quality == "READY") != all(f.value is not None for f in required):
            raise ValueError("Incorrect readiness")
        for f in self.features:
            width = MINUTE * f.spec.minutes
            count = (self.as_of - self.segment_open) // width
            if (
                f.window_end != (self.segment_open + count * width if count else None)
                or f.input_count > count
            ):
                raise ValueError("Incorrect window boundary")
        times = [r.start_at for r in self.inputs]
        missing = [g.start_at for g in self.gaps]
        if (
            missing != sorted(set(missing))
            or set(times).intersection(missing)
            or any(
                not self.segment_open <= t <= self.as_of - MINUTE
                or (t - self.segment_open) % MINUTE
                for t in missing
            )
        ):
            raise ValueError("Invalid gap times")
        if times != sorted(set(times)) or any(
            not (
                self.segment_open <= r.start_at
                and r.start_at + MINUTE <= r.available_at <= self.as_of
            )
            for r in self.inputs
        ):
            raise ValueError("Invalid source times")
        if self.watermark != max((r.available_at for r in self.inputs), default=None):
            raise ValueError("Incorrect watermark")
        return self

    @property
    def snapshot_key(self) -> str:
        return logical_key(
            "snapshot",
            self.context.scope_id,
            self.context.session_id,
            self.model_dump(exclude={"snapshot_id", "context", "manifest_hash", "inputs"}),
            tuple((r.start_at, r.available_at, r.revision, r.content_key) for r in self.inputs),
        )

    def digest(self) -> str:
        return sha256(
            canonical_json(
                self.model_dump(
                    mode="json",
                    exclude={"snapshot_id"},
                )
            )
        ).hexdigest()


class FeatureSnapshot(Payload):
    snapshot_id: Sha256

    @model_validator(mode="after")
    def verify(self) -> Self:
        if self.snapshot_id != self.digest():
            raise ValueError("Snapshot digest mismatch")
        return self

    @property
    def infeasible_specs(self) -> tuple[FeatureSpec, ...]:
        """Configured windows that cannot warm up before the segment closes."""
        length = (self.segment_close - self.segment_open) // MINUTE
        return tuple(f.spec for f in self.features if not f.spec.feasible(length))

    def ready_at(self, decision: datetime) -> bool:
        return (
            decision.utcoffset() is not None
            and decision.astimezone(UTC) == self.as_of
            and self.quality == "READY"
        )


def build_snapshot(
    path: Path | FrozenFeed,
    instrument_id: str,
    session_id: str,
    as_of: datetime,
    specs: tuple[FeatureSpec, ...],
    *,
    config_version: str = "v1",
) -> FeatureSnapshot:
    if as_of.utcoffset() is None:
        raise ValueError("Expected aware time")
    t = as_of.astimezone(UTC)
    ordered = sorted((FeatureSpec.model_validate(s) for s in specs), key=lambda s: s.key)
    required = tuple(sorted({s.minutes for s in ordered if s.required}))
    if not required or len({s.key for s in ordered}) != len(ordered):
        raise ValueError("Require distinct specs and at least one required feature")
    dataset, manifest = load_dataset(path)
    seg = next(
        (
            g
            for session in dataset.sessions
            if session.session_id == session_id and session.available_at <= t
            for g in session.segments
            if g.kind == SegmentKind.CONTINUOUS and g.open_at <= t < g.close_at
        ),
        None,
    )
    if seg is None:
        raise ValueError("No active continuous segment")
    intervals = tuple(sorted({s.minutes for s in ordered}))
    data = aggregate_as_of(path, instrument_id, session_id, t, intervals)
    windows = {
        n: tuple(w for w in rows if w.segment_open == seg.open_at) for n, rows in data.items()
    }
    missing = {start for rows in windows.values() for w in rows for start in w.missing}
    known = {}
    # Only gaps need the raw history to distinguish unknown from invalidated rows.
    history = (
        path.candle_history(instrument_id) if isinstance(path, FrozenFeed) else dataset.candles
    )
    for c in history if missing else ():
        if (
            c.instrument_id == instrument_id
            and c.context.session_id == session_id
            and c.start_at in missing
            and c.available_at <= t
            and c.end_at <= t
            and (c.start_at not in known or known[c.start_at].revision < c.revision)
        ):
            known[c.start_at] = c
    gaps = tuple(
        Gap(
            start_at=start,
            revision=known[start].revision if start in known else None,
            reason="NO_KNOWN_ROW"
            if start not in known
            else "INCOMPLETE"
            if not known[start].is_complete
            else "SUSPECT",
        )
        for start in sorted(missing)
    )
    candles = {
        c.start_at: c for rows in windows.values() for w in rows if w.bar for c in w.bar.inputs
    }
    refs = tuple(
        InputRef(
            start_at=start,
            revision=c.revision,
            available_at=c.available_at,
            content_key=candle_key(c),
            digest=sha256(canonical_json(c.model_dump(mode="json"))).hexdigest(),
        )
        for start, c in sorted(candles.items())
    )
    features = []
    cache = {}
    for spec in ordered:
        rows = windows[spec.minutes]
        key = spec.minutes, spec.period or 1
        if key not in cache:
            cache[key] = indicators(rows, key[1])
        reading = getattr(cache[key][-1], spec.name) if rows else None
        features.append(
            Feature(
                spec=spec,
                window_end=rows[-1].end_at if rows else None,
                input_count=sum(w.bar is not None for w in rows),
                value=reading.value if reading else None,
                reason=reading.reason if reading else "WARMUP",
            )
        )
    context = ReplayContext(
        scope_id="synthetic:m1",
        run_id=manifest.artifact_version,
        session_id=session_id,
        trace_id=sha256(
            canonical_json(
                [
                    instrument_id,
                    session_id,
                    t.isoformat(),
                    config_version,
                    [s.model_dump() for s in ordered],
                ]
            )
        ).hexdigest(),
        recorded_at=t,
    )
    payload = Payload(
        gaps=gaps,
        context=context,
        instrument_id=instrument_id,
        segment_open=seg.open_at,
        segment_close=seg.close_at,
        as_of=t,
        available_at=t,
        expires_at=min(seg.close_at, seg.open_at + ((t - seg.open_at) // MINUTE + 1) * MINUTE),
        manifest_hash=manifest_digest(path),
        config_version=config_version,
        features=tuple(features),
        inputs=refs,
        watermark=max((r.available_at for r in refs), default=None),
        required_intervals=required,
        quality="READY"
        if all(f.value is not None for f in features if f.spec.required)
        else "BLOCKED",
    )
    return FeatureSnapshot(**payload.model_dump(), snapshot_id=payload.digest())
