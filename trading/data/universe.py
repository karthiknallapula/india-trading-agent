"""Reference-only historical membership. No prices, survivor list or execution authority."""

import hashlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from trading.domain import (
    Direction,
    Eligibility,
    EligibilitySnapshot,
    Instrument,
    InstrumentStatus,
    MarketSession,
    Provenance,
    RightsStatus,
    SegmentKind,
    SourceKind,
    SourceRecord,
)
from trading.domain.common import Identifier, Model, UtcTimestamp

from .synthetic import LIFECYCLE, SOURCE_ARTIFACT_ID, SyntheticDataset, source_specification


class TradingChange(Model):
    """Synthetic status notice. Suspension lasts until an explicit resumption."""

    instrument_id: Identifier
    effective_from: UtcTimestamp
    available_at: UtcTimestamp
    state: Literal["SUSPENDED", "RESUMED", "DELISTED"]
    provenance: Provenance


@dataclass(frozen=True, slots=True)
class Member:
    instrument_id: str
    symbol: str
    first_effective_at: datetime
    state: Literal["ACTIVE", "SUSPENDED", "DELISTED", "UNKNOWN"]
    directions: tuple[Direction, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Universe:
    session_id: str
    as_of: datetime
    provenance: Provenance
    members: tuple[Member, ...]

    @property
    def listed(self) -> tuple[str, ...]:
        return tuple(m.instrument_id for m in self.members if m.state in ("ACTIVE", "SUSPENDED"))

    def eligible(self, direction: Direction) -> tuple[str, ...]:
        if type(direction) is not Direction:
            raise ValueError("Expected a research direction")
        return tuple(m.instrument_id for m in self.members if direction in m.directions)


@dataclass(frozen=True, slots=True)
class SelectionAudit:
    missing: tuple[str, ...]
    unexpected: tuple[str, ...]
    unresolved: tuple[str, ...]

    @property
    def matches(self) -> bool:
        return not (self.missing or self.unexpected or self.unresolved)


def audit_selection(
    snapshot: Universe, direction: Direction, selected: tuple[str, ...]
) -> SelectionAudit:
    """Compare a supplied pre-ranking list with all directionally eligible reference IDs."""
    if (
        type(selected) is not tuple
        or any(type(k) is not str or not k.startswith("syn:") for k in selected)
        or len(set(selected)) != len(selected)
    ):
        raise ValueError("Expected unique synthetic IDs")
    expected = set(snapshot.eligible(direction))
    actual = set(selected)
    unknown = tuple(
        m.instrument_id
        for m in snapshot.members
        if m.state == "UNKNOWN"
        or (
            m.state == "ACTIVE"
            and ("MISSING_ELIGIBILITY" in m.reasons or f"{direction.value}_UNKNOWN" in m.reasons)
        )
    )
    return SelectionAudit(
        tuple(sorted(expected - actual)), tuple(sorted(actual - expected)), unknown
    )


@dataclass(frozen=True, slots=True)
class RosterDiff:
    missing: tuple[str, ...]
    added: tuple[str, ...]
    renamed: tuple[tuple[str, str, str], ...]
    reused: tuple[tuple[str, str, str], ...]


def compare_rosters(historical: Universe, later: Universe) -> RosterDiff:
    """Retrospective diagnostics only. Never pass later membership into reconstruction."""
    if historical.as_of >= later.as_of or historical.provenance != later.provenance:
        raise ValueError("Expected chronological snapshots of the same synthetic source")

    def index(snapshot):
        if any(m.state == "UNKNOWN" for m in snapshot.members):
            raise ValueError("Unresolved membership prevents a complete comparison")
        return {m.instrument_id: m.symbol for m in snapshot.members if m.state != "DELISTED"}

    old, new = index(historical), index(later)
    by_symbol = {v: k for k, v in new.items()}
    return RosterDiff(
        tuple(sorted(old.keys() - new.keys())),
        tuple(sorted(new.keys() - old.keys())),
        tuple((k, old[k], new[k]) for k in sorted(old.keys() & new.keys()) if old[k] != new[k]),
        tuple(
            sorted(
                (s, k, by_symbol[s]) for k, s in old.items() if s in by_symbol and k != by_symbol[s]
            )
        ),
    )


def _source(data, opened):
    src = SourceRecord.model_validate(data.source)
    if (
        src.kind != SourceKind.SYNTHETIC
        or src.rights_status != RightsStatus.PERMITTED
        or src.retrieved_at > opened
        or src.seed is None
        or src.generator_id != "nse-fictional-intraday"
        or data.source_spec != source_specification(src.seed, src.generator_version)
        or hashlib.sha256(data.source_spec).hexdigest() != src.source_sha256
    ):
        raise ValueError("Expected a permitted synthetic source known at open")
    return Provenance(
        source_id=src.source_id,
        source_kind=src.kind,
        artifact_id=SOURCE_ARTIFACT_ID,
        sha256=src.source_sha256,
    )


def _facts(records, kind, at, prov):
    """Version an effective boundary by publication time. Never reveal future identities."""
    groups = defaultdict(dict)
    for row in records:
        if type(row) is not kind:
            raise ValueError("Invalid reference type")
        if row.available_at > at or row.effective_from > at:
            continue
        fact = kind.model_validate(row)
        if fact.provenance != prov or not fact.instrument_id.startswith("syn:"):
            raise ValueError("Mismatched reference provenance or identity")
        bucket = groups[fact.instrument_id]
        key = fact.effective_from, fact.available_at
        if key in bucket:
            raise ValueError("Ambiguous publication")
        bucket[key] = fact
    result = {}
    for key, bucket in groups.items():
        latest = {}
        for effective, published in sorted(bucket):
            latest[effective] = bucket[effective, published]
        result[key] = tuple(latest.values())
    return result


def _resolve(records, changes, at, lifecycle):
    if lifecycle and records[0].status == InstrumentStatus.INACTIVE:
        raise ValueError("Delisting without a prior listing")
    first = records[0].effective_from
    state = "ACTIVE"
    end = None
    for rec in records:
        if end is not None:
            raise ValueError("Delisted identity cannot be reused")
        if lifecycle and rec.status == InstrumentStatus.INACTIVE:
            end = rec.effective_from
    for notice in changes:
        if notice.effective_from < first or (end is not None and notice.effective_from >= end):
            raise ValueError("Notice outside listing lifetime")
        if notice.state == "DELISTED":
            end = notice.effective_from
            if records[-1].effective_from >= end:
                raise ValueError("Delisted identity cannot be reused")
        elif notice.state == "SUSPENDED" and state == "ACTIVE":
            state = "SUSPENDED"
        elif notice.state == "RESUMED" and state == "SUSPENDED":
            state = "ACTIVE"
        else:
            raise ValueError("Invalid suspension sequence")
    last = records[-1]
    if end is not None:
        return "DELISTED"
    if last.status != InstrumentStatus.ACTIVE or not last.known_and_effective(at, at):
        return "UNKNOWN"
    return state


def _snapshot(data, changes, at, prov):
    instruments = _facts(data.instruments, Instrument, at, prov)
    permissions = _facts(data.eligibility, EligibilitySnapshot, at, prov)
    notices = _facts(changes, TradingChange, at, prov)
    if not instruments:
        raise ValueError("No visible instrument reference")
    if notices.keys() - instruments.keys():
        raise ValueError("Notice for unknown instrument")
    result = {}
    symbols = set()
    for key, history in instruments.items():
        inst = history[-1]
        state = _resolve(
            history, notices.get(key, ()), at, data.source.generator_version == LIFECYCLE
        )
        if state != "DELISTED":
            if inst.symbol in symbols:
                raise ValueError("Ambiguous listed symbol")
            symbols.add(inst.symbol)
        facts = permissions.get(key, ())
        permission = facts[-1] if facts else None
        result[key] = (inst, history[0].effective_from, state, permission)
    return result


def reconstruct(
    data: SyntheticDataset,
    session_id: str,
    as_of: datetime,
    *,
    changes: tuple[TradingChange, ...] = (),
) -> Universe:
    """Return opening and decision-time eligibility before ranking or data-quality filters."""
    if type(as_of) is not datetime or as_of.utcoffset() is None:
        raise ValueError("Expected an aware decision time")
    if not isinstance(data, SyntheticDataset):
        raise ValueError("Synthetic reference data required")
    if type(changes) is not tuple:
        raise ValueError("Expected an immutable notice history")
    t = as_of.astimezone(UTC)
    sessions = [s for s in data.sessions if s.session_id == session_id and s.available_at <= t]
    if len(sessions) != 1:
        raise ValueError("Expected one known session")
    day = MarketSession.model_validate(sessions[0])
    if (
        day.open_at is None
        or day.available_at > day.open_at
        or not any(
            s.kind == SegmentKind.CONTINUOUS and s.open_at <= t < s.close_at for s in day.segments
        )
    ):
        raise ValueError("Expected a known continuous trading session")
    opened = day.open_at
    prov = _source(data, opened)
    if day.provenance != prov:
        raise ValueError("Session provenance mismatch")
    opening = _snapshot(data, changes, opened, prov)
    now = _snapshot(data, changes, t, prov)
    members = []
    for key, (inst, listed_at, state, permission) in sorted(now.items()):
        problems = []
        if state != "ACTIVE":
            problems.append(state)
        before = opening.get(key)
        if before is None or before[2] != "ACTIVE":
            problems.append("UNAVAILABLE_AT_OPEN")
        elif before[0].symbol != inst.symbol or before[0].series != inst.series:
            problems.append("REFERENCE_CHANGED")
        if (
            permission is None
            or not permission.known_and_effective(t, t)
            or (
                before is not None
                and (before[3] is None or not before[3].known_and_effective(opened, opened))
            )
        ):
            problems.append("MISSING_ELIGIBILITY")
        if inst.series != "EQ":
            problems.append("UNSUPPORTED_SERIES")
        if inst.split_factor is not None and inst.effective_from == opened:
            problems.append("SPLIT_BOUNDARY")
        directions = []
        if not problems:
            for direction in Direction:
                if (
                    before[3]
                    and before[3].permits_research(direction, opened, opened)
                    and permission
                    and permission.permits_research(direction, t, t)
                ):
                    directions.append(direction)
                else:
                    values = (
                        (before[3].long, permission.long)
                        if direction is Direction.LONG
                        else (
                            before[3].short,
                            before[3].short_research_screen,
                            permission.short,
                            permission.short_research_screen,
                        )
                    )
                    reason = "UNKNOWN" if Eligibility.UNKNOWN in values else "NOT_ELIGIBLE"
                    problems.append(f"{direction.value}_{reason}")
        members.append(
            Member(key, inst.symbol, listed_at, state, tuple(directions), tuple(problems))
        )
    return Universe(session_id, t, prov, tuple(members))
