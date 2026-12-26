"""Virtual work order, synthetic deadlines and full-bar eligibility."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field, model_validator

from trading.domain.common import Count, Identifier, Model, Sha256, UtcTimestamp
from trading.domain.reference import MarketSession, SegmentKind
from trading.research.timing import ReplayClock

MIN = timedelta(minutes=1)
Delay = Annotated[int, Field(ge=0, le=86_400_000_000)]


class Lifecycle(Model):
    accepted: UtcTimestamp
    ack: UtcTimestamp
    working: UtcTimestamp
    verified: UtcTimestamp
    overdue_after: UtcTimestamp

    def coverage(self, at: datetime, *, working_observed: bool):
        if working_observed and at >= self.verified:
            return "VERIFIED"
        return "OVERDUE" if at > self.overdue_after else "PENDING"


class Clock(ReplayClock):
    latency_us: Delay = 1_000_000
    allowance_us: Delay = 2_000_000
    order_us: Delay = 1_000_000
    cancel_us: Delay = 1_000_000
    max_delivery_us: Delay = 60_000_000

    def lifecycle(self, submit: datetime, delay_us: int = 0) -> Lifecycle:
        if (
            type(delay_us) is not int
            or not 0 <= delay_us <= self.max_delivery_us
            or submit.utcoffset() is None
        ):
            raise ValueError("Invalid delivery or time")
        submit = submit.astimezone(UTC)
        delay = timedelta(microseconds=delay_us)
        w = submit + timedelta(microseconds=self.order_us)
        return Lifecycle(
            accepted=submit,
            ack=submit + delay,
            working=w,
            verified=w + delay,
            overdue_after=w + timedelta(microseconds=self.max_delivery_us),
        )

    def cancel_effective(self, request: datetime):
        if request.utcoffset() is None:
            raise ValueError("Naive cancel")
        return request.astimezone(UTC) + timedelta(microseconds=self.cancel_us)

    def cutoff(self, end: datetime):
        if end.utcoffset() is None:
            raise ValueError("Naive bar")
        return end.astimezone(UTC) + timedelta(microseconds=self.allowance_us)

    def schedule(self, session: MarketSession):
        for g in session.segments:
            if g.kind == SegmentKind.CONTINUOUS:
                yield from self.decisions(g.open_at, g.close_at)

    def validate_activation_window(self, session: MarketSession, ttl_seconds: int):
        """Reject impossible clocks while allowing individual ticks to expire."""
        if self.latency_us >= min(ttl_seconds, self.cadence_seconds) * 1_000_000:
            raise ValueError("Activation latency must be shorter than strategy TTL and cadence")
        latency = timedelta(microseconds=self.latency_us)
        scheduled = False
        for segment in session.segments:
            if segment.kind != SegmentKind.CONTINUOUS:
                continue
            for tick in self.decisions(segment.open_at, segment.close_at):
                scheduled = True
                expiry = tick + MIN - (tick - segment.open_at) % MIN
                if tick + latency < min(expiry, segment.close_at):
                    return
        if scheduled:
            raise ValueError("Activation latency exhausts every snapshot window")

    def deadlines(self, session: MarketSession):
        close = final_close(session)
        return close - 15 * MIN, close - 10 * MIN, close - 2 * MIN

    def entry_enabled(self, session: MarketSession) -> bool:
        first = next(self.schedule(session), None)
        return first is not None and first < self.deadlines(session)[0]

    def accepts(self, session: MarketSession, at: datetime, purpose: str):
        segments = [g for g in session.segments if g.kind == SegmentKind.CONTINUOUS]
        if not segments or not segments[0].open_at <= at < segments[-1].close_at:
            return False
        if purpose in ("CANCEL", "REDUCE", "PROTECT"):
            return True
        return (
            purpose == "ENTRY"
            and self.entry_enabled(session)
            and at < self.deadlines(session)[0]
            and any(g.open_at <= at < g.close_at for g in segments)
        )


def final_close(session: MarketSession):
    return max(g.close_at for g in session.segments if g.kind == SegmentKind.CONTINUOUS)


def first_bar(
    session: MarketSession,
    working: datetime,
    *,
    cancel: datetime | None = None,
    trigger_end: datetime | None = None,
):
    if any(t is not None and t.utcoffset() is None for t in (working, cancel, trigger_end)):
        raise ValueError("Naive time")
    lower = max(working, trigger_end or working).astimezone(UTC)
    for g in session.segments:
        if g.kind != SegmentKind.CONTINUOUS:
            continue
        n, r = divmod(max(lower, g.open_at) - g.open_at, MIN)
        start = g.open_at + (n + bool(r)) * MIN
        if start + MIN <= g.close_at and (cancel is None or start + MIN <= cancel):
            return start
    return None


class Work(Model):
    at: UtcTimestamp
    pass_no: Count = 0
    phase: Annotated[int, Field(ge=1, le=5)]
    substep: Count
    priority: Annotated[int, Field(ge=0, le=4)]
    source: Literal["calendar", "market", "venue", "control", "engine"]
    fact: Sha256 | None = None
    economic_seq: Count | None = None
    instrument: Identifier
    cause: Sha256
    occurrence: Count = 0

    @model_validator(mode="after")
    def key_type(self):
        external = self.source in ("calendar", "market")
        if external != (self.fact is not None) or external == (self.economic_seq is not None):
            raise ValueError("Wrong source key")
        return self

    @property
    def key(self):
        rank = ("calendar", "market", "venue", "control", "engine").index(self.source)
        return (
            self.at,
            self.pass_no,
            self.phase,
            self.substep,
            self.priority,
            rank,
            self.fact if self.fact is not None else self.economic_seq,
            self.instrument,
            self.cause,
            self.occurrence,
        )


def ordered(items):
    result = sorted((Work.model_validate(i) for i in items), key=lambda x: x.key)
    if len({i.key for i in result}) != len(result):
        raise ValueError("Unresolved tie")
    return tuple(result)


class VirtualClock:
    """Monotone offline work queue. Persist cursor and pending work in Step 3.2."""

    def __init__(self, *, max_passes=64):
        if type(max_passes) is not int or max_passes < 1:
            raise ValueError("Pass limit")
        self.max_passes = max_passes
        self.current = None
        self._pending = {}

    def push(self, item: Work):
        item = Work.model_validate(item)
        if item.pass_no >= self.max_passes:
            raise ValueError("Pass limit exceeded")
        if item.key in self._pending or (self.current and item.key <= self.current.key):
            raise ValueError("Duplicate or past work")
        self._pending[item.key] = item

    def respond(self, item: Work):
        if not self.current or item.at < self.current.at:
            raise ValueError("Invalid response time")
        fields = item.model_dump()
        fields.update(
            phase=2, pass_no=self.current.pass_no + 1 if item.at == self.current.at else 0
        )
        self.push(Work.model_validate(fields))

    def pop(self):
        if not self._pending:
            return None
        self.current = self._pending.pop(min(self._pending))
        return self.current
