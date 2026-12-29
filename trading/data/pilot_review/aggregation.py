"""In-memory five-minute checks for an already reconciled fixed pilot."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from itertools import batched, pairwise

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.assessment import PILOT_EXCLUSION_END
from ..connectivity.scope import CLOSE, DAYS, OPEN
from ..history_quality import MINUTE, ArchiveBar, _audit_grid
from . import extremes
from .baseline import exclusions

WIDTH = 5


def _bars(rows):
    for group in batched(rows, WIDTH):
        if len(group) != WIDTH:
            raise ValueError("Partial window")
        yield ArchiveBar(
            group[0].instrument_id,
            group[0].start,
            (
                group[0].prices[0],
                max(r.prices[1] for r in group),
                min(r.prices[2] for r in group),
                group[-1].prices[3],
            ),
            sum(r.volume for r in group),
            max(r.retrieved_at for r in group),
            minutes=WIDTH,
        )


def session_bars(symbol, day, rows, received):
    """Validate positional batches against the timestamp-based archive auditor."""
    start = datetime.combine(day, OPEN, IST)
    stop = datetime.combine(day, CLOSE, IST)
    slots = tuple(start + i * MINUTE for i in range((stop - start) // MINUTE))
    if tuple(r.start for r in rows) != slots or any(r.retrieved_at != received for r in rows):
        raise ValueError("Incomplete or mixed session")
    bars = tuple(_bars(rows))
    expected = {(slot, 1) for slot in slots} | {(slot, WIDTH) for slot in slots[::WIDTH]}
    audit = _audit_grid(
        (*rows, *bars),
        symbol,
        day.isoformat(),
        start,
        received,
        (slots,),
        expected,
        (1, WIDTH),
        None,
        None,
    )
    if (
        audit.errors
        or audit.compared != len(slots) // WIDTH
        or sum(b.volume for b in bars) != sum(r.volume for r in rows)
    ):
        raise ValueError("Five-minute OHLCV mismatch")
    return bars


def _moves(rows):
    previous_direction = None
    for before, after in pairwise(rows):
        small, large = sorted((before.volume, after.volume))
        if large < 10 * small:
            previous_direction = None
            continue
        direction = "up" if after.volume > before.volume else "down"
        if large >= 100 * small:
            bucket = "100x_or_more"
        elif large >= 25 * small:
            bucket = "25_to_under_100x"
        else:
            bucket = "10_to_under_25x"
        reversal = previous_direction is not None and previous_direction != direction
        yield after.start, direction, bucket, reversal
        previous_direction = direction


def regular_sessions(quality, decoded):
    if set(decoded) != set(reader.SAMPLE):
        raise ValueError("Unexpected roster")
    daily = defaultdict(list)
    outside = {}
    for symbol, (_, rows) in decoded.items():
        for row in rows:
            local = row.start.astimezone(IST)
            if row.instrument_id != symbol or local.date() not in DAYS:
                raise ValueError("Unexpected pilot row")
            if OPEN <= local.time() < CLOSE:
                daily[symbol, local.date()].append(row)
            elif CLOSE <= local.time() < PILOT_EXCLUSION_END:
                key = symbol, row.start
                if key in outside:
                    raise ValueError("Duplicate exclusion")
                outside[key] = "POSITIVE_VOLUME" if row.volume else "ZERO_VOLUME"
            else:
                raise ValueError("Unexpected minute")
    if outside != exclusions(quality):
        raise ValueError("Exclusion mismatch")

    return daily, len(outside)


def summarize(received, quality, decoded, *, investigate=False):
    daily, excluded = regular_sessions(quality, decoded)
    flagged = Counter(
        (s.audit.instrument_id, f.start)
        for s in quality.sessions
        for f in s.audit.warnings
        if f.code == "VOLUME_MOVE"
    )
    observed = Counter()
    by_symbol, by_date, by_hour = Counter(), Counter(), Counter()
    directions, magnitudes = Counter(), Counter()
    sessions = []
    reversals = affected = bars = minutes = 0
    for symbol in reader.SAMPLE:
        for day in DAYS:
            rows = daily[symbol, day]
            derived = session_bars(symbol, day, rows, received)
            bars += len(derived)
            minutes += len(rows)
            moves = list(_moves(rows))
            if investigate:
                detail = extremes.investigate(rows, derived, moves)
                if detail:
                    sessions.append(detail)
            affected += bool(moves)
            for stamp, direction, bucket, reversal in moves:
                observed[symbol, stamp.astimezone(UTC)] += 1
                by_symbol[symbol] += 1
                by_date[day.isoformat()] += 1
                by_hour[stamp.astimezone(IST).strftime("%H")] += 1
                directions[direction] += 1
                magnitudes[bucket] += 1
                reversals += reversal
    if observed != flagged:
        raise ValueError("Volume warning mismatch")
    result = dict(
        sessions=len(daily),
        regular_minutes=minutes,
        excluded_minutes=excluded,
        five_minute_bars=bars,
        bars_per_session=bars // len(daily),
        ohlcv_checked=True,
        volume_conserved=True,
        independent_bars_compared=0,
        volume_moves=dict(
            total=observed.total(),
            affected_sessions=affected,
            by_instrument=dict(by_symbol),
            by_date=dict(by_date),
            by_hour_ist=dict(by_hour),
            direction=dict(directions),
            magnitude=dict(magnitudes),
            immediate_reversals=reversals,
        ),
    )
    if investigate:
        result["extremes"] = extremes.report(sessions, magnitudes["100x_or_more"])
    return result
