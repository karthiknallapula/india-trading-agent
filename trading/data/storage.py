"""Verified immutable synthetic datasets, partitioned Parquet, and DuckDB as-of queries."""

import hashlib
import os
import shutil
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Context, Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from trading.domain import (
    Candle,
    DatasetArtifact,
    DatasetManifest,
    EligibilitySnapshot,
    Instrument,
    MarketSession,
    Provenance,
    QualityFlag,
    ReplayContext,
    SourceKind,
)
from trading.domain.common import Model

from .synthetic import INTERVAL_SEC, SyntheticDataset, canonical_json, run_name
from .validation import candle_key, select_as_of, usable, validate_dataset

DATASET_ID = "synthetic-nse-v1"
PRICE_TYPE = pa.decimal128(18, 4)
TIMESTAMP = pa.timestamp("us", tz="UTC")
CANDLE_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int32(), nullable=False),
        pa.field("instrument_id", pa.string(), nullable=False),
        pa.field("session_id", pa.string(), nullable=False),
        pa.field("trade_date", pa.date32(), nullable=False),
        pa.field("interval_sec", pa.int32(), nullable=False),
        pa.field("start_at", TIMESTAMP, nullable=False),
        pa.field("end_at", TIMESTAMP, nullable=False),
        pa.field("available_at", TIMESTAMP, nullable=False),
        pa.field("open", PRICE_TYPE, nullable=False),
        pa.field("high", PRICE_TYPE, nullable=False),
        pa.field("low", PRICE_TYPE, nullable=False),
        pa.field("close", PRICE_TYPE, nullable=False),
        pa.field("volume", pa.int64(), nullable=False),
        pa.field("revision", pa.int64(), nullable=False),
        pa.field("is_complete", pa.bool_(), nullable=False),
        pa.field("quality_flags", pa.list_(pa.string()), nullable=False),
        pa.field("scope_id", pa.string(), nullable=False),
        pa.field("run_id", pa.string(), nullable=False),
        pa.field("trace_id", pa.string(), nullable=False),
        pa.field("recorded_at", TIMESTAMP, nullable=False),
        pa.field("source_id", pa.string(), nullable=False),
        pa.field("source_kind", pa.string(), nullable=False),
        pa.field("source_artifact_id", pa.string(), nullable=False),
        pa.field("source_sha256", pa.string(), nullable=False),
    ]
)


class ReferenceBundle(Model):
    instruments: tuple[Instrument, ...]
    eligibility: tuple[EligibilitySnapshot, ...]
    sessions: tuple[MarketSession, ...]


def _hash_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def exact_price(value: Decimal) -> Decimal:
    """Parquet representation must not round or silently truncate prices."""
    try:
        quantized = value.quantize(Decimal("0.0001"), context=Context(prec=18))
    except InvalidOperation as exc:
        raise ValueError("Price cannot be represented as decimal128(18,4)") from exc
    if quantized != value or not Decimal("0") < quantized < Decimal("100000000000000"):
        raise ValueError("Price exceeds exact decimal128(18,4) range/scale")
    return quantized


def _row(candle: Candle, trade_date: date) -> dict:
    context, source = candle.context, candle.provenance
    row = dict(
        schema_version=candle.schema_version,
        instrument_id=candle.instrument_id,
        session_id=context.session_id,
        trade_date=trade_date,
        interval_sec=candle.interval_sec,
        start_at=candle.start_at,
        end_at=candle.end_at,
        available_at=candle.available_at,
        open=exact_price(candle.open),
        high=exact_price(candle.high),
        low=exact_price(candle.low),
        close=exact_price(candle.close),
        volume=candle.volume,
        revision=candle.revision,
        is_complete=candle.is_complete,
        quality_flags=[flag.value for flag in candle.quality_flags],
        scope_id=context.scope_id,
        run_id=context.run_id,
        trace_id=context.trace_id,
        recorded_at=context.recorded_at,
        source_id=source.source_id,
        source_kind=source.source_kind.value,
        source_artifact_id=source.artifact_id,
        source_sha256=source.sha256,
    )
    return row


