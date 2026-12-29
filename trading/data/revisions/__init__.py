"""Compare independently pinned pilot versions without adjusting or publishing prices."""

from collections import Counter
from datetime import datetime
from fractions import Fraction

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.archive import verified_rows
from ..connectivity.scope import CLOSE, DAYS, OPEN
from . import events


def _session(rows):
    regular = {}
    excluded = {}
    for row in rows:
        target = regular if OPEN <= row.start.time() < CLOSE else excluded
        target[row.start] = (*row.prices, row.volume)
    return regular, excluded


def _delta(a, b):
    counts = Counter()
    changed = []
    factors = set()
    for stamp in sorted(a.keys() & b.keys()):
        old, new = a[stamp], b[stamp]
        if old == new:
            factors.add(1)
            continue
        changed.append(stamp)
        for field, left, right in zip(
            ("open", "high", "low", "close", "volume"), old, new, strict=True
        ):
            if left != right:
                counts[field] += 1
        # Only report an observed inverse scaling when every OHLC and volume agrees.
        if len(factors) < 2:
            factors.update(
                Fraction(left) / Fraction(right)
                for left, right in zip(old[:4], new[:4], strict=True)
            )
            if old[4] and new[4]:
                factors.add(Fraction(new[4], old[4]))
            else:
                factors.add(None)
    factor = None
    if changed and a.keys() == b.keys() and len(factors) == 1:
        factor = str(next(iter(factors)))
    return dict(
        added=len(b.keys() - a.keys()),
        removed=len(a.keys() - b.keys()),
        changed=len(changed),
        fields=dict(counts),
        first_change=changed[0].isoformat() if changed else None,
        last_change=changed[-1].isoformat() if changed else None,
        observed_share_factor=factor,
    )


def compare(before: str, after: str, as_of: datetime, actions=()) -> dict:
    first, _, prior = verified_rows(before)
    last, _, current = verified_rows(after)
    if as_of.utcoffset() is None or not first < last <= as_of:
        raise ValueError("Incomparable history observations")
    by_isin = {}
    for pin in actions:
        doc = events.verify(pin, as_of)
        if doc["isin"] in by_isin:
            raise ValueError("Ambiguous action input")
        by_isin[doc["isin"]] = (pin, doc)
    results = {}
    blocked = False
    for symbol, isin in reader.SAMPLE.items():
        body_a, rows_a = prior[symbol]
        body_b, rows_b = current[symbol]
        a, ex_a = _session(rows_a)
        b, ex_b = _session(rows_b)
        pin, doc = by_isin.get(isin, (None, None))
        days = []
        for day in DAYS:
            delta = _delta(
                {k: v for k, v in a.items() if k.date() == day},
                {k: v for k, v in b.items() if k.date() == day},
            )
            candidates = []
            for event in doc["events"] if doc else ():
                # Later observations are retrospective clues only. Include capture-day events
                # because the exact provider revision time is unknown.
                if day.isoformat() < event["ex_date"] <= last.astimezone(IST).date().isoformat():
                    candidates.append(
                        dict(
                            kind=event["kind"],
                            ex_date=event["ex_date"],
                            before_first_capture_day=event["ex_date"]
                            < first.astimezone(IST).date().isoformat(),
                        )
                    )
            unresolved = any(e["kind"] in {"DEMERGER", "UNKNOWN", "RIGHTS"} for e in candidates)
            blocked |= bool(delta["changed"] or delta["added"] or delta["removed"] or unresolved)
            days.append(
                dict(
                    day=day.isoformat(),
                    regular=delta,
                    possible_events=candidates,
                    unresolved_action=unresolved,
                )
            )
        results[symbol] = dict(
            isin=isin,
            response_bytes_changed=body_a != body_b,
            excluded=_delta(ex_a, ex_b),
            days=days,
            action_pin=pin,
            action_known_by_second_capture=datetime.fromisoformat(doc["observed_utc"]) <= last
            if doc
            else None,
            action_observed_utc=doc["observed_utc"] if doc else None,
        )
    return dict(
        schema_version=1,
        action_coverage="UNVERIFIED",
        review_cutoff=as_of.isoformat(),
        status="BLOCKED" if blocked else "REVIEW",
        before=before,
        after=after,
        first_received_utc=first.isoformat(),
        last_received_utc=last.isoformat(),
        symbols=results,
        adjustments_applied=False,
        causality="UNVERIFIED",
    )
