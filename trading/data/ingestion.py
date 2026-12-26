"""Single-writer, offline incremental ingestion of quality-labelled synthetic minute sessions."""

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import Field

from trading.domain import Instrument, MarketSession, SourceRecord
from trading.domain.common import Model, PositiveCount, Sha256, UtcTimestamp
from trading.domain.encoding import canonical_json

from .history_quality import AUDIT_VERSION, MINUTE, Finding, _checked_references, audit_history
from .storage import PRICE_TYPE, TIMESTAMP, _reject_redirect, _safe_path
from .upstox_mock import HistoricalMinute, MockClient

_FIELDS = ("open", "high", "low", "close")
_SCHEMA = pa.schema(
    [
        ("instrument_id", pa.string()),
        ("start", TIMESTAMP),
        *((name, PRICE_TYPE) for name in _FIELDS),
        ("volume", pa.int64()),
        ("retrieved_at", TIMESTAMP),
    ]
)


class GapEvidence(Model):
    start: UtcTimestamp
    reason: Literal["NO_TRADE", "CLOSURE", "SUSPENSION"]
    evidence_sha256: Sha256
    known_at: UtcTimestamp


class Request(Model):
    source: SourceRecord
    instrument: Instrument
    session: MarketSession
    edition: PositiveCount = 1
    # Preserve the exact request bytes and checkpoint paths of pre-RC-3.9 stores.
    gaps: tuple[GapEvidence, ...] = Field(default=(), exclude_if=lambda gaps: not gaps)

    @property
    def key(self):
        return self.session.trade_date, self.instrument.instrument_id

    def audit(self, rows, cutoff, compare=()):
        audit = audit_history(
            rows,
            source=self.source,
            instrument=self.instrument,
            session=self.session,
            as_of=cutoff,
            compare=compare,
        )
        if not self.gaps:
            return audit
        missing = {f.start for f in audit.errors if f.code == "MISSING" and f.minutes == 1}
        explained = {}
        for gap in self.gaps:
            if (
                gap.start not in missing
                or gap.start in explained
                or not gap.start + MINUTE <= gap.known_at <= cutoff
            ):
                raise ValueError("Gap evidence must identify one missing closed minute at cutoff")
            explained[gap.start] = Finding(gap.start, 1, gap.reason)
        return replace(
            audit,
            errors=tuple(
                f
                for f in audit.errors
                if not (f.code == "MISSING" and f.minutes == 1 and f.start in explained)
            ),
            warnings=tuple(sorted((*audit.warnings, *explained.values()))),
        )


class RecordedQuality(Model):
    audit_version: str
    status: Literal["CLEAN", "REVIEW"]
    expected_minutes: PositiveCount
    warnings: tuple[Finding, ...]


class Part(Model):
    request: Request
    sha256: Sha256
    rows: PositiveCount
    quality: RecordedQuality | None = Field(default=None, exclude_if=lambda q: q is None)


class Snapshot(Model):
    as_of: UtcTimestamp
    parts: tuple[Part, ...] = Field(min_length=1)


def _encode(model):
    return canonical_json(model.model_dump(mode="json"))


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _plan(requests, cutoff, *, verify_only=False):
    if not isinstance(cutoff, datetime) or cutoff.utcoffset() is None:
        raise ValueError("Expected aware cutoff")
    plan = sorted((Request.model_validate(r) for r in requests), key=lambda r: r.key)
    if not plan or len({r.key for r in plan}) != len(plan):
        raise ValueError("Expected unique instrument days")
    calendars = {}
    for r in plan:
        if verify_only:
            _checked_references(r.source, r.instrument, r.session, cutoff)
        if calendars.setdefault(r.session.trade_date, r.session) != r.session:
            raise ValueError("Conflicting calendars for one trade date")
        if (
            not re.fullmatch(r"syn:[A-Z0-9_-]{1,32}", r.instrument.instrument_id)
            or r.session.close_at is None
            or r.session.close_at > cutoff
            or r.source != plan[0].source
            or any(g.known_at > cutoff for g in r.gaps)
            or (not verify_only and not r.audit((), cutoff).expected_minutes)
        ):
            raise ValueError("Expected closed sessions from one synthetic source")
    return plan


def _check_cutoff(rows, cutoff):
    if not rows or any(row.retrieved_at > cutoff for row in rows):
        raise ValueError("Archive outside observation cutoff")


def _table(rows):
    return pa.Table.from_pylist(
        [
            dict(
                instrument_id=r.instrument_id,
                start=r.start,
                volume=r.volume,
                retrieved_at=r.retrieved_at,
                **dict(zip(_FIELDS, r.prices, strict=True)),
            )
            for r in rows
        ],
        schema=_SCHEMA,
    )


def _minute(row):
    return HistoricalMinute(
        row["instrument_id"],
        row["start"],
        tuple(row[k] for k in _FIELDS),
        row["volume"],
        row["retrieved_at"],
    )


def _read(path, req, cutoff):
    raw = _safe_path(path, "part.json").read_bytes()
    part = Part.model_validate_json(raw)
    body = _safe_path(path, "minutes.parquet").read_bytes()
    if raw != _encode(part) or part.request != req or _digest(body) != part.sha256:
        raise ValueError("Checkpoint integrity mismatch")
    table = pq.ParquetFile(pa.BufferReader(body)).read()
    if (
        table.schema != _SCHEMA
        or table.num_rows != part.rows
        or any(col.null_count for col in table.columns)
    ):
        raise ValueError("Invalid Parquet schema or count")
    rows = tuple(map(_minute, table.to_pylist()))
    _check_cutoff(rows, cutoff)
    if part.quality is not None:
        q = part.quality
        if q.expected_minutes != part.rows + len(req.gaps) or (q.status == "REVIEW") != bool(
            q.warnings
        ):
            raise ValueError("Checkpoint quality integrity mismatch")
    elif req.gaps:
        raise ValueError("Missing gap classification")
    return part, table, rows


