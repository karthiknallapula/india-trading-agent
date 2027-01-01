"""Synthetic cumulative share counters sampled at exact minute boundaries."""

import json
from collections import Counter, defaultdict
from datetime import timedelta

from pydantic import model_validator

from trading.data.synthetic import generate_session
from trading.domain.common import Count, Identifier, Model, SourceKind, UtcTimestamp
from trading.domain.reference import SegmentKind

MINUTE = timedelta(minutes=1)


class Reading(Model):
    instrument_id: Identifier
    session_id: Identifier
    boundary: UtcTimestamp
    received: UtcTimestamp
    epoch: Count
    shares: Count

    @model_validator(mode="after")
    def check(self):
        if self.received < self.boundary or self.boundary.second or self.boundary.microsecond:
            raise ValueError("Expected a completed minute boundary")
        return self


def reconstruct(session, symbol, readings, as_of):
    """Replay one synthetic stream as known at cutoff, including explicit gaps."""
    if (
        as_of.utcoffset() is None
        or session.provenance.source_kind != SourceKind.SYNTHETIC
        or session.available_at > as_of
        or len(session.segments) != 1
        or session.segments[0].kind != SegmentKind.CONTINUOUS
        or session.open_at.second
        or session.open_at.microsecond
        or session.close_at.second
        or session.close_at.microsecond
        or as_of < session.open_at
    ):
        raise ValueError("Expected a visible continuous session")
    seen = defaultdict(set)
    duplicates = 0
    for item in readings:
        r = Reading.model_validate(item)
        if r.received > as_of or (r.session_id, r.instrument_id) != (session.session_id, symbol):
            continue
        if not session.open_at <= r.boundary <= session.close_at:
            raise ValueError("Counter outside session")
        key = (r.epoch, r.shares)
        values = seen[r.boundary]
        if key in values:
            duplicates += 1
        values.add(key)

    # Boundary zero is a baseline, never a minute of volume.
    elapsed = (min(as_of, session.close_at) - session.open_at) // MINUTE
    volumes = []
    issues = {}
    last = None
    previous = None
    blocked = False
    for i in range(elapsed + 1):
        values = seen.get(session.open_at + i * MINUTE)
        current = None
        reason = None
        if not values:
            reason = "MISSING"
        elif len(values) > 1:
            reason = "CONFLICT"
        else:
            (current,) = values
            epoch, shares = current
            if last is not None:
                if epoch > last[0]:
                    reason = "RESET"
                    blocked = False
                elif epoch < last[0] or shares < last[1]:
                    reason = "REGRESSION"
                    blocked = True
                elif blocked:
                    reason = "UNTRUSTED"
            if not blocked:
                last = current
        if reason:
            issues[i] = reason
        if i:
            volumes.append(
                current[1] - previous[1] if previous and current and not reason else None
            )
        previous = None if blocked else current
    return dict(
        volumes=volumes,
        issues=issues,
        duplicates=duplicates,
        total=None if issues else sum(volumes),
    )


def fixture():
    """Two symbols and two sessions. Deliberately start each counter above zero."""
    data = generate_session()
    readings = []
    expected = {}
    for s in data.sessions:
        for inst in data.instruments:
            key = s.session_id, inst.instrument_id
            rows = sorted(
                (c for c in data.candles if (c.context.session_id, c.instrument_id) == key),
                key=lambda c: c.end_at,
            )
            expected[key] = [c.volume for c in rows]
            total = 1000
            for i, increment in enumerate([0, *expected[key]]):
                total += increment
                at = s.open_at + i * MINUTE
                readings.append(
                    Reading(
                        instrument_id=inst.instrument_id,
                        session_id=s.session_id,
                        boundary=at,
                        received=at + timedelta(seconds=2),
                        epoch=0,
                        shares=total,
                    )
                )
    return data.sessions, readings, expected


def rehearse():
    sessions, readings, expected = fixture()
    session = sessions[-1]
    target = "syn:ALPHA"
    outage = session.open_at + 4 * MINUTE
    backfill = outage + 3 * MINUTE + timedelta(seconds=12)
    stream = []
    for r in readings:
        if r.instrument_id == target and r.boundary == outage:
            stream.append(r.model_copy(update=dict(received=backfill)))
        else:
            stream.append(r)
        if r.instrument_id == target and r.boundary == outage - MINUTE:
            stream.append(r.model_copy(update=dict(received=outage + MINUTE)))
    samples = []
    for at in (backfill - timedelta(microseconds=1), backfill):
        for symbol in (target, "syn:BETA"):
            result = reconstruct(session, symbol, stream, at)
            control = expected[session.session_id, symbol][:7]
            missing = symbol == target and at < backfill
            if missing:
                control[3:5] = [None, None]
            if result["volumes"] != control or result["total"] != (
                None if missing else sum(control)
            ):
                raise ValueError("Reconnect comparison failed")
            samples.append(dict(at=at.isoformat(), symbol=symbol, **result))
    for s in sessions:
        for symbol in (target, "syn:BETA"):
            result = reconstruct(s, symbol, stream, s.close_at + MINUTE)
            if result["volumes"] != expected[s.session_id, symbol]:
                raise ValueError("Session comparison failed")

    cases = {}
    for case, unknown in {"reset": 1, "conflict": 2, "regression": 21, "permanent_gap": 2}.items():
        altered = []
        for r in readings:
            if r.instrument_id == target and r.boundary >= outage:
                if case == "reset":
                    r = r.model_copy(update=dict(epoch=1, shares=r.shares - 1000))
                elif r.boundary == outage:
                    if case == "permanent_gap":
                        continue
                    if case == "conflict":
                        altered.append(r)
                    r = r.model_copy(update=dict(shares=0))
            altered.append(r)
        result = reconstruct(session, target, altered, session.close_at + MINUTE)
        control = expected[session.session_id, target].copy()
        control[3 : 3 + unknown] = [None] * unknown
        if result["total"] is not None or result["volumes"] != control:
            raise ValueError("Unexpected counter recovery")
        cases[case] = dict(
            unknown_minutes=result["volumes"].count(None),
            reasons=dict(Counter(result["issues"].values())),
        )
    return dict(
        synthetic_only=True,
        verified_minutes=sum(map(len, expected.values())),
        samples=samples,
        cases=cases,
    )


if __name__ == "__main__":
    print(json.dumps(rehearse(), indent=2, sort_keys=True))