def _candle(row: dict) -> Candle:
    return Candle(
        schema_version=row["schema_version"],
        instrument_id=row["instrument_id"],
        interval_sec=row["interval_sec"],
        start_at=row["start_at"],
        end_at=row["end_at"],
        available_at=row["available_at"],
        open=row["open"],
        high=row["high"],
        low=row["low"],
        close=row["close"],
        volume=row["volume"],
        revision=row["revision"],
        is_complete=row["is_complete"],
        quality_flags=tuple(QualityFlag(flag) for flag in row["quality_flags"]),
        context=ReplayContext(
            session_id=row["session_id"],
            scope_id=row["scope_id"],
            run_id=row["run_id"],
            trace_id=row["trace_id"],
            recorded_at=row["recorded_at"],
        ),
        provenance=Provenance(
            source_id=row["source_id"],
            source_kind=SourceKind(row["source_kind"]),
            artifact_id=row["source_artifact_id"],
            sha256=row["source_sha256"],
        ),
    )


def _artifact(stage: Path, identifier: str, relative_path: str, rows: int) -> DatasetArtifact:
    return DatasetArtifact(
        artifact_id=identifier,
        revision=0,
        relative_path=relative_path,
        sha256=_hash_file(stage / relative_path),
        row_count=rows,
    )


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _sort_candles(candles: tuple[Candle, ...]) -> tuple[Candle, ...]:
    return tuple(sorted(candles, key=lambda c: (candle_key(c), c.revision)))


def _reject_redirect(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise ValueError("Symlinks and junctions are not allowed in dataset paths")


def publish_dataset(root: Path, dataset: SyntheticDataset) -> Path:
    """Single-host offline publish: validate staged version, atomically rename, never overwrite."""
    coverage = validate_dataset(dataset)
    version = run_name(dataset.source.seed, dataset.source.generator_version)
    parent = root / DATASET_ID
    target = parent / version
    for directory in (root, parent, target):
        _reject_redirect(directory)
    parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"Immutable dataset already exists: {target}")
    stage = Path(tempfile.mkdtemp(prefix=".staging-", dir=parent))
    try:
        artifacts = []
        _write(stage / "raw/generator.json", dataset.source_spec)
        artifacts.append(_artifact(stage, "generator-spec", "raw/generator.json", 1))
        refs = ReferenceBundle(
            instruments=dataset.instruments,
            eligibility=dataset.eligibility,
            sessions=dataset.sessions,
        )
        _write(stage / "reference/reference.json", canonical_json(refs.model_dump(mode="json")))
        ref_count = len(refs.instruments) + len(refs.eligibility) + len(refs.sessions)
        artifacts.append(_artifact(stage, "reference", "reference/reference.json", ref_count))
        date_by_session = {session.session_id: session.trade_date for session in dataset.sessions}
        partitions = defaultdict(list)
        for candle in _sort_candles(dataset.candles):
            trade_date = date_by_session[candle.context.session_id]
            partitions[trade_date].append(_row(candle, trade_date))
        for trade_date, rows in sorted(partitions.items()):
            relative = (
                f"normalized/interval_sec={INTERVAL_SEC}/trade_date={trade_date}/part-000.parquet"
            )
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            table = pa.Table.from_pylist(rows, schema=CANDLE_SCHEMA)
            pq.write_table(table, path, compression="zstd")
            artifacts.append(_artifact(stage, f"candles-{trade_date}", relative, len(rows)))
        manifest = DatasetManifest(
            dataset_id=DATASET_ID,
            artifact_version=version,
            sources=(dataset.source,),
            artifacts=tuple(artifacts),
            coverage_start=min(c.start_at for c in dataset.candles),
            coverage_end=max(c.end_at for c in dataset.candles),
            coverage_note=(
                f"Fictional: expected={coverage.expected_slots}, "
                f"observed={coverage.observed_slots}, "
                f"missing={len(coverage.missing)}, incomplete={len(coverage.incomplete)}, "
                f"suspect={len(coverage.suspect)}. Total rows include spec, reference and candles."
            ),
            available_at_convention="Recorded synthetic publication time; latest known revision",
            interval_sec=INTERVAL_SEC,
            total_rows=sum(a.row_count for a in artifacts),
        )
        _write(stage / "manifest.json", canonical_json(manifest.model_dump(mode="json")))
        loaded, _ = load_dataset(stage)
        if (
            loaded.source_spec != dataset.source_spec
            or loaded.source != dataset.source
            or loaded.instruments != dataset.instruments
            or loaded.eligibility != dataset.eligibility
            or loaded.sessions != dataset.sessions
            or _sort_candles(loaded.candles) != _sort_candles(dataset.candles)
        ):
            raise ValueError("Staged dataset did not round-trip exactly")
        _reject_redirect(target)
        if target.exists():
            raise FileExistsError(f"Immutable dataset already exists: {target}")
        os.rename(stage, target)
        return target
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _safe_path(root: Path, relative: str) -> Path:
    # The caller chooses the root. Check it and all components before resolving.
    part = Path(relative)
    if part.anchor or ".." in part.parts:
        raise ValueError("Artifact outside dataset root")
    current = root
    try:
        _reject_redirect(root)
        resolved_root = root.resolve(strict=True)
        for component in part.parts:
            current /= component
            _reject_redirect(current)
        resolved = current.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Artifact missing or unresolvable") from exc
    if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
        raise ValueError("Artifact missing or outside dataset root")
    return resolved


