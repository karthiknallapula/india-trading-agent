"""Review the original five-stock pilot without publishing a dataset."""

import hashlib
import re
from collections import Counter
from dataclasses import replace
from datetime import datetime

from .. import instrument_snapshots
from ..analytics_reader import __main__ as reader
from ..connectivity import archive
from ..connectivity.scope import DAYS
from .aggregation import summarize
from .baseline import distribution, exclusions, load, single_snapshot


def review(
    snapshot_pin: str,
    as_of: datetime,
    *,
    history_pin=None,
    baseline=None,
    report=None,
    aggregate=False,
    extremes=False,
):
    if aggregate or extremes:
        if report is None:
            raise ValueError("Prior report required")
        if history_pin is None:
            (path,) = archive.directory().glob(f"*{archive.SUFFIX}")
            history_pin = path.stem
    prior = None
    if report is not None:
        if baseline is not None:
            raise ValueError("Choose one baseline")
        prior = load(report, as_of)
        snapshot_pin = snapshot_pin if snapshot_pin is not None else single_snapshot()
        if history_pin is not None:
            baseline = prior.quality.source_sha256
    if baseline is not None and (history_pin is None or not re.fullmatch("[a-f0-9]{64}", baseline)):
        raise ValueError("Expected a prior batch digest and history pin")
    snapshot = instrument_snapshots.verify(snapshot_pin, as_of)
    equities = snapshot["equities"]
    problems = []
    matched = 0
    cas = Counter()
    for symbol, isin in reader.SAMPLE.items():
        row = equities.get(f"NSE_EQ|{isin}")
        if row is None:
            problems.append(f"{symbol}_KEY_ABSENT")
        elif row["symbol"] != symbol:
            problems.append(f"{symbol}_SYMBOL_CHANGED")
        elif row["lot_size"] != 1:
            problems.append(f"{symbol}_LOT_CHANGED")
        else:
            matched += 1
            cas[{True: "eligible", False: "ineligible", None: "unknown"}[row["cas_eligible"]]] += 1
    result = dict(
        schema_version=1,
        scope="upstox-fixed-pilot",
        snapshot_date_ist=snapshot["observation_date_ist"],
        roster_matches=matched,
        snapshot_cas=dict(cas),
        historical_references="UNVERIFIED",
        price_alignment="NOT_CHECKED",
        history_checked=False,
        findings=problems,
    )
    if prior:
        result["prior_report"] = dict(
            valid_minutes=prior.quality.summary()["valid_minutes"], **distribution(prior.quality)
        )
    if history_pin is not None:
        received, quality, decoded = archive.verified_batch(history_pin)
        if received > as_of:
            raise ValueError("Future receipt")
        summary = quality.summary()
        expected_days = len(reader.SAMPLE) * len(DAYS)
        expected_minutes = expected_days * 375
        if (
            summary["sessions"] != expected_days
            or summary["expected_minutes"] != expected_minutes
            or summary["valid_minutes"] != expected_minutes
            or summary["errors"]
        ):
            problems.append("INCOMPLETE_HISTORY")
        if prior:
            if received <= prior.received:
                raise ValueError("History must follow the diagnostic report")
            result["changed_responses"] = [
                symbol
                for symbol, digest in prior.hashes.items()
                if hashlib.sha256(decoded[symbol][0]).hexdigest() != digest
            ]
            result["exclusions_match"] = exclusions(prior.quality) == exclusions(quality)
            if not result["exclusions_match"]:
                problems.append("EXCLUSIONS_CHANGED")
            if baseline == quality.source_sha256 and prior.quality.sessions != tuple(
                replace(s, audit=replace(s.audit, as_of=prior.received)) for s in quality.sessions
            ):
                problems.append("AUDIT_CHANGED")
        if baseline is not None and baseline != quality.source_sha256:
            problems.append("RESPONSE_BYTES_CHANGED")
        result.update(
            history_checked=True,
            snapshot_observed_by_receipt=datetime.fromisoformat(snapshot["observed_utc"])
            <= received,
            baseline_match=None if baseline is None else baseline == quality.source_sha256,
            history=summary,
            **distribution(quality),
        )
        if (aggregate or extremes) and not problems:
            result["aggregation"] = summarize(received, quality, decoded, investigate=extremes)
    result["status"] = "BLOCKED" if problems else "REVIEW"
    return result
