"""Retrospective volume diagnostics. Never supply these observations to a strategy."""

from fractions import Fraction
from itertools import groupby, pairwise
from statistics import median

from trading.domain.reference import IST


def _time(row):
    return row.start.astimezone(IST).strftime("%H:%M")


def _level(volume, baseline):
    if baseline is None:
        return "UNKNOWN"
    if volume >= 10 * baseline:
        return "HIGH"
    if volume * 10 <= baseline:
        return "LOW"
    return "BETWEEN"


def _pattern(rows, index, baseline):
    """Classify the contiguous high or low run containing a pair endpoint."""
    level = _level(rows[index].volume, baseline)
    if level not in ("HIGH", "LOW"):
        return level
    left = right = index
    while left > 0 and _level(rows[left - 1].volume, baseline) == level:
        left -= 1
    while right + 1 < len(rows) and _level(rows[right + 1].volume, baseline) == level:
        right += 1
    if right - left + 1 >= 3:
        return "SUSTAINED_" + level
    if left == 0 or right == len(rows) - 1:
        return "BOUNDARY_" + level
    return ("ISOLATED_" if left == right else "TWO_MINUTE_") + level


def _close_change(rows, index):
    if index == 0:
        return None
    before = Fraction(rows[index - 1].prices[3])
    after = Fraction(rows[index].prices[3])
    return round(10000 * (after - before) / before)


def _pair(rows, i, baseline):
    before, after = rows[i - 1], rows[i]
    small, large = sorted((before.volume, after.volume))
    return dict(
        at_ist=_time(after),
        direction="up" if after.volume > before.volume else "down",
        ratio_floor=large // small,
        before_pattern=_pattern(rows, i - 1, baseline),
        after_pattern=_pattern(rows, i, baseline),
        before_close_change_bps=_close_change(rows, i - 1),
        after_close_change_bps=_close_change(rows, i),
    )


def _window(bars, i, rows, endpoints):
    # Use prior completed bars only for the illustrative three-bar reading.
    ratio = None
    if i >= 3:
        total = sum(b.volume for b in bars[i - 3 : i])
        ratio = round(Fraction(300 * bars[i].volume, total))
    width = bars[i].minutes
    selected = sum(rows[j].volume for j in range(i * width, (i + 1) * width) if j in endpoints)
    return dict(
        start_ist=_time(bars[i]),
        volume_pct_of_prior_three_mean=ratio,
        extreme_endpoint_share_bps=round(Fraction(10000 * selected, bars[i].volume)),
    )


def investigate(rows, bars, moves):
    """One validated session. Group contiguous flagged transitions by shared endpoint."""
    offsets = {r.start: i for i, r in enumerate(rows)}
    flags = [(offsets[stamp], bucket) for stamp, _, bucket, _ in moves]
    indices = {
        i
        for i, (a, b) in enumerate(pairwise(rows), 1)
        if max(a.volume, b.volume) >= 100 * min(a.volume, b.volume)
    }
    if indices != {i for i, bucket in flags if bucket == "100x_or_more"}:
        raise ValueError("Extreme warning timestamps disagree")
    endpoints = indices | {i - 1 for i in indices}
    groups = []
    windows = set()
    # The offset minus its ordinal stays constant throughout each consecutive run.
    for _, run in groupby(enumerate(flags), key=lambda item: item[1][0] - item[0]):
        transitions = [flag for _, flag in run]
        extreme = [i for i, bucket in transitions if bucket == "100x_or_more"]
        if not extreme:
            continue
        first = transitions[0][0] - 1
        last = transitions[-1][0]
        baseline = median(r.volume for r in rows[first - 5 : first]) if first >= 5 else None
        following = rows[last + 1 : last + 4]
        follow_up = "UNKNOWN"
        if baseline is not None and len(following) == 3:
            levels = {_level(r.volume, baseline) for r in following}
            follow_up = levels.pop() if len(levels) == 1 else "MIXED"
        width = bars[0].minutes
        windows.update(range(first // width, last // width + 1))
        groups.append(
            dict(
                start_ist=_time(rows[first]),
                end_minute_ist=_time(rows[last]),
                warnings=len(transitions),
                pairs=[_pair(rows, i, baseline) for i in extreme],
                next_three_levels=follow_up,
            )
        )
    if not groups:
        return None
    return dict(
        instrument=rows[0].instrument_id,
        date=rows[0].start.astimezone(IST).date().isoformat(),
        groups=groups,
        comparison_windows=[_window(bars, i, rows, endpoints) for i in sorted(windows)],
    )


def report(sessions, expected):
    groups = [g for session in sessions for g in session["groups"]]
    pairs = sum(len(g["pairs"]) for g in groups)
    if pairs != expected:
        raise ValueError("Extreme warning count mismatch")
    return dict(
        threshold_multiple=100,
        pairs=pairs,
        groups=len(groups),
        five_minute_windows=sum(len(s["comparison_windows"]) for s in sessions),
        sessions=sessions,
        retrospective_only=True,
        signals_evaluated=False,
    )
