"""Versioned offline-first domain contracts.

Models have no broker, filesystem, model API or network access. The data layer
must additionally validate mappings, calendar membership and dataset integrity.
"""

from .common import Provenance, ReplayContext, SourceKind
from .manifest import DatasetArtifact, DatasetManifest, RightsStatus, SourceRecord
from .market import Candle, EventKind, MarketEvent, QualityFlag, VolumeSemantics
from .reference import (
    Direction,
    Eligibility,
    EligibilitySnapshot,
    Instrument,
    InstrumentStatus,
    MarketSession,
    SegmentKind,
    SessionKind,
    SessionSegment,
)

__all__ = [
    "Candle",
    "DatasetArtifact",
    "DatasetManifest",
    "Direction",
    "Eligibility",
    "EligibilitySnapshot",
    "EventKind",
    "Instrument",
    "InstrumentStatus",
    "MarketEvent",
    "MarketSession",
    "Provenance",
    "QualityFlag",
    "ReplayContext",
    "RightsStatus",
    "SegmentKind",
    "SessionKind",
    "SessionSegment",
    "SourceKind",
    "SourceRecord",
    "VolumeSemantics",
]
