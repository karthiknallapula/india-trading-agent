"""Synthetic verifier only. No broker access, real approvals or acceptance artifacts."""

from datetime import UTC, datetime, timedelta

import pytest

from trading.data.pilot_alignment import decision as d
from trading.data.pilot_alignment.readiness import summarize

NOW = datetime(2027, 1, 5, tzinfo=UTC)
DAY = timedelta(days=1)
PIN = "b" * 64


def diagnostic(b):
    alignment = dict(
        instrument_days=25,
        regular_minutes=9375,
        excluded_minutes=245,
        status="REVIEW" if b else "BLOCKED",
        evidence_gaps={} if b else {"BASIS_MISSING": 25},
        calendar=dict(status="REVIEW", actual_interruptions="UNVERIFIED"),
        corporate_actions=dict(status="REVIEW"),
        nse_securities=None,
        reference_days=25 if b else 0,
        checked_prices=37500 if b else 0,
        off_tick={},
        references_retrieved_after_open=25,
        daily_comparison=dict(
            status="REVIEW",
            daily_records_compared=25,
            volume_review=dict(status="REVIEW", sessions=[dict(residual_shares=1)] * 25),
        )
        if b
        else None,
    )
    prior = dict(
        baseline_match=True,
        exclusions_match=True,
        aggregation=dict(
            sessions=25,
            regular_minutes=9375,
            excluded_minutes=245,
            five_minute_bars=1875,
            ohlcv_checked=True,
            volume_conserved=True,
            volume_moves=dict(total=136),
        ),
    )
    native = dict(
        status="REVIEW",
        regular_status="REVIEW",
        matched=1875,
        missing=0,
        mismatched=0,
        after_close=dict(status="REVIEW", window_volume_outcomes=dict(match=45, partial_equal=5)),
    )
    candidate = dict(
        status="REVIEW",
        source_kind="PUBLIC_REFERENCE",
        independence="UNVERIFIED",
        compared=9375,
        matched=9375,
        missing=0,
        mismatched=0,
        field_mismatches={},
    )
    return summarize(
        alignment, prior, native if b else None, NOW - 2 * DAY, candidate=candidate if b else None
    )


class Synthetic:
    def __init__(self, b, *, report=None, rounded=(), omit=None, shared=False, expired=False):
        self.report = diagnostic(b) if report is None else report
        p = d.Plan(
            code_digest=d.source_digest(),
            policy=d.POLICY,
            roster=d.ROSTER,
            history=PIN,
            inputs=PIN,
            definitions=PIN,
            exclusions=PIN,
            revision="a" * 40,
            purpose="RETROSPECTIVE" if b else "ENGINEERING",
            scope="B" if b else "A",
            reviewer="reviewer" if b else None,
            frozen_at=NOW - 3 * DAY,
            cutoff=NOW - 2 * DAY,
        )
        groups = tuple(
            d.Group(
                codes=(code,),
                action={"Limited": "EXCLUDE", "Deferred": "DEFER"}.get(
                    d.RULES.get(code, ("", ""))[int(b)], "RESOLVE"
                ),
                affected_keys=PIN,
                evidence=PIN,
                reason="Synthetic case",
                isolation=PIN,
                prohibited="Outside scope",
            )
            for code in self.report["blockers"]
        )
        checks = d.COMMON | d.INDEPENDENT | d.RULES.keys() | {"PUBLISHED_ROUNDING_DEFINITIONS"}
        self.index = d.Evidence(
            plan=d.pin_of(p),
            diagnostic=d.digest(self.report),
            details=PIN,
            originals=PIN,
            rights=PIN,
            transformations=PIN,
            primary_upstream=PIN,
            reference_upstream=(PIN if shared else "c" * 64) if b else None,
            valid_until=NOW if expired else NOW + DAY,
            checks={c: PIN for c in checks if c != omit},
            groups=tuple(map(d.pin_of, groups)),
            rounded=tuple(map(d.pin_of, rounded)),
        )
        self.record = d.Record(
            plan=p,
            diagnostic=d.digest(self.report),
            index=d.pin_of(self.index),
            groups=groups,
            rounded=rounded,
        )
        self.receipts = {
            role: d.Receipt(identity="reviewer" if role == "reviewer" else "owner", pin=pin, at=at)
            for role, pin, at in [
                ("policy", d.POLICY, NOW - 4 * DAY),
                ("freeze", d.pin_of(p), p.frozen_at),
                ("reviewer", d.pin_of(self.record), NOW - DAY),
                ("owner", d.pin_of(self.record), NOW),
            ]
            if b or role != "reviewer"
        }

    def receipt(self, role, pin, now):
        return self.receipts.get(role)

    def evidence(self, record, now):
        return self.index

    def result(self):
        return d.decide(self.record, self.report, NOW, self)


