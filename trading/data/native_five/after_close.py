"""Volume-only diagnostics for excluded pilot rows. No synthetic zero fills."""

from collections import Counter
from datetime import datetime

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.assessment import PILOT_EXCLUSION_END
from ..connectivity.scope import CLOSE, DAYS
from ..history_quality import MINUTE
from ..pilot_review.aggregation import WIDTH


def _outcome(observed, expected, native):
    """Equality of incomplete observations does not establish coverage."""
    if native is None:
        return "missing_native"
    if not observed:
        return "no_minutes"
    total = sum(observed)
    if len(observed) == expected:
        return "match" if total == native else "mismatch"
    if total == native:
        return "partial_equal"
    return "partial_below" if total < native else "partial_above"


def _counts(values):
    return dict(
        observed=len(values), positive=sum(v > 0 for v in values), zero=sum(v == 0 for v in values)
    )


def reconcile(minutes, native):
    """Compare exact volumes for each stock/day/window before summarizing days."""
    by_window = {}
    missing_times = Counter()
    missing_after_positive = Counter()
    exceptions = []
    totals = Counter()
    windows = Counter()
    expected_minutes = set()
    expected_native = set()
    blocked = False
    for symbol in reader.SAMPLE:
        for day in DAYS:
            opening = datetime.combine(day, CLOSE, IST)
            end = datetime.combine(day, PILOT_EXCLUSION_END, IST)
            length = (end - opening) // MINUTE
            day_minutes = []
            day_native = []
            for offset in range(0, length, WIDTH):
                start = opening + offset * MINUTE
                label = start.strftime("%H:%M")
                bucket = by_window.setdefault(label, Counter())
                key = symbol, start
                expected_native.add(key)
                bar = native.get(key)
                if bar is not None:
                    day_native.append(bar)
                    bucket["native_positive" if bar else "native_zero"] += 1
                observed = []
                missing = []
                for i in range(WIDTH):
                    slot = start + i * MINUTE
                    expected_minutes.add((symbol, slot))
                    value = minutes.get((symbol, slot))
                    if value is None:
                        stamp = slot.strftime("%H:%M")
                        missing.append(stamp)
                        missing_times[stamp] += 1
                        previous = minutes.get((symbol, slot - MINUTE))
                        if slot > opening and previous is not None and previous > 0:
                            missing_after_positive[stamp] += 1
                    else:
                        observed.append(value)
                        bucket["minute_positive" if value else "minute_zero"] += 1
                day_minutes.extend(observed)
                outcome = _outcome(observed, WIDTH, bar)
                bucket[outcome] += 1
                windows[outcome] += 1
                if outcome != "match":
                    exceptions.append(
                        dict(
                            instrument=symbol,
                            date=day.isoformat(),
                            start_ist=label,
                            missing_minutes_ist=missing,
                            outcome=outcome,
                        )
                    )
                if outcome not in ("match", "partial_equal"):
                    blocked = True
            total = sum(day_native) if len(day_native) * WIDTH == length else None
            totals[_outcome(day_minutes, length, total)] += 1
    if not minutes.keys() <= expected_minutes or not native.keys() <= expected_native:
        raise ValueError("Unexpected after-close slot")
    return dict(
        status="BLOCKED" if blocked else "REVIEW",
        expected_minutes=len(expected_minutes),
        expected_native_bars=len(expected_native),
        minutes=_counts(minutes.values()),
        native_bars=_counts(native.values()),
        missing_minutes_ist=dict(missing_times),
        missing_after_positive_ist=dict(missing_after_positive),
        by_window_ist={k: dict(v) for k, v in by_window.items()},
        window_volume_outcomes=dict(windows),
        session_volume_outcomes=dict(totals),
        exceptions=exceptions,
    )
