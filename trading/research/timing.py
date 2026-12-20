"""Decision clock and point-in-time authorization for offline replay only."""

from datetime import UTC, datetime, timedelta

from pydantic import Field, model_validator

from trading.domain.common import Count, Identifier, Model, PositiveCount, Sha256, UtcTimestamp
from trading.domain.reference import Direction

from .aggregation import MINUTE
from .scanner import ScanReport
from .snapshot import FeatureSnapshot
from .strategy import Candidate, StrategyState, StrategyVersion


class Activation(Model):
    decision_key: Sha256
    checked_at: UtcTimestamp
    reason: Identifier
    first_bar_start: UtcTimestamp | None = None

    @property
    def allowed(self) -> bool:
        return self.reason == "AUTHORIZED"


class ReplayClock(Model):
    """Freeze one clock per replay. Lag is a schedule offset, not data availability."""

    cadence_seconds: PositiveCount = Field(default=60, le=86400)
    lag_us: Count = 2_000_000
    latency_us: Count = Field(le=86_400_000_000)

    @model_validator(mode="after")
    def check(self):
        if self.lag_us >= self.cadence_seconds * 1_000_000:
            raise ValueError("Lag must be shorter than cadence")
        return self

    @property
    def cadence(self):
        return timedelta(seconds=self.cadence_seconds)

    def decisions(self, start: datetime, close: datetime):
        """Continuous segment only, excluding the opening instant and close."""
        if start.utcoffset() is None or close.utcoffset() is None or start >= close:
            raise ValueError("Invalid segment")
        tick = start.astimezone(UTC) + self.cadence + timedelta(microseconds=self.lag_us)
        while tick < close:
            yield tick
            tick += self.cadence

    def deadline(self, candidate: Candidate) -> datetime:
        return min(candidate.valid_until, candidate.created_at + self.cadence)

    def authorize(
        self,
        candidate: Candidate,
        original: FeatureSnapshot,
        *,
        at: datetime,
        state_as_of: datetime,
        state: StrategyState,
        strategy: StrategyVersion,
        report: ScanReport,
        held_snapshot: FeatureSnapshot | None = None,
    ) -> Activation:
        """Use the authoritative post-event scan and portfolio at the activation instant."""
        if at.utcoffset() is None:
            raise ValueError("Expected aware activation time")
        at = at.astimezone(UTC)
        c = Candidate.model_validate(candidate)
        original = FeatureSnapshot.model_validate(original)

        def block(reason):
            return Activation(decision_key=c.decision_key, checked_at=at, reason=reason)

        t = c.created_at
        elapsed = t - original.segment_open - timedelta(microseconds=self.lag_us)
        if elapsed < self.cadence or elapsed % self.cadence:
            return block("OFF_SCHEDULE")
        if not c.current(t, original, c.state, c.strategy_version):
            return block("INVALID_EVIDENCE")
        if at >= self.deadline(c):
            return block("EXPIRED")
        if at < t + timedelta(microseconds=self.latency_us):
            return block("TOO_EARLY")
        report = ScanReport.model_validate(report)
        if state_as_of != at or report.as_of != at:
            return block("STALE_CONTEXT")
        if StrategyState.model_validate(state) != c.state:
            return block("STATE_CHANGED")
        if StrategyVersion.model_validate(strategy) != c.strategy_version:
            return block("STRATEGY_CHANGED")
        key = c.instrument_id
        held = c.state.position is not None
        rows = [r for r in report.rows if r.instrument_id == key]
        if len(rows) != 1 or key in report.pending or held != (key in report.held):
            return block("MONITOR_CHANGED")
        row = rows[0]
        if not row.watched or key not in report.watchlist or row.monitor_only != held:
            return block("WATCH_CHANGED")
        if not held and (
            Direction(c.action.split("_")[1]) not in row.candidates or row.rank is None
        ):
            return block("ENTRY_BLOCKED")
        if report.session_id != c.session_id or report.screen_key != c.screen_key:
            return block("SCREEN_CHANGED")
        fresh = held_snapshot if held else row.snapshot
        if fresh is None:
            return block("NO_SNAPSHOT")
        fresh = FeatureSnapshot.model_validate(fresh)
        if (
            not fresh.ready_at(at)
            or fresh.manifest_hash != report.manifest_hash
            or fresh.instrument_id != key
            or fresh.context.scope_id != c.scope_id
            or fresh.context.session_id != c.session_id
            or fresh.segment_open != original.segment_open
            or fresh.segment_close != original.segment_close
            or fresh.config_version != original.config_version
            or fresh.algorithm_version != c.algorithm_version
            or fresh.gaps != original.gaps
            or fresh.inputs != original.inputs
            or fresh.features != original.features
        ):
            return block("EVIDENCE_CHANGED")
        count, remainder = divmod(at - original.segment_open, MINUTE)
        first = original.segment_open + (count + bool(remainder)) * MINUTE
        if first + MINUTE > original.segment_close:
            return block("NO_FULL_BAR")
        return Activation(
            decision_key=c.decision_key, checked_at=at, reason="AUTHORIZED", first_bar_start=first
        )
