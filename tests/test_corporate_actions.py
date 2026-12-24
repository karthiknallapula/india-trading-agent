from datetime import timedelta
from decimal import localcontext
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading.data.corporate_actions import Action, Dividend, Rename, Shares, adjust_session
from trading.data.synthetic import generate_lifecycle
from trading.data.validation import instruments_as_of
from trading.domain import QualityFlag, RightsStatus
from trading.domain.reference import IST

D = generate_lifecycle()
A = D.instruments[0]
S = D.sessions
US = timedelta(microseconds=1)
END = S[-1].close_at + timedelta(minutes=1)


def action(terms, index=2, **changes):
    return Action.model_validate(
        dict(
            event_id=f"event-{index}",
            instrument_id=A.instrument_id,
            available_at=S[index].open_at - timedelta(hours=1),
            effective_at=S[index].open_at,
            terms=terms,
            provenance=A.provenance,
        )
        | changes
    )


SPLIT = action(Shares(kind="split", new=2, old=1))
NAME = action(Rename(kind="rename", old=A.symbol, new="SYNGROW"), 1)
CASH = action(
    Dividend(
        kind="dividend",
        amount="5",
        prior_close="100",
        close_at=S[2].close_at,
        close_known_at=S[2].close_at + US,
    ),
    3,
)


def rows(index):
    return tuple(
        c
        for c in D.candles
        if c.instrument_id == A.instrument_id and c.context.session_id == S[index].session_id
    )


def view(*events, index=0, at=END, **changes):
    day = S[index]
    inst = instruments_as_of(D.instruments, day.open_at, END)[A.instrument_id]
    return adjust_session(
        **(
            dict(
                rows=rows(index),
                source=D.source,
                instrument=inst,
                sessions=S,
                session_id=day.session_id,
                actions=events,
                as_of=at,
            )
            | changes
        )
    )


def test_lifecycle_preserves_raw_and_split_boundary():
    events = (SPLIT, NAME)
    before = view(*events, at=S[2].open_at - US)
    after = view(*events, at=S[2].open_at)
    assert before.price_factor == 1 and before.applied == (NAME,)
    assert after.original_symbol == "SYNALPHA" and after.symbol_as_of == "SYNGROW"
    assert after.applied == (NAME, SPLIT)
    assert tuple(b.raw for b in after.bars) == rows(0)
    for bar in after.bars:
        c = bar.raw
        assert bar.prices == tuple(Fraction(p) / 2 for p in (c.open, c.high, c.low, c.close))
        assert bar.volume == c.volume * 2
        assert c.close == 200
    assert view(*events, index=1).price_factor == Fraction(1, 2)
    ex = view(*events, index=2)
    assert ex.price_factor == ex.share_factor == 1 and not ex.applied
    assert ex.bars[0].prices[-1] == 100 and ex.original_symbol == "SYNGROW"
    assert view(*events, index=3).price_factor == 1


@pytest.mark.parametrize("event", [NAME, SPLIT, CASH])
def test_effective_boundary_and_timezone(event):
    at = event.effective_at
    assert view(event, at=at - US) == view(at=at - US)
    assert view(event, at=at.astimezone(IST)).applied == (event,)
    assert Action.model_validate_json(event.model_dump_json()) == event


def test_late_notice_and_revised_effective_date():
    late = SPLIT.model_copy(update={"available_at": SPLIT.effective_at + US})
    assert view(late, at=SPLIT.effective_at) == view(at=SPLIT.effective_at)
    assert view(late, at=late.available_at).price_factor == Fraction(1, 2)
    updated = late.model_copy(
        update={"revision": 1, "available_at": late.available_at + US, "effective_at": S[3].open_at}
    )
    assert view(updated, late, at=late.available_at) == view(late, at=late.available_at)
    assert view(updated, late, at=updated.available_at).price_factor == 1
    assert view(late, updated).applied == (updated,)


def test_correction_cancellation_and_prefix_equivalence():
    t = SPLIT.effective_at + US
    fix = SPLIT.model_copy(
        update={"revision": 1, "available_at": t, "terms": Shares(kind="split", new=3, old=1)}
    )
    cancel = fix.model_copy(update={"revision": 2, "available_at": t + US, "cancelled": True})
    assert view(cancel, fix, SPLIT, at=t - US) == view(SPLIT, at=t - US)
    assert view(cancel, fix, SPLIT, at=t).price_factor == Fraction(1, 3)
    assert view(cancel, fix, SPLIT, at=t + US).price_factor == 1


def test_compound_exact_and_no_dividend_volume():
    with localcontext() as ctx:
        ctx.prec = 2
        result = view(CASH, SPLIT, NAME)
        assert result == view(NAME, SPLIT, CASH, rows=rows(0)[::-1], sessions=S[::-1])
    assert result.price_factor == Fraction(19, 40) and result.share_factor == 2
    assert result.bars[0].prices[-1] == 95
    assert view(CASH, index=2).share_factor == 1
    assert view(CASH, index=3).price_factor == 1


@given(st.integers(1, 100), st.integers(1, 100))
def test_non_cash_conserves_raw_turnover(old, extra):
    for kind, new, base in (
        ("split", old + extra, old),
        ("reverse", old, old + extra),
        ("bonus", extra, old),
    ):
        result = view(action(Shares(kind=kind, new=new, old=base)))
        ratio = Fraction(old + extra, old)
        assert result.share_factor == (1 / ratio if kind == "reverse" else ratio)
        for b in result.bars:
            assert b.prices[-1] * b.volume == Fraction(b.raw.close) * b.raw.volume


