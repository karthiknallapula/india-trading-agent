"""Offline review of separately pinned reference evidence for the fixed history pilot."""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from trading.domain.common import Model, SourceKind, UtcTimestamp
from trading.domain.encoding import canonical_json
from trading.domain.manifest import RightsStatus, SourceRecord
from trading.domain.reference import (
    IST,
    Instrument,
    InstrumentStatus,
    MarketSession,
    SegmentKind,
    SessionKind,
)

from .analytics_reader import __main__ as reader
from .connectivity.scope import CLOSE, DAYS, OPEN
from .storage import exact_price


class ReferenceBundle(Model):
    as_of: UtcTimestamp
    sources: tuple[SourceRecord, ...]
    sessions: tuple[MarketSession, ...]
    instruments: tuple[Instrument, ...]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def _verify_sources(bundle, directory):
    sources = {}
    used = set()
    for src in bundle.sources:
        if (
            src.source_id in sources
            or src.kind != SourceKind.PUBLIC_REFERENCE
            or src.rights_status != RightsStatus.PERMITTED
            or src.retrieved_at > bundle.as_of
        ):
            raise ValueError("Invalid source")
        path = directory / src.source_sha256
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError("Missing evidence")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != src.source_sha256:
                raise ValueError("Evidence mismatch")
        sources[src.source_id] = src

    for record in (*bundle.sessions, *bundle.instruments):
        prov = record.provenance
        src = sources.get(prov.source_id)
        if (
            src is None
            or prov.source_kind != src.kind
            or prov.sha256 != src.source_sha256
            or prov.artifact_id != src.source_id
            or record.available_at > src.retrieved_at
        ):
            raise ValueError("Invalid provenance")
        used.add(prov.source_id)
    if used != sources.keys():
        raise ValueError("Unused source")
    return sources


def _regular_session(day, sessions, opening, closing):
    matches = [s for s in sessions if s.trade_date == day]
    if len(matches) != 1:
        return None
    session = matches[0]
    if (
        session.kind == SessionKind.REGULAR
        and session.available_at <= opening
        and session.open_at == opening
        and session.close_at == closing
        and len(session.segments) == 1
        and session.segments[0].kind == SegmentKind.CONTINUOUS
    ):
        return session
    return None


def review(directory: Path, expected_sha256: str) -> dict:
    """Check normalized records and bytes. No inference of publication from retrieval."""
    path = directory / "references.json"
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Unpinned bundle")
    json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    bundle = ReferenceBundle.model_validate_json(raw)
    if bundle.as_of > datetime.now(UTC) or bundle.as_of < datetime.combine(DAYS[-1], CLOSE, IST):
        raise ValueError("Invalid review cutoff")
    sources = _verify_sources(bundle, directory)
    if len({s.session_id for s in bundle.sessions}) != len(bundle.sessions) or any(
        s.trade_date not in DAYS for s in bundle.sessions
    ):
        raise ValueError("Invalid calendar scope")
    for inst in bundle.instruments:
        if (
            inst.symbol not in reader.SAMPLE
            or inst.instrument_id != inst.symbol
            or inst.isin != reader.SAMPLE[inst.symbol]
            or inst.series != "EQ"
            or inst.lot_size != 1
        ):
            raise ValueError("Invalid pilot identity")
        exact_price(inst.tick_size)

    findings = []
    covered = []
    for day in DAYS:
        opening = datetime.combine(day, OPEN, IST)
        closing = datetime.combine(day, CLOSE, IST)
        session = _regular_session(day, bundle.sessions, opening, closing)
        for symbol in reader.SAMPLE:
            slot = dict(day=day.isoformat(), symbol=symbol)
            # Count every intersecting revision before checking status or availability.
            matches = [
                inst
                for inst in bundle.instruments
                if inst.symbol == symbol
                and inst.effective_from < closing
                and (inst.effective_to is None or inst.effective_to > opening)
            ]
            if session is None:
                findings.append(dict(**slot, code="SESSION_UNVERIFIED"))
            if len(matches) != 1:
                findings.append(dict(**slot, code="AMBIGUOUS" if matches else "MISSING"))
                continue
            inst = matches[0]
            if (
                inst.status != InstrumentStatus.ACTIVE
                or not inst.known_and_effective(opening, opening)
                or (inst.effective_to is not None and inst.effective_to < closing)
            ):
                findings.append(dict(**slot, code="INSTRUMENT_UNVERIFIED"))
            elif session is not None:
                instrument_source = sources[inst.provenance.source_id]
                calendar_source = sources[session.provenance.source_id]
                covered.append(
                    dict(
                        **slot,
                        tick_size=str(exact_price(inst.tick_size)),
                        instrument_source=instrument_source.source_id,
                        calendar_source=calendar_source.source_id,
                        retrieved_by_open=max(
                            instrument_source.retrieved_at, calendar_source.retrieved_at
                        )
                        <= opening,
                    )
                )
    return dict(
        schema_version=1,
        scope="upstox-pilot-references",
        bundle_sha256=expected_sha256,
        as_of=bundle.as_of.isoformat(),
        status="BLOCKED" if findings else "REVIEW",
        expected=len(DAYS) * len(reader.SAMPLE),
        covered=covered,
        findings=findings,
        price_alignment="NOT_CHECKED",
        source_authenticity="NOT_CHECKED",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        result = review(args.directory, args.sha256)
    except (OSError, ValueError, ArithmeticError, RecursionError):
        parser.exit(2, "BLOCKED: check bundle, pin, scope, rights and source files.\n")
    print(canonical_json(result).decode(), end="")
    return 2 if result["status"] == "BLOCKED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
