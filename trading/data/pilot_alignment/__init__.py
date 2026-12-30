"""Retrospective tick checks for reconciled regular minutes only."""

import hashlib
import json
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from trading.domain.common import Identifier, Model, Sha256, UtcTimestamp
from trading.domain.manifest import SourceRecord

from .. import (
    pilot_actions,
    pilot_calendar,
    pilot_daily,
    pilot_references,
    pilot_review,
    pilot_securities,
)
from ..analytics_reader import __main__ as reader
from ..connectivity import archive
from ..connectivity.scope import DAYS
from ..history_quality import OHLCV
from ..pilot_daily.sessions import POST_SNAPSHOT
from ..pilot_daily.volume import PR_PINS, VOLUME_PIN
from ..pilot_review.aggregation import regular_sessions
from ..validation import _on_tick


class BasisRecord(Model):
    symbol: Identifier
    isin: Identifier
    day: date
    price_basis: Literal["RAW", "ADJUSTED", "UNKNOWN"]
    source_id: Identifier


class BasisBundle(Model):
    as_of: UtcTimestamp
    history_sha256: Sha256
    references_sha256: Sha256
    tick_unit: Literal["INR"]
    sources: tuple[SourceRecord, ...]
    records: tuple[BasisRecord, ...]


def _basis(directory, pin, history, references, received, reviewed_at):
    path = directory / "price_basis.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing basis")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("Unpinned basis")
    json.loads(raw.decode("utf-8"), object_pairs_hook=pilot_references._unique)
    bundle = BasisBundle.model_validate_json(raw)
    if (
        bundle.history_sha256 != history
        or bundle.references_sha256 != references["bundle_sha256"]
        or not max(received, datetime.fromisoformat(references["as_of"]))
        <= bundle.as_of
        <= reviewed_at
    ):
        raise ValueError("Basis scope or cutoff mismatch")
    sources = pilot_references.verified_sources(bundle, directory)
    if {r.source_id for r in bundle.records} != sources.keys():
        raise ValueError("Invalid basis sources")
    result = {}
    for row in bundle.records:
        key = row.symbol, row.day
        if key in result or row.day not in DAYS or reader.SAMPLE.get(row.symbol) != row.isin:
            raise ValueError("Invalid basis identity")
        if row.price_basis == "RAW" and sources[row.source_id].source_sha256 in {
            *pilot_actions.PINS.values(),
            pilot_actions.SUMMARY_PIN,
            *pilot_daily.PINS.values(),
            pilot_daily.REFERENCE_PIN,
            *PR_PINS.values(),
            VOLUME_PIN,
            POST_SNAPSHOT,
        }:
            raise ValueError("Review evidence cannot attest to raw prices")
        result[key] = row.price_basis
    return result


