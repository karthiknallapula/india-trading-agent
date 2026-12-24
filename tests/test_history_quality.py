from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from decimal import localcontext

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading.data.history_quality import ArchiveBar, audit_history
from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.data.upstox_mock import HistoricalMinute, MockClient, Reply
from trading.data.upstox_pilot import ReadBudget
from trading.domain import RightsStatus
from trading.domain.reference import IST
from trading.research.aggregation import aggregate_as_of

DATA = generate_synthetic()
DAY = DATA.sessions[0]
INST = DATA.instruments[0]
START = DAY.open_at
AT = DAY.close_at + timedelta(hours=1)
M = timedelta(minutes=1)
P = tuple(map(D, ("100", "102", "99", "101")))
ROWS = tuple(ArchiveBar(INST.instrument_id, START + i * M, P, 100 + i, AT) for i in range(8))
FIVE = replace(ROWS[0], minutes=5, volume=510)


def audit(rows=ROWS, **changes):
    return audit_history(
        tuple(rows), **(dict(source=DATA.source, instrument=INST, session=DAY, as_of=AT) | changes)
    )


def codes(report):
    return [f.code for f in report.errors]


def test_clean_no_implicit_comparison():
    report = audit()
    assert report.status == "CLEAN" and report.valid_minutes == report.expected_minutes == 8
    assert report.compared == 0 and report.intervals == (1,)


@given(st.permutations((*ROWS, FIVE)))
def test_order_invariance(rows):
    assert audit(rows, compare=(5,)) == audit((*ROWS, FIVE), compare=(5,))


def test_gap_and_duplicate_do_not_cancel():
    report = audit((*ROWS[:-1], ROWS[0]))
    assert report.status == "BLOCKED" and report.valid_minutes == 6
    assert codes(report) == ["DUPLICATE", "MISSING"]
    assert report.errors[-1].start == ROWS[-1].start


@pytest.mark.parametrize(
    "change,code",
    [({"volume": v}, "UNVERIFIED_VOLUME") for v in (True, 0, -1, 1.0, "10", None)]
    + [
        ({"prices": (v, *P[1:])}, "INVALID_PRICE")
        for v in (D("NaN"), D("Infinity"), D(0), 100.0, "100")
    ]
    + [
        ({"prices": (D("100.01"), *P[1:])}, "OFF_TICK"),
        ({"prices": (D("103"), *P[1:])}, "OHLC_BOUNDS"),
        ({"retrieved_at": START}, "RETRIEVED_BEFORE_CLOSE"),
        ({"revision": 1}, "REVISION_SEQUENCE"),
    ],
)
def test_bad_row(change, code):
    report = audit((replace(ROWS[0], **change), *ROWS[1:]))
    assert codes(report) == [code] and report.valid_minutes == 7


@pytest.mark.parametrize(
    "change",
    [
        {"instrument_id": "syn:BETA"},
        {"minutes": True},
        {"minutes": 60},
        {"revision": True},
        {"revision": -1},
        {"start": START.replace(tzinfo=None)},
        {"retrieved_at": AT.replace(tzinfo=None)},
    ],
)
def test_invalid_identity_and_time(change):
    with pytest.raises(ValueError):
        audit([replace(ROWS[0], **change)])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"compare": (5, 5)},
        {"compare": (7,)},
        {"compare": (True,)},
        {"as_of": AT.replace(tzinfo=None)},
        {"source": DATA.source.model_copy(update={"rights_status": RightsStatus.UNCLEAR})},
        {"source": DATA.source.model_copy(update={"source_sha256": "0" * 64})},
        {"instrument": INST.model_copy(update={"effective_to": START + M})},
        {"session": DAY.model_copy(update={"available_at": AT + M})},
    ],
)
def test_invalid_audit_scope(kwargs):
    with pytest.raises(ValueError):
        audit(**kwargs)


def test_only_closed_intervals_and_no_vacuous_success():
    assert audit((), as_of=START).status == "BLOCKED"
    partial = replace(ROWS[0], retrieved_at=START + M)
    r = audit((partial,), as_of=START + M + timedelta(seconds=59))
    assert r.expected_minutes == 1 and r.status == "CLEAN"
    assert codes(audit(compare=(15,))) == ["NO_CLOSED_WINDOW"]
    assert codes(audit(compare=(5,))) == ["MISSING"]


def test_timezones_alias_the_same_slot():
    dup = replace(ROWS[0], start=START.astimezone(IST))
    assert codes(audit((*ROWS, dup))) == ["DUPLICATE"]
    shifted = replace(dup, start=START + timedelta(seconds=1))
    assert codes(audit((*ROWS, shifted))) == ["OUTSIDE_GRID"]


def test_no_future_restatement_or_stale_fallback():
    bad = replace(ROWS[0], revision=1, volume=0, retrieved_at=AT + M)
    rows = (*ROWS, bad)
    assert audit(rows) == audit()
    assert codes(audit(rows, as_of=AT + M)) == ["UNVERIFIED_VOLUME"]
    fix = replace(ROWS[0], revision=2, retrieved_at=AT + 2 * M)
    r = audit((fix, *rows), as_of=AT + 2 * M)
    assert r.status == "REVIEW" and r.warnings[0].code == "SUPERSEDED_INVALID"
    assert codes(audit((*ROWS, replace(bad, retrieved_at=AT)))) == ["REVISION_SEQUENCE"]


@pytest.mark.parametrize(
    "index,field", tuple(enumerate(("open", "high", "low", "close", "volume")))
)
def test_field_level_mismatch(index, field):
    values = list(P) + [510]
    values[index] = (D("101"), D("103"), D("98"), D("100"), 511)[index]
    other = replace(FIVE, prices=tuple(values[:4]), volume=values[4])
    r = audit((*ROWS, other), compare=(5,))
    assert r.compared == 1 and codes(r) == ["AGGREGATE_MISMATCH"]
    assert r.errors[0].fields == (field,)


