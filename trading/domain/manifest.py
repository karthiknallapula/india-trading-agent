"""Datasets and provenance declarations; no network or storage I/O."""

from enum import StrEnum
from pathlib import PurePosixPath
from typing import Self
from urllib.parse import urlsplit

from pydantic import field_validator, model_validator

from .common import (
    Count,
    Identifier,
    Model,
    NonEmpty,
    PositiveCount,
    Sha256,
    SourceKind,
    UtcTimestamp,
)


class RightsStatus(StrEnum):
    PERMITTED = "PERMITTED"
    UNCLEAR = "UNCLEAR"
    DENIED = "DENIED"


class SourceRecord(Model):
    source_id: Identifier
    kind: SourceKind
    retrieved_at: UtcTimestamp
    source_sha256: Sha256
    source_url: str | None = None
    generator_id: Identifier | None = None
    generator_version: Identifier | None = None
    seed: Count | None = None
    rights_status: RightsStatus
    terms_reference: NonEmpty

    @model_validator(mode="after")
    def validate_origin(self) -> Self:
        if self.kind is SourceKind.SYNTHETIC:
            if (
                self.generator_id is None
                or self.generator_version is None
                or self.seed is None
                or self.source_url is not None
            ):
                raise ValueError(
                    "Synthetic inputs require generator/version/seed and no source URL"
                )
        else:
            url = urlsplit(self.source_url or "")
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError("Public reference origin requires an HTTPS source URL")
            if any(x is not None for x in (self.generator_id, self.generator_version, self.seed)):
                raise ValueError("Reference sources must not claim to be synthetic")
        return self


class DatasetArtifact(Model):
    artifact_id: Identifier
    revision: Count
    relative_path: NonEmpty
    sha256: Sha256
    row_count: Count

    @field_validator("relative_path")
    @classmethod
    def safe_relative_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (
            path.is_absolute()
            or "\\" in value
            or ":" in value
            or any(part in ("", ".", "..") for part in value.split("/"))
        ):
            raise ValueError("Artifact path must be a safe relative POSIX path")
        return value


class DatasetManifest(Model):
    dataset_id: Identifier
    artifact_version: Identifier
    sources: tuple[SourceRecord, ...]
    artifacts: tuple[DatasetArtifact, ...]
    coverage_start: UtcTimestamp
    coverage_end: UtcTimestamp
    coverage_note: NonEmpty
    available_at_convention: NonEmpty
    interval_sec: PositiveCount | None = None
    total_rows: Count

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        if self.coverage_end <= self.coverage_start:
            raise ValueError("Dataset coverage must be a positive interval")
        if not self.sources or not self.artifacts:
            raise ValueError("Manifest requires sources and artifacts")
        for values in (
            tuple(source.source_id for source in self.sources),
            tuple(artifact.artifact_id for artifact in self.artifacts),
            tuple(artifact.relative_path for artifact in self.artifacts),
        ):
            if len(set(values)) != len(values):
                raise ValueError("Duplicate manifest source or artifact identity/path")
        if sum(artifact.row_count for artifact in self.artifacts) != self.total_rows:
            raise ValueError("Artifact row counts do not reconcile to manifest total")
        if (
            self.interval_sec is not None
            and self.interval_sec < 86400
            and any(source.kind != SourceKind.SYNTHETIC for source in self.sources)
        ):
            raise ValueError("M1 intraday datasets must be synthetic")
        return self

    @property
    def rights_permit_use(self) -> bool:
        """A necessary, not sufficient, publication condition. Unclear rights fail closed."""
        return all(source.rights_status == RightsStatus.PERMITTED for source in self.sources)
