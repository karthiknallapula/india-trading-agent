import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from trading.data.history_quality import ArchiveBar
from trading.data.ingestion import Request
from trading.data.quality_report import candidate_report
from trading.data.synthetic import generate_synthetic

DATA = generate_synthetic()
A, B = (
    Request(source=DATA.source, instrument=DATA.instruments[0], session=s)
    for s in DATA.sessions[:2]
)
AT = B.session.close_at + timedelta(hours=1)
M = timedelta(minutes=1)


def bars(req, n):
    return tuple(
        ArchiveBar(
            req.instrument.instrument_id,
            req.session.open_at + i * M,
            tuple(map(Decimal, ("100", "102", "99", "101"))),
            100 + i,
            AT,
        )
        for i in range(n)
    )


ROWS = bars(A, 8)
OTHER = bars(B, 5)


def test_deterministic_report_and_weighted_coverage():
    a = candidate_report((A, B), {A.key: ROWS, B.key: OTHER[:-1]}, as_of=AT)
    b = candidate_report((B, A), {B.key: OTHER[:-1], A.key: ROWS[::-1]}, as_of=AT)
    assert a.json_bytes() == b.json_bytes()
    assert a.markdown() == b.markdown()
    assert a.summary() == dict(
        status="BLOCKED",
        sessions=2,
        session_counts={"CLEAN": 1, "BLOCKED": 1},
        expected_minutes=13,
        valid_minutes=12,
        compared=0,
        errors={"MISSING": 1},
        warnings={},
    )
    data = json.loads(a.json_bytes())
    assert data["version"] is None and data["source_sha256"] == DATA.source.source_sha256
    assert data["sessions"][1]["errors"][0]["start"] == OTHER[-1].start.isoformat()
    assert "12 of 13" in a.markdown()


def test_equal_row_count_does_not_hide_gap():
    report = candidate_report((A,), {A.key: (*ROWS[:-1], ROWS[0])}, as_of=AT)
    assert report.summary()["errors"] == {"DUPLICATE": 1, "MISSING": 1}
    assert report.summary()["valid_minutes"] == 6


def test_unobserved_rows_do_not_change_report():
    before = candidate_report((A,), {}, as_of=AT - M)
    assert before.status == "BLOCKED" and before.summary()["errors"] == {"MISSING": 8}
    assert candidate_report((A,), {A.key: ROWS}, as_of=AT - M) == before


def test_review_and_blocked_precedence():
    stale = tuple(replace(row, volume=100) for row in ROWS)
    report = candidate_report((A,), {A.key: stale}, as_of=AT)
    assert report.status == "REVIEW" and report.summary()["valid_minutes"] == 8
    assert report.summary()["warnings"] == {"POSSIBLY_STALE": 1}
    mixed = candidate_report((A, B), {A.key: stale}, as_of=AT)
    assert mixed.status == "BLOCKED" and "POSSIBLY_STALE" in mixed.markdown()


def test_mismatch_does_not_reclassify_underlying_minutes():
    rows = (*ROWS, replace(ROWS[0], minutes=5, volume=511))
    report = candidate_report((A,), {A.key: rows}, as_of=AT, compare=(5,))
    assert report.status == "BLOCKED" and report.summary()["compared"] == 1
    assert report.summary()["valid_minutes"] == 8
    assert "AGGREGATE_MISMATCH" in report.markdown() and "(volume)" in report.markdown()
    assert json.loads(report.json_bytes())["sessions"][0]["errors"][0]["fields"] == ["volume"]


@pytest.mark.parametrize(
    "plan,rows",
    [
        ((), {}),
        ((A, A), {}),
        ((A,), {B.key: OTHER}),
        ((A,), {A.key: (replace(ROWS[0], instrument_id="syn:BETA"),)}),
    ],
)
def test_invalid_plan_or_identity_raises(plan, rows):
    with pytest.raises(ValueError):
        candidate_report(plan, rows, as_of=AT)
