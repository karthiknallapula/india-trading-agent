"""One scripted research-feed interruption in a synthetic paired session."""

from pydantic import model_validator

from trading.domain.common import Model, UtcTimestamp
from trading.research.snapshot import build_snapshot

from .clock import MIN, Clock

HOLD = "FEED_INTERRUPTION"


class FeedInterruption(Model):
    disconnected_at: UtcTimestamp
    reconnected_at: UtcTimestamp | None = None
    resume_at: UtcTimestamp | None = None

    @model_validator(mode="after")
    def ordered(self):
        if self.reconnected_at is not None and self.reconnected_at <= self.disconnected_at:
            raise ValueError("Reconnect must follow disconnect")
        if self.resume_at is not None and (
            self.reconnected_at is None or self.resume_at <= self.reconnected_at
        ):
            raise ValueError("Resume request must follow reconnect")
        return self

    def times(self):
        return tuple(
            t for t in (self.disconnected_at, self.reconnected_at, self.resume_at) if t is not None
        )

    def validate_session(self, session, clock):
        # This rehearsal uses one continuous segment and the default minute decision clock.
        if len(session.segments) != 1 or clock != Clock():
            raise ValueError("Expected paired session timing")
        for at in self.times():
            if not session.open_at <= at < session.close_at:
                raise ValueError("Feed event outside session")
        if self.resume_at is not None and self.resume_at not in clock.schedule(session):
            raise ValueError("Request resume at a decision tick")

    def recovery_check(self, driver):
        """One explicit request, after reconciliation. A failed request stays latched."""
        j = driver.j
        if self.reconnected_at is None or j.now != self.resume_at:
            raise ValueError("Unscheduled recovery")
        j.reconcile()
        if (
            j.db.execute("SELECT 1 FROM blocks WHERE code!=?", (HOLD,)).fetchone()
            or any(j.position(symbol) for symbol in driver.symbols)
            or any(j.orders())
        ):
            return "FEED_UNRECONCILED"
        if not driver.clock.accepts(driver.session, j.now, "ENTRY"):
            return "FEED_ENTRY_CLOSED"
        # RSI(2) needs three completed closes. Exclude any minute spanning reconnect.
        end = j.now.replace(second=0, microsecond=0)
        if end - 3 * MIN < self.reconnected_at:
            return "FEED_WARMUP"
        if not driver.symbols:
            return "FEED_HEALTH_UNAVAILABLE"
        try:
            for symbol in driver.symbols:
                snapshot = build_snapshot(
                    driver.feed,
                    symbol,
                    driver.session.session_id,
                    j.now,
                    driver.spec.screen.specs,
                    config_version=driver.spec.screen.version,
                )
                if snapshot.gaps or not snapshot.ready_at(j.now):
                    return "FEED_INPUT_GAP"
        except Exception:
            # A failed read must leave entries disabled while venue supervision continues.
            return "FEED_HEALTH_UNAVAILABLE"
        return "FEED_RESUMED"
