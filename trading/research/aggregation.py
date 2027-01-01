"""Session-aligned, point-in-time bars for offline indicator research."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from trading.data.storage import FrozenFeed, load_dataset, query_as_of
from trading.data.validation import instruments_as_of
from trading.domain import Candle, MarketSession, SegmentKind
from trading.domain.reference import InstrumentStatus

MINUTE = timedelta(minutes=1)
INTERVALS = (1, 5, 15, 30)


@dataclass(frozen=True, slots=True)
class Bar:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    available_at: datetime
    inputs: tuple[Candle, ...]


@dataclass(frozen=True, slots=True)
class Window:
    instrument_id: str
    session_id: str
    segment_open: datetime
    minutes: int
    start_at: datetime
    end_at: datetime
    bar: Bar | None
    missing: tuple[datetime, ...]

    @property
    def status(self) -> str:
        return "READY" if self.bar is not None else "INPUT_GAP"


def _windows(
    session: MarketSession,
    instrument_id: str,
    as_of: datetime,
    minutes: int,
    rows: dict[datetime, Candle],
) -> tuple[Window, ...]:
    """Rows are verified, revision-selected minutes for this instrument and session."""
    result = []
    width = minutes * MINUTE
    for segment in session.segments:
        if segment.kind != SegmentKind.CONTINUOUS:
            continue
        start = segment.open_at
        while start + width <= min(segment.close_at, as_of):
            slots = tuple(start + i * MINUTE for i in range(minutes))
            missing = tuple(t for t in slots if t not in rows)
            bar = None
            if not missing:
                inputs = tuple(rows[t] for t in slots)
                bar = Bar(
                    inputs[0].open,
                    max(c.high for c in inputs),
                    min(c.low for c in inputs),
                    inputs[-1].close,
                    sum(c.volume for c in inputs),
                    max(c.available_at for c in inputs),
                    inputs,
                )
            result.append(
                Window(
                    instrument_id,
                    session.session_id,
                    segment.open_at,
                    minutes,
                    start,
                    start + width,
                    bar,
                    missing,
                )
            )
            start += width
    return tuple(result)


def aggregate_as_of(
    path: Path | FrozenFeed,
    instrument_id: str,
    session_id: str,
    as_of: datetime,
    intervals: tuple[int, ...] = INTERVALS,
) -> dict[int, tuple[Window, ...]]:
    """Return scheduled closed windows, including gaps. Empty means no window closed.

    Results are historical. Consumers must check segment_open before using a window
    in a new segment. Availability reflects data time, without compute latency.
    """
    if as_of.utcoffset() is None:
        raise ValueError("Expected aware decision time")
    if (
        not intervals
        or any(type(i) is not int or i not in INTERVALS for i in intervals)
        or len(set(intervals)) != len(intervals)
    ):
        raise ValueError("Choose distinct intervals from 1, 5, 15, 30 minutes")
    decision = as_of.astimezone(UTC)
    data, _ = load_dataset(path)
    session = next((s for s in data.sessions if s.session_id == session_id), None)
    if (
        session is None
        or session.available_at > decision
        or session.open_at is None
        or not any(seg.kind == SegmentKind.CONTINUOUS for seg in session.segments)
    ):
        raise ValueError("Unknown or unavailable continuous session")
    records = (
        path.instrument_history(instrument_id) if isinstance(path, FrozenFeed) else data.instruments
    )
    instrument = instruments_as_of(records, session.open_at, decision).get(instrument_id)
    if instrument is None or instrument.status != InstrumentStatus.ACTIVE:
        raise ValueError("Unknown or unavailable instrument")
    rows = {}
    for c in query_as_of(path, decision, instrument_id, start_at=session.open_at):
        if c.context.session_id != session_id:
            continue
        if c.interval_sec != 60 or c.start_at in rows:
            raise ValueError("Expected unique one-minute inputs")
        rows[c.start_at] = c
    return {n: _windows(session, instrument_id, decision, n, rows) for n in intervals}
