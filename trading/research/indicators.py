"""Decimal indicator series for a single aggregate_as_of interval and decision."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from .aggregation import INTERVALS, MINUTE, Window

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class Reading:
    value: Decimal | None = None
    reason: str | None = None


WARMUP = Reading(reason="WARMUP")
GAP = Reading(reason="INPUT_GAP")


@dataclass(frozen=True, slots=True)
class Indicators:
    window: Window
    period: int
    sma: Reading
    ema: Reading
    rsi: Reading
    atr: Reading
    vwap_proxy: Reading
    volume_ratio: Reading


class _Segment:
    def __init__(self, n: int):
        self.n = n
        self.closes = deque(maxlen=n)
        self.volumes = deque(maxlen=n)
        self.count = 0
        self.broken = False
        self.previous = None
        self.ema = self.atr = self.gain = self.loss = self.weighted = ZERO
        self.volume = 0

    def update(self, w: Window) -> Indicators:
        self.count += 1
        n = self.n
        b = w.bar
        if b is None:
            self.broken = True
            self.closes.clear()
            self.volumes.clear()
            return Indicators(w, n, GAP, GAP, GAP, GAP, GAP, GAP)
        self.closes.append(b.close)
        sma = WARMUP if self.count < n else GAP
        if len(self.closes) == n:
            sma = Reading(sum(self.closes, ZERO) / n)
        ratio = WARMUP if self.count <= n else GAP
        if len(self.volumes) == n:
            total = sum(self.volumes)
            ratio = (
                Reading(Decimal(b.volume * n) / total) if total else Reading(reason="ZERO_BASELINE")
            )
        self.volumes.append(b.volume)
        if self.broken:
            return Indicators(w, n, sma, GAP, GAP, GAP, GAP, ratio)

        tr = b.high - b.low
        if self.previous is not None:
            tr = max(tr, abs(b.high - self.previous), abs(b.low - self.previous))
            delta = b.close - self.previous
            self.gain = self.smooth(self.gain, max(delta, ZERO), self.count - 1)
            self.loss = self.smooth(self.loss, max(-delta, ZERO), self.count - 1)
        self.previous = b.close
        self.atr = self.smooth(self.atr, tr, self.count)
        if self.count == n:
            self.ema = sma.value
        elif self.count > n:
            self.ema += Decimal(2) / (n + 1) * (b.close - self.ema)
        rsi = WARMUP
        if self.count > n:
            movement = self.gain + self.loss
            rsi = Reading(100 * self.gain / movement if movement else Decimal(50))
        for c in b.inputs:
            self.weighted += (c.high + c.low + c.close) / 3 * c.volume
            self.volume += c.volume
        vwap = (
            Reading(self.weighted / self.volume) if self.volume else Reading(reason="ZERO_VOLUME")
        )
        return Indicators(
            w,
            n,
            sma,
            Reading(self.ema) if self.count >= n else WARMUP,
            rsi,
            Reading(self.atr) if self.count >= n else WARMUP,
            vwap,
            ratio,
        )

    def smooth(self, prior: Decimal, value: Decimal, count: int) -> Decimal:
        """Accumulate the initial sum, seed with its mean, then apply Wilder smoothing."""
        if count < self.n:
            return prior + value
        if count == self.n:
            return (prior + value) / self.n
        return (prior * (self.n - 1) + value) / self.n


def indicators(windows: tuple[Window, ...], period: int) -> tuple[Indicators, ...]:
    """Supply one complete interval series from aggregate_as_of, including its gap markers.

    Recompute on each replay decision. Run once per desired period. VWAP is independent
    of period and uses source minutes even when the selected interval is longer.
    """
    if type(period) is not int or period < 1:
        raise ValueError("Expected a positive integer period")
    if not windows:
        return ()
    first = windows[0]
    result = []
    segment: datetime | None = None
    expected = first.segment_open
    with localcontext(Context(prec=34, rounding=ROUND_HALF_EVEN)):
        for w in windows:
            if (w.instrument_id, w.session_id, w.minutes) != (
                first.instrument_id,
                first.session_id,
                first.minutes,
            ):
                raise ValueError("Mixed instrument, session or interval")
            if w.segment_open != segment:
                if w.segment_open < expected:
                    raise ValueError("Overlapping or unordered segments")
                segment = expected = w.segment_open
                state = _Segment(period)
            if (
                w.minutes not in INTERVALS
                or w.start_at != expected
                or w.end_at != expected + w.minutes * MINUTE
                or bool(w.missing) != (w.bar is None)
                or (w.bar is not None and len(w.bar.inputs) != w.minutes)
            ):
                raise ValueError("Expected complete ordered windows with explicit gaps")
            result.append(state.update(w))
            expected = w.end_at
    return tuple(result)