def test_a_only():
    case = Synthetic(False)
    result = case.result()
    assert result.reason is None
    assert result.status == "SINGLE_SOURCE_REVIEWED"
    assert result.dataset == "BLOCKED" and result.independent_minutes == 0
    assert "PARTIAL_AFTER_CLOSE_COVERAGE" in result.excluded
    assert "INDEPENDENT_ACCEPTANCE" in result.deferred
    assert case.report == diagnostic(False)
    assert Synthetic(True, report=case.report).result().reason == "NATIVE_FIVE"


def test_b_only():
    case = Synthetic(True)
    result = case.result()
    assert result.status == result.dataset == "ACCEPTED_WITH_LIMITATIONS"
    assert result.independent_minutes == 9375 and not result.deferred
    assert not result.trading and not result.m3_release
    assert "SESSION_VOLUME_ATTRIBUTION" in result.excluded
    assert result.assessment == d.pin_of(case.record)
    assert case.report == diagnostic(True)


@pytest.mark.parametrize("b", [False, True])
def test_fail_closed(b):
    case = Synthetic(b)
    assert d.decide(case.record, case.report, NOW).reason == "TRUST"
    assert Synthetic(b, expired=True).result().reason == "EVIDENCE"
    for missing in ("DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY", "FROZEN_GRID_AND_OHLCV"):
        assert Synthetic(b, omit=missing).result().reason == "CHECKS"
    for role in case.receipts.copy():
        saved = case.receipts.pop(role)
        assert case.result().reason == d.RECEIPTS[role]
        case.receipts[role] = saved.model_copy(update={"pin": PIN})
        assert case.result().reason == d.RECEIPTS[role]
        case.receipts[role] = saved
    original = case.record
    for groups in (original.groups[1:], original.groups * 2, ()):
        case.record = original.model_copy(update={"groups": groups})
        assert case.result().reason == "DISPOSITIONS"
    for change, reason in zip(
        (
            dict(policy=PIN),
            dict(roster=PIN),
            dict(history="d" * 64),
            dict(purpose="TRADING"),
            dict(scope="A" if b else "B"),
            dict(cutoff=NOW),
        ),
        ("RECORD", "RECORD", "RECEIPT_FREEZE", "RECORD", "RECORD", "DIAGNOSTIC"),
        strict=True,
    ):
        case.record = original.model_copy(update={"plan": original.plan.model_copy(update=change)})
        assert case.result().reason == reason
    case.record = original
    case.index = case.index.model_copy(update={"rights": "d" * 64})
    assert case.result().reason == "EVIDENCE"


@pytest.mark.parametrize(
    "code",
    [
        "UNKNOWN",
        "NATIVE_FIVE_CONFLICT",
        "OFF_TICK_PRICES",
        "SESSION_QUANTITY_CONFLICT",
        "INTRADAY_REFERENCE_CONFLICT",
        "DAILY_COMPARISON_CONFLICT",
        "INTRADAY_REFERENCE_INCOMPLETE",
    ],
)
def test_even_signed_findings_block(code):
    report = diagnostic(True)
    report["blockers"].append(code)
    assert Synthetic(True, report=report).result().reason == (
        "DIAGNOSTIC" if code == "UNKNOWN" else "DISPOSITIONS"
    )


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("alignment", "checked_prices", 37499),
        ("alignment", "off_tick", {"open": 1}),
        ("coverage", "regular_minutes", 9374),
        ("coverage", "volume_conserved", 1),
        ("same_provider", "missing", 1),
        ("daily", "records", 24),
        ("daily", "volume_status", "BLOCKED"),
        ("intraday_reference", "missing", 1),
        ("intraday_reference", "source_kind", "SYNTHETIC"),
        ("intraday_reference", "field_mismatches", {"volume": 1}),
        ("intraday_reference", "mismatched", 1),
    ],
)
def test_conflicting_totals(section, key, value):
    report = diagnostic(True)
    report[section][key] = value
    assert Synthetic(True, report=report).result().reason == "DIAGNOSTIC"