def _by_instrument(records):
    """Group verified records without selecting revisions or filtering quality."""
    groups = defaultdict(list)
    for record in records:
        groups[record.instrument_id].append(record)
    return MappingProxyType({key: tuple(rows) for key, rows in groups.items()})


@dataclass(frozen=True, slots=True, init=False)
class FrozenFeed:
    """An immutable in-memory copy of one verified synthetic artifact."""

    dataset: SyntheticDataset
    manifest: DatasetManifest
    digest: str
    _candles: MappingProxyType[str, tuple[Candle, ...]] = field(repr=False, compare=False)
    _instruments: MappingProxyType[str, tuple[Instrument, ...]] = field(repr=False, compare=False)

    def __init__(self, path: Path):
        data, manifest = load_dataset(path)
        digest = manifest_digest(path)
        if digest != hashlib.sha256(canonical_json(manifest.model_dump(mode="json"))).hexdigest():
            raise ValueError("Manifest changed during load")
        object.__setattr__(self, "dataset", data)
        object.__setattr__(self, "manifest", manifest)
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "_candles", _by_instrument(data.candles))
        object.__setattr__(self, "_instruments", _by_instrument(data.instruments))

    def candle_history(self, instrument_id: str) -> tuple[Candle, ...]:
        """All revisions. Callers must still apply their own visibility cutoff."""
        return self._candles.get(instrument_id, ())

    def instrument_history(self, instrument_id: str) -> tuple[Instrument, ...]:
        return self._instruments.get(instrument_id, ())


def manifest_digest(path: Path | FrozenFeed):
    if isinstance(path, FrozenFeed):
        return path.digest
    return _hash_file(_safe_path(path, "manifest.json"))


