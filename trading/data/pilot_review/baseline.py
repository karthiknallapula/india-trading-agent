"""Validate local schema-4 diagnostics without trusting their reported totals."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from trading.domain.encoding import canonical_json
from trading.domain.reference import IST

from .. import instrument_snapshots, private_store
from ..analytics_reader import __main__ as reader
from ..connectivity.assessment import PILOT_EXCLUSION_END
from ..connectivity.scope import CLOSE, DAYS, OPEN
from ..history_quality import Audit, Finding
from ..quality_report import QualityReport, SessionReport

LIMIT = 4 * 1024**2


def single_snapshot():
    folder, suffix, _ = instrument_snapshots.STORE
    paths = private_store.directory(folder).glob(f"*{suffix}")
    (path,) = paths
    return path.stem


def _warnings(items, day):
    seen = set()
    opening = datetime.combine(day, OPEN, IST).astimezone(UTC)
    for item in items:
        stamp = datetime.fromisoformat(item["start"])
        if stamp.utcoffset() is None:
            raise ValueError("Missing offset")
        local = stamp.astimezone(IST)
        code = item["code"]
        fields = tuple(item["fields"])
        if local.date() != day or local.second or local.microsecond or (stamp, code) in seen:
            raise ValueError("Invalid finding time")
        seen.add((stamp, code))
        if code == "AFTER_CLOSE_EXCLUDED":
            if not CLOSE <= local.time() < PILOT_EXCLUSION_END or fields not in (
                ("ZERO_VOLUME",),
                ("POSITIVE_VOLUME",),
            ):
                raise ValueError("Invalid exclusion")
        elif (
            fields
            or not OPEN <= local.time() < CLOSE
            or code not in ("PRICE_MOVE", "VOLUME_MOVE", "POSSIBLY_STALE", "TICK_UNVERIFIED")
            or (code == "TICK_UNVERIFIED" and stamp != opening)
        ):
            raise ValueError("Invalid warning")
        yield Finding(stamp.astimezone(UTC), 1, code, fields)
    if (opening, "TICK_UNVERIFIED") not in seen:
        raise ValueError("Missing tick disclosure")


def exclusions(quality):
    return {
        (s.audit.instrument_id, f.start): f.fields[0]
        for s in quality.sessions
        for f in s.audit.warnings
        if f.code == "AFTER_CLOSE_EXCLUDED"
    }


def distribution(quality):
    rows = exclusions(quality)
    positives = Counter(
        (symbol, stamp.astimezone(IST).date())
        for (symbol, stamp), label in rows.items()
        if label == "POSITIVE_VOLUME"
    )
    return dict(
        excluded_by_volume=dict(Counter(rows.values())),
        sessions_by_positive_excluded_minutes=dict(
            Counter(str(positives[s.audit.instrument_id, s.trade_date]) for s in quality.sessions)
        ),
        positive_minutes_ist=dict(
            Counter(
                stamp.astimezone(IST).strftime("%H:%M")
                for (_, stamp), label in rows.items()
                if label == "POSITIVE_VOLUME"
            )
        ),
    )


@dataclass(frozen=True)
class Baseline:
    received: datetime
    hashes: dict[str, str]
    quality: QualityReport


def load(filename, as_of):
    match = re.fullmatch(r"pilot-([0-9a-f]{32})\.json", filename)
    if not match:
        raise ValueError("Invalid report name")
    path = private_store.directory("private-history").parent / filename
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing report")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Oversize report")
    doc = json.loads(raw)
    received = datetime.fromisoformat(doc["batch_received_utc"])
    if not datetime.combine(DAYS[-1], CLOSE, IST) < received <= as_of:
        raise ValueError("Invalid baseline time")
    received = received.astimezone(UTC)
    sessions = []
    hashes = {}
    responses = []
    digest = hashlib.sha256()
    details = iter(doc["quality"]["sessions"])
    for symbol, response in zip(reader.SAMPLE, doc["responses"], strict=True):
        fingerprint = response["sha256"]
        if not re.fullmatch("[0-9a-f]{64}", fingerprint):
            raise ValueError("Invalid digest")
        hashes[symbol] = fingerprint
        digest.update(bytes.fromhex(fingerprint))
        request = reader._path(symbol)
        zeros = 0
        for day in DAYS:
            detail = next(details, None)
            if not isinstance(detail, dict):
                raise ValueError("Missing session")
            warnings = tuple(_warnings(detail["warnings"], day))
            zeros += sum(f.fields == ("ZERO_VOLUME",) for f in warnings)
            audit = Audit(symbol, day.isoformat(), received, (1,), 375, 375, 0, (), warnings)
            key = hashlib.sha256(f"{request}#{day.isoformat()}".encode()).hexdigest()
            sessions.append(SessionReport(day, 1, key, audit))
        responses.append(
            dict(
                instrument=symbol,
                path=request,
                sha256=fingerprint,
                parse="OK",
                reason=None,
                row_number=None,
                zero_volume_in_session=0,
                zero_volume_outside_session=zeros,
            )
        )
    quality = QualityReport(
        "upstox-history-v3", digest.hexdigest(), None, "upstox-connectivity", tuple(sessions)
    )
    expected = dict(
        schema_version=4,
        run_id=match[1],
        batch_received_utc=received.isoformat(),
        host=reader.HOST,
        api_version="v3",
        responses=responses,
        quality=json.loads(quality.json_bytes()),
    )
    if canonical_json(expected) != raw:
        raise ValueError("Inconsistent diagnostic report")
    return Baseline(received, hashes, quality)