def test_independence_and_order():
    assert Synthetic(True, shared=True).result().reason == "INDEPENDENCE"
    for check in d.INDEPENDENT | {"RAW_PRICE_BASIS", "ACTUAL_SESSION_INTERRUPTION_REVIEW"}:
        assert Synthetic(True, omit=check).result().reason == "CHECKS"
    case = Synthetic(True)
    receipt = case.receipts["reviewer"]
    for change in (dict(identity="owner"), dict(at=NOW + DAY), dict(at=NOW - 3 * DAY)):
        case.receipts["reviewer"] = receipt.model_copy(update=change)
        assert case.result().reason == ("ROLES" if "identity" in change else "CHRONOLOGY")


@pytest.mark.parametrize(
    "ties,published,ok",
    [("HALF_UP", 3, True), ("HALF_EVEN", 2, True), ("HALF_UP", 2, False), ("HALF_EVEN", 3, False)],
)
def test_rounded_daily(ties, published, ok):
    rows = (
        d.RoundedSummary(
            definition=PIN, numerator=5, denominator=2, ties=ties, published=published
        ),
    )
    assert Synthetic(True, rounded=rows).result().reason == (None if ok else "ROUNDED")
    assert Synthetic(True, rounded=rows, omit="PUBLISHED_ROUNDING_DEFINITIONS").result().reason == (
        "CHECKS" if ok else "ROUNDED"
    )


def test_unverified_limit_and_non_transferable_record():
    case = Synthetic(False)
    original = case.record
    for change in ({"isolation": None}, {"prohibited": None}, {"action": "RESOLVE"}):
        groups = tuple(
            group.model_copy(update=change)
            if "PARTIAL_AFTER_CLOSE_COVERAGE" in group.codes
            else group
            for group in original.groups
        )
        case.record = original.model_copy(update={"groups": groups})
        assert case.result().reason == "DISPOSITIONS"
    case.record = original
    case.report["coverage"]["volume_warnings"] += 1
    assert case.result().reason == "DIAGNOSTIC"


def test_no_silent_downgrade_or_missing_identity():
    assert Synthetic(False, report=diagnostic(True)).result().reason == "DIAGNOSTIC"
    case = Synthetic(True)
    case.receipts["reviewer"] = case.receipts["reviewer"].model_copy(update={"identity": "other"})
    assert case.result().reason == "ROLES"


def test_unavailable_or_revoked_proof_never_echoed():
    case = Synthetic(True)

    def unavailable(*args):
        raise OSError("sensitive")

    case.evidence = unavailable
    result = case.result()
    assert result.reason == "EVIDENCE" and "sensitive" not in result.model_dump_json()


@pytest.mark.parametrize("code", ["DAILY_COMPARISON_CONFLICT", "SESSION_QUANTITY_CONFLICT"])
def test_a_cannot_defer_contradictory_quantities_or_ranges(code):
    report = diagnostic(False)
    report["blockers"].remove("DAILY_COMPARISON_MISSING")
    report["daily"].update(status="REVIEW", records=25)
    assert Synthetic(False, report=report).result().status == "SINGLE_SOURCE_REVIEWED"
    report["blockers"].append(code)
    report["daily"]["status"] = "BLOCKED"
    result = Synthetic(False, report=report).result()
    assert result.status == "BLOCKED" and result.reason == "DISPOSITIONS"
