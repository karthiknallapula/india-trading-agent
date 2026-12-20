"""Versioned synthetic strategy decisions. No order, sizing or broker interface."""

from collections.abc import Callable
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from trading.data.synthetic import canonical_json
from trading.domain.common import Identifier, Model, PositiveCount, Sha256, UtcTimestamp
from trading.domain.reference import Direction

from .scanner import ScanReport
from .snapshot import Feature, FeatureSnapshot, FeatureSpec


class StrategyVersion(Model):
    name: Identifier
    version: Identifier
    source_commit: Annotated[str, Field(pattern="^[0-9a-f]{40}$")]
    features: tuple[FeatureSpec, ...]
    ttl_seconds: PositiveCount
    directions: tuple[Direction, ...] = (Direction.LONG, Direction.SHORT)
    schedule: Literal["REPLAY_DECISION"] = "REPLAY_DECISION"
    mode: Literal["SYNTHETIC_ONLY"] = "SYNTHETIC_ONLY"

    @model_validator(mode="after")
    def check(self) -> Self:
        if (
            not self.features
            or not all(f.required for f in self.features)
            or len({f.key for f in self.features}) != len(self.features)
        ):
            raise ValueError("Strategy requires distinct mandatory features")
        if not self.directions or len(set(self.directions)) != len(self.directions):
            raise ValueError("Expected distinct directions")
        return self

    @property
    def digest(self) -> str:
        return sha256(canonical_json(self.model_dump(mode="json"))).hexdigest()


class StrategyState(Model):
    instrument_id: Identifier
    position: Direction | None
    state_version: Identifier


class NoSignal(Model):
    instrument_id: Identifier
    strategy_hash: Sha256
    as_of: UtcTimestamp
    reason: Identifier


Action = Literal["ENTER_LONG", "ENTER_SHORT", "EXIT_LONG", "EXIT_SHORT"]


class Candidate(Model):
    instrument_id: Identifier
    snapshot_id: Sha256
    strategy_version: StrategyVersion
    state: StrategyState
    action: Action
    created_at: UtcTimestamp
    valid_until: UtcTimestamp
    required_intervals: tuple[PositiveCount, ...]
    evidence: tuple[Feature, ...]
    explanation: Identifier
    entry: None = None
    stop: None = None
    target: None = None

    @model_validator(mode="after")
    def check(self) -> Self:
        cfg = self.strategy_version
        if self.state.instrument_id != self.instrument_id or not (
            self.created_at < self.valid_until
            and (self.valid_until - self.created_at).total_seconds() <= cfg.ttl_seconds
        ):
            raise ValueError("Invalid candidate identity or lifetime")
        if (
            tuple(f.spec for f in self.evidence) != cfg.features
            or any(
                f.value is None or f.window_end is None or f.window_end > self.created_at
                for f in self.evidence
            )
            or self.required_intervals != tuple(sorted({f.minutes for f in cfg.features}))
        ):
            raise ValueError("Invalid strategy evidence")
        side = Direction(self.action.split("_")[1])
        if self.action.startswith("EXIT"):
            if self.state.position != side:
                raise ValueError("Exit requires matching position")
        elif self.state.position is not None or side not in cfg.directions:
            raise ValueError("Invalid entry")
        return self

    @property
    def candidate_id(self) -> str:
        return sha256(canonical_json(self.model_dump(mode="json"))).hexdigest()

    def current(
        self,
        at: datetime,
        snapshot: FeatureSnapshot,
        state: StrategyState,
        strategy: StrategyVersion,
    ) -> bool:
        return (
            at.utcoffset() is not None
            and self.created_at == at < self.valid_until <= snapshot.expires_at
            and snapshot.instrument_id == self.instrument_id
            and all(feature in snapshot.features for feature in self.evidence)
            and snapshot.snapshot_id == self.snapshot_id
            and snapshot.ready_at(at)
            and state == self.state
            and strategy == self.strategy_version
        )


Rule = Callable[[tuple[Feature, ...]], Direction | None]