def _directory(root, name):
    _reject_redirect(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    _reject_redirect(path)
    return path


def _publish(path, files, verify):
    stage = Path(tempfile.mkdtemp(dir=path.parent, prefix=".pending-"))
    try:
        for name, data in files.items():
            (stage / name).write_bytes(data)
        verify(stage)
        _reject_redirect(path)
        if path.exists():
            raise FileExistsError(path)
        os.rename(stage, path)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _checkpoint(path, req, rows, cutoff):
    _check_cutoff(rows, cutoff)
    audit = req.audit(rows, cutoff)
    if (
        audit.errors
        or audit.valid_minutes != len(rows)
        or audit.expected_minutes != len(rows) + len(req.gaps)
    ):
        raise ValueError(f"Session failed history audit: {audit.status}")
    quality = RecordedQuality(
        audit_version=AUDIT_VERSION,
        status=audit.status,
        expected_minutes=audit.expected_minutes,
        warnings=audit.warnings,
    )
    buffer = pa.BufferOutputStream()
    pq.write_table(_table(rows), buffer, compression="zstd")
    body = buffer.getvalue().to_pybytes()
    part = Part(request=req, sha256=_digest(body), rows=len(rows), quality=quality)

    def verify(stage):
        saved, _, restored = _read(stage, req, cutoff)
        if part != saved or restored != rows:
            raise ValueError("Inexact checkpoint round trip")

    _publish(path, {"minutes.parquet": body, "part.json": _encode(part)}, verify)
    return part


def ingest(
    root: Path, requests: tuple[Request, ...], client: MockClient, *, as_of: datetime, now_ms: int
) -> str:
    """Submit the complete desired roster. One simulated clock tick per call, no retries."""
    if type(client) is not MockClient:
        raise ValueError("Mock client required")
    plan = _plan(requests, as_of)
    parts = []
    for req in plan:
        path = _directory(root, _digest(_encode(req)))
        if path.exists():
            part, _, _ = _read(path, req, as_of)
        else:
            day, symbol = req.key
            rows = client.history(symbol, day, day, now_ms)
            part = _checkpoint(path, req, rows, as_of)
        parts.append(part)

    manifest = _encode(Snapshot(as_of=as_of, parts=tuple(parts)))
    version = _digest(manifest)
    target = _directory(root, "v-" + version)

    def verify(path):
        if _safe_path(path, "manifest.json").read_bytes() != manifest:
            raise ValueError("Manifest integrity mismatch")

    if target.exists():
        verify(target)
    else:
        _publish(target, {"manifest.json": manifest}, verify)
    return version


def _verified_snapshot(root: Path, version: str):
    """Share the same manifest and partition verification across archive readers."""
    if not re.fullmatch("[0-9a-f]{64}", version):
        raise ValueError("Invalid version")
    _reject_redirect(root)
    raw = _safe_path(root, f"v-{version}/manifest.json").read_bytes()
    if _digest(raw) != version:
        raise ValueError("Manifest integrity mismatch")
    snapshot = Snapshot.model_validate_json(raw)
    plan = _plan((p.request for p in snapshot.parts), snapshot.as_of, verify_only=True)
    tables = []
    for req, expected in zip(plan, snapshot.parts, strict=True):
        part, table, _ = _read(root / _digest(_encode(req)), req, snapshot.as_of)
        if part != expected:
            raise ValueError("Snapshot partition mismatch")
        tables.append(table)
    return snapshot, tables


def recorded_parts(root: Path, version: str) -> tuple[Part, ...]:
    """Original verified findings. Legacy parts have no recorded assessment."""
    snapshot, _ = _verified_snapshot(root, version)
    return snapshot.parts


def query(root: Path, version: str, *, as_of: datetime) -> tuple[HistoricalMinute, ...]:
    """Read a pinned version. Retrieval is the earliest evidence of availability."""
    if as_of.utcoffset() is None:
        raise ValueError("Expected aware query time")
    _, tables = _verified_snapshot(root, version)
    return _visible(tables, as_of)


def query_for_backtest(root: Path, version: str, *, expected: tuple[Request, ...], as_of: datetime):
    """Require a complete, visible roster and both original and current CLEAN assessments."""
    snapshot, tables = _verified_snapshot(root, version)
    if as_of.utcoffset() is None or as_of < snapshot.as_of:
        raise ValueError("Snapshot unavailable at backtest cutoff")
    plan = _plan(expected, snapshot.as_of)
    if plan != [p.request for p in snapshot.parts]:
        raise ValueError("Snapshot differs from expected roster")
    for part, table in zip(snapshot.parts, tables, strict=True):
        if part.quality is None or part.quality.status != "CLEAN":
            raise ValueError("Recorded CLEAN assessment required")
        rows = tuple(map(_minute, table.to_pylist()))
        if part.request.audit(rows, snapshot.as_of).status != "CLEAN":
            raise ValueError("Current CLEAN assessment required")
    return _visible(tables, as_of)


def _visible(tables, as_of):
    with duckdb.connect(":memory:") as db:
        db.execute("SET TimeZone='UTC'")
        db.register("minutes", pa.concat_tables(tables))
        result = db.execute(
            'SELECT * FROM minutes WHERE retrieved_at <= ? ORDER BY instrument_id, "start"',
            [as_of],
        )
        names = [field[0] for field in result.description]
        return tuple(_minute(dict(zip(names, row, strict=True))) for row in result.fetchall())
