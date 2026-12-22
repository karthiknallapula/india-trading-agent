"""One immutable activation view, with serial safety and reservation callbacks."""

from collections.abc import Callable

from trading.domain.common import Identifier, Model, PositiveCount, UtcTimestamp
from trading.research.scanner import ScanReport
from trading.research.snapshot import FeatureSnapshot
from trading.research.strategy import Candidate, StrategyState, StrategyVersion
from trading.research.timing import Activation

from .clock import Clock


class EntryCheck(Model):
    candidate: Candidate
    original: FeatureSnapshot
    state: StrategyState
    state_as_of: UtcTimestamp


class Batch(Model):
    report: ScanReport
    strategy: StrategyVersion
    at: UtcTimestamp
    entries: tuple[EntryCheck, ...]

    def check(
        self,
        clock: Clock,
        *,
        halted: Callable[[str], bool],
        reserve: Callable[[Candidate], str | None],
    ):
        """reserve must check live limits and reserve atomically or return a veto."""
        batch = Batch.model_validate(self)
        ranks = {r.instrument_id: r.rank for r in batch.report.rows if r.rank}
        ids = [e.candidate.instrument_id for e in batch.entries]
        if len(ids) != len(set(ids)) or any(
            not e.candidate.action.startswith("ENTER_") for e in batch.entries
        ):
            raise ValueError("Expected distinct entries")
        results = []
        for e in sorted(
            batch.entries,
            key=lambda e: (
                ranks.get(e.candidate.instrument_id, len(ranks) + 1),
                e.candidate.instrument_id,
            ),
        ):
            c = e.candidate
            verdict = clock.authorize(
                c,
                e.original,
                at=batch.at,
                state_as_of=e.state_as_of,
                state=e.state,
                strategy=batch.strategy,
                report=batch.report,
            )
            if verdict.allowed:
                reason = "HALTED" if halted(c.instrument_id) else reserve(c)
                if reason is not None:
                    if reason == "AUTHORIZED":
                        raise ValueError("Use None for successful reservation")
                    verdict = Activation(
                        decision_key=c.decision_key, checked_at=batch.at, reason=reason
                    )
            results.append(verdict)
        return tuple(results)


class MonitorPlan(Model):
    instruments: tuple[Identifier, ...]
    capacity: PositiveCount

    @property
    def reason(self):
        return "SCAN_SKIPPED_CAPACITY" if len(self.instruments) > self.capacity else None


def monitors(capacity, *groups):
    return MonitorPlan(capacity=capacity, instruments=tuple(sorted(set().union(*groups))))