def rsi_fixture(features: tuple[Feature, ...]) -> Direction | None:
    """Synthetic branch-coverage rule. Exact ties or disagreement abstain."""
    if not features or any(f.spec.name != "rsi" or f.value is None for f in features):
        raise ValueError("Reference rule requires RSI")
    if all(f.value > 50 for f in features):
        return Direction.LONG
    if all(f.value < 50 for f in features):
        return Direction.SHORT
    return None


class StrategyRegistry:
    """Trusted pure rules suggest a direction. Shared checks own the action."""

    def __init__(self):
        self._rules: dict[tuple[str, str], tuple[StrategyVersion, Rule]] = {}

    def register(self, config: StrategyVersion, rule: Rule) -> None:
        config = StrategyVersion.model_validate(config)
        key = config.name, config.version
        if key in self._rules or not callable(rule):
            raise ValueError("Duplicate strategy version or invalid rule")
        self._rules[key] = (config, rule)

    def evaluate(
        self,
        report: ScanReport,
        state: StrategyState,
        at: datetime,
        *,
        held_snapshot: FeatureSnapshot | None = None,
    ) -> tuple[Candidate | NoSignal, ...]:
        if at.utcoffset() is None:
            raise ValueError("Expected aware decision time")
        report = ScanReport.model_validate(report)
        state = StrategyState.model_validate(state)
        if held_snapshot is not None:
            held_snapshot = FeatureSnapshot.model_validate(held_snapshot)
        return tuple(
            _evaluate(report, state, at, held_snapshot, *self._rules[k])
            for k in sorted(self._rules)
        )


def _evaluate(report, state, at, held_snapshot, cfg, rule):
    key = state.instrument_id

    def skip(reason):
        return NoSignal(instrument_id=key, strategy_hash=cfg.digest, as_of=at, reason=reason)

    if report.as_of != at:
        return skip("STALE_SCAN")
    matches = [r for r in report.rows if r.instrument_id == key]
    if len(matches) != 1 or key not in report.watchlist or not matches[0].watched:
        return skip("NOT_WATCHED")
    row = matches[0]
    if key in report.pending:
        return skip("PENDING")
    held = state.position is not None
    if held != (key in report.held) or held != row.monitor_only:
        return skip("POSITION_MISMATCH")
    snapshot = held_snapshot if held else row.snapshot
    if snapshot is None:
        return skip("NO_SNAPSHOT")
    if (
        snapshot.instrument_id != key
        or snapshot.context.session_id != report.session_id
        or snapshot.manifest_hash != report.manifest_hash
        or snapshot.config_version != report.config.version
        or tuple(f.spec for f in snapshot.features)
        != tuple(sorted(report.config.specs, key=lambda f: f.key))
    ):
        return skip("SOURCE_MISMATCH")
    if not snapshot.ready_at(at):
        return skip("SNAPSHOT_UNAVAILABLE")
    available = {f.spec: f for f in snapshot.features}
    if any(spec not in available for spec in cfg.features):
        return skip("MISSING_FEATURE")
    evidence = tuple(available[s] for s in cfg.features)
    direction = rule(evidence)
    if direction is None:
        return skip("NO_CONSENSUS")
    if not isinstance(direction, Direction):
        raise ValueError("Invalid plugin output")
    if held:
        if direction == state.position:
            return skip("HOLD_POSITION")
        action = f"EXIT_{state.position.value}"
    else:
        if direction not in cfg.directions or direction not in row.candidates or row.rank is None:
            return skip("DIRECTION_BLOCKED")
        action = f"ENTER_{direction.value}"
    return Candidate(
        instrument_id=key,
        snapshot_id=snapshot.snapshot_id,
        strategy_version=cfg,
        state=state,
        action=action,
        created_at=at,
        valid_until=min(snapshot.expires_at, at + timedelta(seconds=min(cfg.ttl_seconds, 60))),
        required_intervals=tuple(sorted({s.minutes for s in cfg.features})),
        evidence=evidence,
        explanation="OPPOSITE_DIRECTION" if held else "RULE_DIRECTION",
    )