def load_dataset(path: Path | FrozenFeed) -> tuple[SyntheticDataset, DatasetManifest]:
    """Fail closed on missing, corrupt, malformed or inconsistent artifacts."""
    if isinstance(path, FrozenFeed):
        return path.dataset, path.manifest
    manifest = DatasetManifest.model_validate_json(_safe_path(path, "manifest.json").read_bytes())
    if (
        manifest.dataset_id != DATASET_ID
        or manifest.interval_sec != INTERVAL_SEC
        or len(manifest.sources) != 1
        or not manifest.rights_permit_use
        or manifest.artifact_version
        != run_name(manifest.sources[0].seed, manifest.sources[0].generator_version)
    ):
        raise ValueError("Unexpected dataset identity or source rights")
    spec = None
    refs = None
    candles = []
    observed_dates = set()
    observed_partition_dates: dict[str, date] = {}
    for artifact in manifest.artifacts:
        file = _safe_path(path, artifact.relative_path)
        if artifact.revision != 0 or _hash_file(file) != artifact.sha256:
            raise ValueError(f"Artifact hash/revision mismatch: {artifact.artifact_id}")
        if (
            artifact.artifact_id == "generator-spec"
            and artifact.relative_path == "raw/generator.json"
        ):
            if artifact.row_count != 1:
                raise ValueError("Source spec row count mismatch")
            spec = file.read_bytes()
        elif (
            artifact.artifact_id == "reference"
            and artifact.relative_path == "reference/reference.json"
        ):
            refs = ReferenceBundle.model_validate_json(file.read_bytes())
            if artifact.row_count != len(refs.instruments) + len(refs.eligibility) + len(
                refs.sessions
            ):
                raise ValueError("Reference row count mismatch")
        elif artifact.artifact_id.startswith("candles-"):
            trade_date = date.fromisoformat(artifact.artifact_id.removeprefix("candles-"))
            expected_path = (
                f"normalized/interval_sec={INTERVAL_SEC}/trade_date={trade_date}/part-000.parquet"
            )
            if artifact.relative_path != expected_path or trade_date in observed_dates:
                raise ValueError("Unexpected or duplicate candle partition")
            observed_dates.add(trade_date)
            table = pq.ParquetFile(file).read()
            if not table.schema.equals(CANDLE_SCHEMA) or table.num_rows != artifact.row_count:
                raise ValueError("Parquet schema or row count mismatch")
            for row in table.to_pylist():
                if row["trade_date"] != trade_date:
                    raise ValueError("Candle partition date mismatch")
                candle = _candle(row)
                observed_partition_dates[candle.context.trace_id] = trade_date
                candles.append(candle)
        else:
            raise ValueError("Unexpected dataset artifact")
    if spec is None or refs is None or not candles:
        raise ValueError("Incomplete dataset artifacts")
    dataset = SyntheticDataset(
        spec, manifest.sources[0], refs.instruments, refs.eligibility, refs.sessions, tuple(candles)
    )
    validate_dataset(dataset)
    by_session = {session.session_id: session.trade_date for session in dataset.sessions}
    if any(
        observed_partition_dates[c.context.trace_id] != by_session[c.context.session_id]
        for c in dataset.candles
    ):
        raise ValueError("Partition date does not match session calendar")
    if manifest.coverage_start != min(c.start_at for c in candles) or manifest.coverage_end != max(
        c.end_at for c in candles
    ):
        raise ValueError("Manifest coverage boundaries mismatch")
    return dataset, manifest


def query_as_of(
    path: Path | FrozenFeed,
    decision_as_of: datetime,
    instrument_id: str | None = None,
    *,
    start_at: datetime | None = None,
) -> tuple[Candle, ...]:
    """Verified snapshot read. Select latest *known* revision before quality filtering."""
    if decision_as_of.utcoffset() is None or (start_at and start_at.utcoffset() is None):
        raise ValueError("Query timestamps must be timezone-aware")
    if isinstance(path, FrozenFeed):
        candles = (
            path.dataset.candles if instrument_id is None else path.candle_history(instrument_id)
        )
        return tuple(
            c
            for c in select_as_of(candles, decision_as_of, instrument_id)
            if start_at is None or c.start_at >= start_at
        )
    _, manifest = load_dataset(path)
    files = [
        str(_safe_path(path, artifact.relative_path))
        for artifact in manifest.artifacts
        if artifact.artifact_id.startswith("candles-")
    ]
    decision = decision_as_of.astimezone(UTC)
    start = start_at.astimezone(UTC) if start_at else None
    with duckdb.connect(":memory:") as db:
        db.execute("SET TimeZone='UTC'")
        db.read_parquet(files, hive_partitioning=False).create_view("verified_candles")
        result = db.execute(
            """
            WITH known AS (
                SELECT *, row_number() OVER (
                    PARTITION BY instrument_id, session_id, interval_sec, start_at
                    ORDER BY revision DESC
                ) AS revision_rank
                FROM verified_candles
                WHERE end_at <= ? AND available_at <= ?
                  AND (? IS NULL OR instrument_id = ?)
                  AND (? IS NULL OR start_at >= ?)
            )
            SELECT * EXCLUDE (revision_rank) FROM known WHERE revision_rank = 1
            ORDER BY instrument_id, session_id, interval_sec, start_at
            """,
            [decision, decision, instrument_id, instrument_id, start, start],
        )
        names = [column[0] for column in result.description]
        candles = tuple(_candle(dict(zip(names, row, strict=True))) for row in result.fetchall())
    return tuple(candle for candle in candles if usable(candle))
