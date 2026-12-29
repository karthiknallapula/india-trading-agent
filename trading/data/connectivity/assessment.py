"""Fixed history batch validation shared with offline archive verification."""

import base64
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, time

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..history_quality import MINUTE, Audit, Finding, _audit_grid
from ..quality_report import QualityReport, SessionReport
from ..upstox_mock import InvalidResponse, Reply, _decode, _minutes
from .scope import CLOSE, DAYS, OPEN

PILOT_EXCLUSION_END = time(15, 40)


def _parse(body, symbol, cutoff):
    reply = Reply(reader._path(symbol), 200, body, cutoff)
    return _decode(
        reply,
        lambda data, at: _minutes(data, at, symbol, (DAYS[0], DAYS[-1]), audit_zero_volume=True),
    )


def report(payload: bytes, cutoff: datetime):
    return _batch(payload, cutoff)[0]


def _batch(payload: bytes, cutoff: datetime):
    return assess(payload, cutoff)[:2]


def assess(payload: bytes, cutoff: datetime):
    """The batch completion time is a conservative retrieval bound, never publication."""
    if cutoff.utcoffset() is None or cutoff <= datetime.combine(DAYS[-1], CLOSE, IST):
        raise ValueError("Invalid cutoff")
    sessions = []
    decoded = {}
    responses = []
    digest = hashlib.sha256()
    for symbol, line in zip(reader.SAMPLE, payload.splitlines(), strict=True):
        name, encoded = line.split(b" ", 1)
        if name != symbol.encode():
            raise ValueError("Unexpected sample")
        body = base64.b64decode(encoded, validate=True)
        fingerprint = hashlib.sha256(body)
        digest.update(fingerprint.digest())
        reason = row_number = None
        try:
            rows = _parse(body, symbol, cutoff)
        except InvalidResponse as failure:
            rows = None
            reason, row_number = failure.reason.name, failure.row
        inside = outside = None
        if rows is not None:
            decoded[symbol] = (body, rows)
            # Decoder timestamps have a fixed IST offset. Count only fully parsed bodies.
            zero_times = [r.start.time() for r in rows if r.volume == 0]
            inside = sum(OPEN <= t < CLOSE for t in zero_times)
            outside = len(zero_times) - inside
        responses.append(
            dict(
                instrument=symbol,
                path=reader._path(symbol),
                sha256=fingerprint.hexdigest(),
                parse="INVALID_RESPONSE" if rows is None else "OK",
                reason=reason,
                row_number=row_number,
                zero_volume_in_session=inside,
                zero_volume_outside_session=outside,
            )
        )
        for day in DAYS:
            opening = datetime.combine(day, OPEN, IST).astimezone(UTC)
            if rows is None:
                # Keep the expected denominator without claiming individual slots were missing.
                audit = Audit(
                    symbol,
                    day.isoformat(),
                    cutoff,
                    (1,),
                    375,
                    0,
                    0,
                    (Finding(opening, 375, "INVALID_RESPONSE"),),
                    (),
                )
            else:
                slots = tuple(opening + i * MINUTE for i in range(375))
                # Only this fixed pilot separates the observed interval after close.
                # All rows already passed structural and duplicate validation.
                daily = []
                excluded = []
                for row in rows:
                    if row.start.date() != day:
                        continue
                    if CLOSE <= row.start.time() < PILOT_EXCLUSION_END:
                        volume = "ZERO_VOLUME" if row.volume == 0 else "POSITIVE_VOLUME"
                        excluded.append(
                            Finding(row.start.astimezone(UTC), 1, "AFTER_CLOSE_EXCLUDED", (volume,))
                        )
                    else:
                        daily.append(row)
                audit = _audit_grid(
                    daily,
                    symbol,
                    day.isoformat(),
                    opening,
                    cutoff,
                    (slots,),
                    {(slot, 1) for slot in slots},
                    (1,),
                    None,
                    None,
                )
                if excluded:
                    audit = replace(audit, warnings=(*audit.warnings, *excluded))
            key = reader._path(symbol) + "#" + day.isoformat()
            sessions.append(SessionReport(day, 1, hashlib.sha256(key.encode()).hexdigest(), audit))
    quality = QualityReport(
        "upstox-history-v3", digest.hexdigest(), None, "upstox-connectivity", tuple(sessions)
    )
    return quality, responses, decoded