def test_missing_minute_cannot_be_reconstructed_from_aggregate():
    report = audit((*ROWS[1:], FIVE), compare=(5,))
    assert set(codes(report)) == {"UNVERIFIABLE_AGGREGATE", "MISSING"}
    assert report.compared == 0


def test_review_hints_are_exact_and_reset_on_gap():
    rows = [*ROWS]
    rows[1] = replace(rows[1], prices=(D("111.10"),) * 4, volume=1000)
    with localcontext() as ctx:
        ctx.prec = 2
        report = audit(rows)
    assert report.status == "REVIEW" and report.valid_minutes == 8
    assert {f.code for f in report.warnings if f.start == START + M} == {
        "PRICE_MOVE",
        "VOLUME_MOVE",
    }
    assert not audit((rows[0], *rows[2:])).warnings
    assert not audit((rows[1], *rows[3:])).warnings


def test_stale_run_is_one_warning_and_gap_resets():
    flat = tuple(replace(r, volume=100) for r in ROWS)
    report = audit(flat)
    assert [(w.start, w.code) for w in report.warnings] == [(START + 2 * M, "POSSIBLY_STALE")]
    assert not audit((flat[0], flat[1], flat[3], flat[4])).warnings


def test_mock_history_cannot_prove_earlier_visibility():
    url = "https://api.upstox.com/v3/historical-candle/NSE_EQ%7CSYN_ALPHA/minutes/1/2026-01-05/2026-01-05"
    body = (
        b'{"status":"success","data":{"candles":['
        b'["2026-01-05T09:15:00+05:30",100,102,99,101,100,0]]}}'
    )
    client = MockClient((Reply(url, 200, body, AT),), budget=ReadBudget())
    (first,) = client.history(INST.instrument_id, DAY.trade_date, DAY.trade_date, 0)
    assert isinstance(first, HistoricalMinute)
    assert audit((first, *ROWS[1:])).status == "CLEAN"
    assert audit((first,), as_of=START + M).valid_minutes == 0


@pytest.mark.parametrize("index,expected,compared", [(0, 375, 112), (1, 85, 23)])
def test_reconcile_m1_duckdb_bars(tmp_path, index, expected, compared):
    data = generate_synthetic(extended=True)
    day = data.sessions[index]
    cutoff = day.close_at + M
    path = publish_dataset(tmp_path, data)
    result = aggregate_as_of(path, INST.instrument_id, day.session_id, cutoff)
    counts = (75, 25, 12) if index == 0 else (9 + 7, 3 + 2, 1 + 1)
    assert tuple(len(result[m]) for m in (5, 15, 30)) == counts
    rows = []
    for width, windows in result.items():
        for w in windows:
            b = w.bar
            assert b is not None
            rows.append(
                ArchiveBar(
                    w.instrument_id,
                    w.start_at,
                    (b.open, b.high, b.low, b.close),
                    b.volume,
                    cutoff,
                    width,
                )
            )
    r = audit_history(
        tuple(rows),
        source=data.source,
        instrument=data.instruments[0],
        session=day,
        as_of=cutoff,
        compare=(30, 15, 5),
    )
    assert not r.errors
    assert r.expected_minutes == r.valid_minutes == expected
    assert r.compared == compared


@pytest.mark.parametrize("value", ["1e+100000", "100.00001"])
def test_unrepresentable_prices(value):
    r = audit((replace(ROWS[0], prices=(D(value),) * 4), *ROWS[1:]))
    assert codes(r) == ["PRICE_STORAGE_PRECISION"]


def test_unrepresentable_volume():
    r = audit((replace(ROWS[0], volume=2**63), *ROWS[1:]))
    assert codes(r) == ["UNVERIFIED_VOLUME"]


def test_alternate_revision_order():
    correction = replace(ROWS[0], revision=1, retrieved_at=AT + M, volume=200)
    r = audit((correction, *ROWS, FIVE), as_of=AT + M, compare=(5,))
    assert r.errors[0].fields == ("volume",)
    fixed = replace(FIVE, revision=1, retrieved_at=AT + M, volume=610)
    assert audit((fixed, *ROWS, correction, FIVE), as_of=AT + M, compare=(5,)).status == "CLEAN"


def test_preserve_m1_flags_without_silent_fallback():
    inst = DATA.instruments[1]
    rows = tuple(
        c
        for c in DATA.candles
        if c.instrument_id == inst.instrument_id and c.context.session_id == DAY.session_id
    )
    report = audit(rows, instrument=inst)
    assert report.status == "BLOCKED"
    assert report.valid_minutes == 6
    assert set(codes(report)) == {"INCOMPLETE", "SUSPECT"}
    early = audit(tuple(c for c in rows if c.revision == 0), instrument=inst)
    assert early.valid_minutes == 7


def test_m1_late_flag_review_and_unmarked_incomplete():
    c = DATA.candles[1]
    r = audit((ROWS[0], c, *ROWS[2:]))
    assert r.status == "REVIEW" and "LATE" in [w.code for w in r.warnings]
    incomplete = c.model_copy(update={"is_complete": False, "quality_flags": ()})
    assert codes(audit((ROWS[0], incomplete, *ROWS[2:]))) == ["INCOMPLETE"]


def test_m1_reference_identity():
    c = DATA.candles[0]
    with pytest.raises(ValueError, match="Mixed"):
        audit(
            (
                c.model_copy(
                    update={"context": c.context.model_copy(update={"session_id": "other"})}
                ),
            )
        )