def review(
    report,
    reviewed_at,
    *,
    history=None,
    snapshot=None,
    directory=None,
    sha256=None,
    basis_sha256=None,
    nse_summary=None,
    daily_reference=None,
    volume_reference=None,
    session_evidence=None,
    session_sha256=None,
    readiness=False,
    include_details=False,
    native=None,
    intraday=None,
    intraday_sha256=None,
):
    if (intraday is None) != (intraday_sha256 is None) or (intraday is not None and not readiness):
        raise ValueError("Minute comparison requires readiness, manifest and digest")
    if native is not None and not readiness:
        raise ValueError("Native selection requires readiness")
    if readiness and snapshot is None:
        snapshot = pilot_review.single_snapshot()
    if (session_evidence is None) != (session_sha256 is None) or (
        session_evidence is not None and volume_reference is None
    ):
        raise ValueError("Incomplete session selection")
    if (directory is None) != (sha256 is None) or (basis_sha256 is not None and directory is None):
        raise ValueError("Incomplete reference selection")
    if history is None:
        (path,) = archive.directory().glob(f"*{archive.SUFFIX}")
        history = path.stem
    prior = pilot_review.review(
        snapshot, reviewed_at, history_pin=history, report=report, aggregate=readiness
    )
    if prior["status"] != "REVIEW" or not prior["baseline_match"]:
        raise ValueError("Unreconciled history")
    received, quality, decoded = archive.verified_batch(history)
    daily, excluded = regular_sessions(quality, decoded)
    covered = {}
    basis = {}
    gaps = Counter()
    session_gaps = {day.isoformat() for day in DAYS}
    if directory is None:
        gaps.update(SESSION_UNVERIFIED=len(daily), INSTRUMENT_MISSING=len(daily))
    else:
        refs = pilot_references.review(directory, sha256, reviewed_at=reviewed_at)
        covered = {(r["symbol"], date.fromisoformat(r["day"])): r for r in refs["covered"]}
        session_gaps = {f["day"] for f in refs["findings"] if f["code"] == "SESSION_UNVERIFIED"}
        codes = {"MISSING": "INSTRUMENT_MISSING", "AMBIGUOUS": "INSTRUMENT_AMBIGUOUS"}
        gaps.update(codes.get(f["code"], f["code"]) for f in refs["findings"])
        if basis_sha256 is not None:
            basis = _basis(directory, basis_sha256, history, refs, received, reviewed_at)

    nse = (
        pilot_securities.cross_check(nse_summary, reviewed_at, covered)
        if nse_summary is not None
        else None
    )
    comparison = (
        pilot_daily.compare(
            daily_reference,
            reviewed_at,
            daily,
            decoded,
            volume_reference=volume_reference,
            session_evidence=session_evidence,
            session_sha256=session_sha256,
        )
        if daily_reference is not None or volume_reference is not None
        else None
    )
    daily_blocked = comparison is not None and comparison["status"] == "BLOCKED"
    fields = Counter()
    failures = []
    checked = minutes = 0
    for key, rows in sorted(daily.items()):
        kind = basis.get(key, "MISSING")
        if kind != "RAW":
            gaps[f"BASIS_{kind}"] += 1
            continue
        if key not in covered:
            continue
        tick = Decimal(covered[key]["tick_size"])
        checked += 1
        minutes += len(rows)
        counts = Counter(
            field
            for row in rows
            for field, price in zip(OHLCV[:4], row.prices, strict=True)
            if not _on_tick(price, tick)
        )
        if counts:
            fields.update(counts)
            failures.append(dict(symbol=key[0], day=key[1].isoformat(), off_tick=dict(counts)))
    result = dict(
        schema_version=1,
        scope="upstox-pilot-alignment",
        status="BLOCKED" if gaps or failures or daily_blocked else "REVIEW",
        retrospective_only=True,
        source_authenticity="NOT_CHECKED",
        calendar=pilot_calendar.compare(daily, reviewed_at, session_gaps),
        nse_securities=nse,
        daily_comparison=comparison,
        corporate_actions=pilot_actions.for_capture(received, reviewed_at),
        instrument_days=len(daily),
        regular_minutes=prior["history"]["valid_minutes"],
        excluded_minutes=excluded,
        reference_days=len(covered),
        references_retrieved_after_open=sum(not r["retrieved_by_open"] for r in covered.values()),
        evidence_gaps=dict(gaps),
        checked_days=checked,
        checked_minutes=minutes,
        checked_prices=minutes * 4,
        off_tick=dict(fields),
        failures=failures,
    )
    if not readiness:
        return result
    from .intraday import compare
    from .readiness import summarize, verify_native

    candidate = (
        compare(intraday, intraday_sha256, history, received, reviewed_at, daily)
        if intraday is not None
        else None
    )

    cross = (
        verify_native(native, report, reviewed_at, history, snapshot)
        if native is not None
        else None
    )
    summary = summarize(result, prior, cross, reviewed_at, candidate=candidate)
    return (summary, result) if include_details else summary
