"""Review the original five-stock pilot without publishing a dataset."""

import re
from collections import Counter
from datetime import datetime

from .. import instrument_snapshots
from ..analytics_reader import __main__ as reader
from ..connectivity.archive import verified_batch
from ..connectivity.scope import DAYS


def review(snapshot_pin: str, as_of: datetime, *, history_pin=None, baseline=None):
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
    if history_pin is not None:
        received, quality, _ = verified_batch(history_pin)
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
        excluded = Counter()
        positive_per_session = Counter()
        for session in quality.sessions:
            positive = 0
            for finding in session.audit.warnings:
                if finding.code == "AFTER_CLOSE_EXCLUDED":
                    (label,) = finding.fields
                    excluded[label] += 1
                    positive += int(label == "POSITIVE_VOLUME")
            positive_per_session[str(positive)] += 1
        if baseline is not None and baseline != quality.source_sha256:
            problems.append("RESPONSE_BYTES_CHANGED")
        result.update(
            history_checked=True,
            snapshot_observed_by_receipt=datetime.fromisoformat(snapshot["observed_utc"])
            <= received,
            baseline_match=None if baseline is None else baseline == quality.source_sha256,
            history=summary,
            excluded_by_volume=dict(excluded),
            sessions_by_positive_excluded_minutes=dict(positive_per_session),
        )
    result["status"] = "BLOCKED" if problems else "REVIEW"
    return result
