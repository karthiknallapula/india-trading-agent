"""Aggregate-only diagnostic for the fixed pilot. Never authorizes dataset use."""

from .. import native_five, private_store
from ..connectivity.scope import DAYS


def verify_native(pin, report, reviewed_at, history, snapshot):
    if pin == "auto":
        folder, suffix, _ = native_five.STORE
        (path,) = private_store.directory(folder).glob(f"*{suffix}")
        pin = path.stem
    reference = native_five.prepare(report, reviewed_at, history, snapshot)
    return native_five.compare(pin, reference, reviewed_at, after_close=True)


def summarize(alignment, prior, native, reviewed_at, *, candidate=None):
    """Project verified results only. Missing optional checks never count as passes."""
    aggregation = prior["aggregation"]
    days = alignment["instrument_days"]
    minutes = alignment["regular_minutes"]
    if (
        days != 25
        or minutes != days * 375
        or aggregation["sessions"] != days
        or aggregation["regular_minutes"] != minutes
        or aggregation["excluded_minutes"] != alignment["excluded_minutes"]
        or aggregation["five_minute_bars"] != days * 75
        or not aggregation["ohlcv_checked"]
        or not aggregation["volume_conserved"]
        or not prior["baseline_match"]
        or not prior["exclusions_match"]
    ):
        raise ValueError("Inconsistent pilot coverage")

    gaps = alignment["evidence_gaps"]
    calendar = alignment["calendar"]
    actions = alignment["corporate_actions"]
    nse = alignment["nse_securities"]
    daily = alignment["daily_comparison"] or {}
    volume = daily.get("volume_review", {})
    phases = volume.get("session_review", {})
    # These reviews require external evidence or human disposition even on a clean replay.
    blockers = [
        "DATA_RIGHTS_AND_RETENTION",
        "SOURCE_AUTHENTICITY",
        "INDEPENDENT_INTRADAY_COMPARISON",
        "CORPORATE_ACTION_AND_ADJUSTMENT_REVIEW",
        "SESSION_VOLUME_ATTRIBUTION",
        "POINT_IN_TIME_AVAILABILITY",
        "INDEPENDENT_ACCEPTANCE",
    ]
    if candidate is not None:
        if candidate["missing"]:
            blockers.append("INTRADAY_REFERENCE_INCOMPLETE")
        if candidate["mismatched"]:
            blockers.append("INTRADAY_REFERENCE_CONFLICT")
    if alignment["reference_days"] != days:
        blockers.append("DATED_INSTRUMENT_AND_SESSION_COVERAGE")
    if any(code.startswith("BASIS_") for code in gaps):
        blockers.append("RAW_PRICE_BASIS")
    if alignment["checked_prices"] != minutes * 4:
        blockers.append("TICK_CHECK_INCOMPLETE")
    if alignment["off_tick"]:
        blockers.append("OFF_TICK_PRICES")
    if alignment["references_retrieved_after_open"]:
        blockers.append("LATE_REFERENCES")
    if calendar["status"] != "REVIEW" or calendar["actual_interruptions"] != "VERIFIED":
        blockers.append("ACTUAL_SESSION_INTERRUPTION_REVIEW")
    if aggregation["volume_moves"]["total"]:
        blockers.append("VOLUME_WARNING_REVIEW")
    if not daily:
        blockers.append("DAILY_COMPARISON_MISSING")
    elif daily["status"] == "BLOCKED":
        blockers.append("DAILY_COMPARISON_CONFLICT")
    if not volume:
        blockers.append("VOLUME_REVIEW_MISSING")
    if phases.get("conflicts"):
        blockers.append("SESSION_QUANTITY_CONFLICT")

    cross = dict(status="NOT_CHECKED")
    if native is None:
        blockers.append("NATIVE_FIVE_MISSING")
    else:
        later = native["after_close"]
        cross = dict(
            status=native["status"],
            matched=native["matched"],
            missing=native["missing"],
            mismatched=native["mismatched"],
            after_close_status=later["status"],
            after_close_windows=later["window_volume_outcomes"],
        )
        if native["regular_status"] == "BLOCKED":
            blockers.append("NATIVE_FIVE_CONFLICT")
        if later["status"] == "BLOCKED":
            blockers.append("AFTER_CLOSE_CONFLICT")
    if alignment["excluded_minutes"] < days * 10:
        blockers.append("PARTIAL_AFTER_CLOSE_COVERAGE")

    return dict(
        schema_version=1,
        scope="upstox-fixed-pilot-readiness",
        first_day=str(DAYS[0]),
        last_day=str(DAYS[-1]),
        reviewed_at=reviewed_at.isoformat(),
        status="BLOCKED",
        retrospective_only=True,
        accepted=False,
        blockers=blockers,
        coverage=dict(
            instrument_days=days,
            regular_minutes=minutes,
            excluded_minutes=alignment["excluded_minutes"],
            baseline_match=True,
            five_minute_bars=aggregation["five_minute_bars"],
            volume_conserved=True,
            volume_warnings=aggregation["volume_moves"]["total"],
        ),
        same_provider=cross,
        intraday_reference=candidate if candidate is not None else dict(status="NOT_CHECKED"),
        independent_minutes_compared=0,
        alignment=dict(
            status=alignment["status"],
            reference_days=alignment["reference_days"],
            late_reference_days=alignment["references_retrieved_after_open"],
            checked_prices=alignment["checked_prices"],
            off_tick=alignment["off_tick"],
            evidence_gaps=gaps,
            calendar=calendar["status"],
            dated_sessions=sum(
                d["dated_session_record"] == "COVERED" for d in calendar.get("dates", [])
            ),
            corporate_actions=actions["status"],
            nse_ticks_compared=nse["reference_ticks_compared"] if nse else None,
        ),
        daily=dict(
            status=daily.get("status", "NOT_CHECKED"),
            records=daily.get("daily_records_compared", 0),
            volume_status=volume.get("status", "NOT_CHECKED"),
            days_with_residual=sum(row["residual_shares"] != 0 for row in volume["sessions"])
            if volume
            else None,
            volume_sensitivity=volume.get("sensitivity"),
            signals_evaluated=False,
            session_records=phases.get("session_records", 0),
            outcomes=phases.get("outcomes", {}),
            provider_example=phases.get("provider_example", "NOT_CHECKED"),
            attribution="UNVERIFIED",
        ),
    )