def test_reversing_split_preserves_fractional_volume():
    reverse = action(Shares(kind="reverse", new=1, old=7), 3)
    assert view(reverse).bars[0].volume == Fraction(rows(0)[0].volume, 7)
    assert view(reverse, SPLIT).price_factor == Fraction(7, 2)


@pytest.mark.parametrize(
    "kind,new,old",
    [
        ("split", 1, 1),
        ("split", 1, 3),
        ("reverse", 2, 1),
        ("reverse", 1, 1),
        ("bonus", 0, 1),
        ("bonus", 1, False),
        ("split", 2.0, 1),
        ("split", 2, 0),
    ],
)
def test_invalid_ratios(kind, new, old):
    with pytest.raises(ValueError):
        Shares(kind=kind, new=new, old=old)


@pytest.mark.parametrize("amount", ["0", "-1", "100", "110", "NaN", "0.00001", 1.1])
def test_dividend_requires_valid_cash(amount):
    with pytest.raises(ValueError):
        view(CASH.model_copy(update={"terms": CASH.terms.model_copy(update={"amount": amount})}))


@pytest.mark.parametrize(
    "changes",
    [
        {"close_at": S[1].close_at},
        {"close_known_at": END + US},
        {"close_known_at": S[2].open_at},
    ],
)
def test_invalid_reference_close(changes):
    with pytest.raises(ValueError):
        view(CASH.model_copy(update={"terms": CASH.terms.model_copy(update=changes)}))


@pytest.mark.parametrize(
    "changes",
    [
        {"revision": 1},
        {"cancelled": True},
        {"available_at": S[1].open_at.replace(tzinfo=None)},
        {"instrument_id": "syn:BETA"},
        {"effective_at": S[2].open_at + US},
        {"provenance": A.provenance.model_copy(update={"sha256": "0" * 64})},
    ],
)
def test_invalid_action(changes):
    with pytest.raises(ValueError):
        view(SPLIT.model_copy(update=changes))


def test_ambiguous_or_conflicting_events():
    for other in (
        SPLIT,
        SPLIT.model_copy(update={"event_id": "other"}),
        SPLIT.model_copy(update={"revision": 1}),
        SPLIT.model_copy(update={"revision": 1, "terms": NAME.terms, "available_at": END}),
    ):
        with pytest.raises(ValueError):
            view(SPLIT, other)
    same_open = action(NAME.terms, event_id="rename")
    assert view(same_open, SPLIT).symbol_as_of == "SYNGROW"


def test_reject_stale_identity_and_invalid_chain():
    with pytest.raises(ValueError, match="Stale"):
        view(NAME, index=1, instrument=A)
    with pytest.raises(ValueError, match="chain"):
        view(NAME, action(Rename(kind="rename", old="WRONG", new="NEW")))
    with pytest.raises(ValueError):
        Rename(kind="rename", old="ABC", new="ABC")


def test_raw_gate_and_double_adjustment():
    for raw in (rows(0)[1:], view(SPLIT).bars, rows(0) + rows(0)):
        with pytest.raises(ValueError):
            view(SPLIT, rows=raw)
    with pytest.raises(ValueError):
        view(SPLIT, source=D.source.model_copy(update={"rights_status": RightsStatus.DENIED}))
    with pytest.raises(ValueError):
        view(SPLIT, sessions=(*S, S[0]))
    with pytest.raises(ValueError):
        view(SPLIT, at=END.replace(tzinfo=None))


def test_latest_visible_raw_correction_only():
    c = rows(0)[0]
    corrected = c.model_copy(
        update={
            "revision": 1,
            "quality_flags": (QualityFlag.CORRECTED,),
            "volume": 57,
            "available_at": END,
            "context": c.context.model_copy(update={"recorded_at": END}),
        }
    )
    raw = (*rows(0), corrected)
    assert view(SPLIT, rows=raw, at=END - US) == view(SPLIT, at=END - US)
    assert view(SPLIT, rows=raw).bars[0].volume == 114
    suspect = corrected.model_copy(update={"quality_flags": (QualityFlag.SUSPECT,)})
    with pytest.raises(ValueError, match="Blocked"):
        view(SPLIT, rows=(*rows(0), suspect))


def test_no_guessing_order_of_dividend_and_share_event():
    concurrent = action(SPLIT.terms, 3, event_id="second")
    with pytest.raises(ValueError, match="simultaneous"):
        view(CASH, concurrent)


def test_superseded_event_does_not_reappear_after_cancellation():
    cancelled = SPLIT.model_copy(
        update={
            "revision": 1,
            "available_at": S[1].close_at + timedelta(hours=23),
            "cancelled": True,
        }
    )
    assert cancelled.available_at > SPLIT.available_at
    assert view(cancelled, SPLIT).applied == ()


def test_bonus_then_reverse_non_integer_share_factor():
    bonus = action(Shares(kind="bonus", new=1, old=2), 1)
    reverse = action(Shares(kind="reverse", new=1, old=5), 2)
    result = view(reverse, bonus)
    assert result.share_factor == Fraction(3, 10)
    assert result.price_factor == Fraction(10, 3)
    assert result.bars[0].prices[0] == Fraction(2000, 3)


def test_unknown_calendar_date_and_missing_evidence():
    with pytest.raises(ValueError, match="known session"):
        view(SPLIT, sessions=S[:2])
    with pytest.raises(ValueError, match="prior session"):
        view(CASH, sessions=(S[0], S[1], S[3]))


def test_review_warning_is_preserved():
    c = rows(0)[0].model_copy(update={"quality_flags": (QualityFlag.LATE,)})
    r = view(SPLIT, rows=(c, *rows(0)[1:]))
    assert r.audit.status == "REVIEW"
    assert r.audit.warnings[0].code == "LATE"
