from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_lifecycle, generate_synthetic
from trading.data.universe import TradingChange, audit_selection, compare_rosters, reconstruct
from trading.domain import Direction, Eligibility, InstrumentStatus, RightsStatus
from trading.domain.reference import IST
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec

D = generate_lifecycle()
A, B, C = "syn:ALPHA", "syn:BETA", "syn:GAMMA"
LONG, SHORT = Direction.LONG, Direction.SHORT
S = D.sessions
OPEN = S[0].open_at
US = timedelta(microseconds=1)
M = timedelta(minutes=1)


def at(i=0, offset=timedelta(), data=D, changes=()):
    return reconstruct(data, S[i].session_id, S[i].open_at + offset, changes=changes)


def notice(state="SUSPENDED", when=OPEN, **updates):
    return TradingChange.model_validate(
        dict(
            state=state,
            effective_from=when,
            available_at=when,
            instrument_id=A,
            provenance=S[0].provenance,
        )
        | updates
    )


def member(view, key=A):
    return next(m for m in view.members if m.instrument_id == key)


def test_survivor_only_roster_loses_a_company_even_when_counts_match():
    early, late = at(), at(3)
    assert early.listed == (A, B)
    assert late.listed == (A, C)
    diff = compare_rosters(early, late)
    assert diff.missing == (B,) and diff.added == (C,)
    assert diff.renamed == ((A, "SYNALPHA", "SYNGROW"),)
    assert diff.reused == (("SYNBETA", B, C),)
    assert member(late, B).state == "DELISTED"
    assert member(late, C).first_effective_at == S[2].open_at
    assert late.eligible(LONG) == (A, C) and late.eligible(SHORT) == (A,)


def test_never_filter_by_price_history_or_future_listings():
    partial = replace(
        D, instruments=D.instruments[:3], eligibility=D.eligibility[:2], sessions=S[:2], candles=()
    )
    assert at(1, data=partial) == at(1)
    assert at(3, data=replace(D, candles=())) == at(3)
    assert member(at(2)).reasons == ("SPLIT_BOUNDARY",)
    assert C not in {m.instrument_id for m in at(1).members}
    assert member(at(2), C).directions == (LONG,)


@given(st.permutations(D.instruments), st.permutations(D.eligibility), st.integers(0, 3))
def test_input_order_does_not_influence_decisions(instruments, eligibility, i):
    assert at(i) == at(
        i, data=replace(D, instruments=tuple(instruments), eligibility=tuple(eligibility))
    )


def test_opening_reference_and_delayed_listing():
    listing = D.instruments[-1]
    delayed = listing.model_copy(update={"available_at": S[2].open_at + US})
    data = replace(D, instruments=(*D.instruments[:-1], delayed))
    assert C not in at(2, data=data).listed
    r = at(2, US, data)
    assert C in r.listed and not member(r, C).directions
    assert "UNAVAILABLE_AT_OPEN" in member(r, C).reasons
    assert C in at(3, data=data).eligible(LONG)


def test_announced_future_ipo_effective_intraday():
    start = OPEN + M
    ipo = D.instruments[0].model_copy(
        update={"instrument_id": "syn:IPO", "symbol": "IPO", "effective_from": start}
    )
    permission = D.eligibility[0].model_copy(
        update={"instrument_id": "syn:IPO", "effective_from": start}
    )
    data = replace(D, instruments=(*D.instruments, ipo), eligibility=(*D.eligibility, permission))
    assert at(0, M - US, data) == at(0, M - US)
    assert "syn:IPO" in at(0, M, data).listed
    assert "syn:IPO" not in at(0, M, data).eligible(LONG)
    assert "syn:IPO" in at(1, data=data).eligible(LONG)


def test_suspension_is_not_delisting_and_resumption_waits_for_open():
    halt = notice()
    resume = notice("RESUMED", OPEN + M)
    changes = (resume, halt)
    before = at(changes=changes)
    assert before.listed == (A, B) and member(before).state == "SUSPENDED"
    assert before.eligible(LONG) == (B,)
    after = at(0, M, changes=changes)
    assert member(after).state == "ACTIVE"
    assert not member(after).directions
    assert A in at(1, changes=changes).eligible(LONG)
    assert not compare_rosters(before, after).missing


def test_only_known_effective_suspensions_block():
    delayed = notice(when=OPEN + M, available_at=OPEN + 2 * M)
    assert at(0, 2 * M - US, changes=(delayed,)) == at(0, 2 * M - US)
    assert not member(at(0, 2 * M, changes=(delayed,))).directions
    early = notice(when=OPEN + M, available_at=OPEN - US)
    assert at(changes=(early,)) == at()
    assert member(at(0, M, changes=(early,))).state == "SUSPENDED"


def test_delisting_and_no_reactivation():
    end = notice("DELISTED", S[3].open_at)
    assert at(1, changes=(end,)) == at(1)
    assert at(3, changes=(end,)).listed == (C,)
    with pytest.raises(ValueError):
        at(3, M, changes=(end, notice("RESUMED", S[3].open_at + M)))
    with pytest.raises(ValueError, match="reused"):
        at(1, changes=(notice("DELISTED", OPEN + M),))


@pytest.mark.parametrize(
    "changes",
    [
        (notice(), notice()),
        (notice("RESUMED"),),
        (notice(), notice(when=OPEN + M)),
        (notice(instrument_id="syn:ABSENT"),),
        (notice(provenance=S[0].provenance.model_copy(update={"sha256": "0" * 64})),),
    ],
)
def test_bad_notices(changes):
    with pytest.raises(ValueError):
        at(0, M, changes=changes)


def test_late_eligibility_correction_is_not_retroactive():
    original = D.eligibility[0]
    correction = original.model_copy(
        update={"available_at": OPEN + M, "long": Eligibility.INELIGIBLE}
    )
    data = replace(D, eligibility=(*D.eligibility, correction))
    assert at(0, M - US, data) == at(0, M - US)
    assert member(at(0, M, data)).directions == (SHORT,)
    assert member(at(1, data=data)).directions == (SHORT,)


def test_no_permission_fallback_after_newer_record_expires():
    update = D.eligibility[0].model_copy(update={"effective_from": OPEN, "effective_to": OPEN + M})
    data = replace(D, eligibility=(*D.eligibility, update))
    assert member(at(0, M - US, data)).directions == (LONG, SHORT)
    m = member(at(0, M, data))
    assert not m.directions and "MISSING_ELIGIBILITY" in m.reasons


@pytest.mark.parametrize("field", ["short", "short_research_screen"])
@pytest.mark.parametrize("status", [Eligibility.INELIGIBLE, Eligibility.UNKNOWN])
def test_independent_short_restrictions(field, status):
    changed = D.eligibility[0].model_copy(update={field: status})
    data = replace(D, eligibility=(changed, *D.eligibility[1:]))
    assert member(at(data=data)).directions == (LONG,)


def test_late_positive_permission_cannot_unlock_at_open():
    late = D.eligibility[-1].model_copy(update={"available_at": S[3].open_at + US})
    data = replace(D, eligibility=(*D.eligibility[:-1], late))
    assert not member(at(3, M, data), C).directions


def test_inactive_and_unknown_references_never_imply_permission():
    for status in (InstrumentStatus.UNKNOWN, InstrumentStatus.INACTIVE):
        data = generate_synthetic()
        first = data.instruments[0].model_copy(update={"status": status})
        data = replace(data, instruments=(first, *data.instruments[1:]))
        s = data.sessions[0]
        r = reconstruct(data, s.session_id, s.open_at)
        assert member(r).state == "UNKNOWN" and not member(r).directions
        with pytest.raises(ValueError, match="Unresolved"):
            compare_rosters(r, reconstruct(data, s.session_id, s.open_at + M))


def test_ambiguous_symbols_and_references():
    extra = D.instruments[0].model_copy(update={"instrument_id": "syn:OTHER"})
    for data in [
        replace(D, instruments=(*D.instruments, extra)),
        replace(D, instruments=(*D.instruments, D.instruments[0])),
        replace(D, eligibility=(*D.eligibility, D.eligibility[0])),
        replace(D, sessions=(*S, S[0])),
        replace(D, instruments=()),
        replace(D, source_spec=b"modified"),
        replace(D, source=D.source.model_copy(update={"rights_status": RightsStatus.UNCLEAR})),
    ]:
        with pytest.raises(ValueError):
            at(data=data)


def test_time_boundaries_and_comparison_scope():
    assert reconstruct(D, S[0].session_id, OPEN.astimezone(IST)) == at()
    for t in (OPEN - US, S[0].close_at, OPEN.replace(tzinfo=None)):
        with pytest.raises(ValueError):
            reconstruct(D, S[0].session_id, t)
    with pytest.raises(ValueError):
        compare_rosters(at(1), at())
    with pytest.raises(ValueError):
        compare_rosters(at(), at(1, data=generate_lifecycle(seed=43)))
    with pytest.raises(ValueError):
        at().eligible("LONG")


def test_pre_ranking_parity_with_existing_scanner(tmp_path):
    feed = FrozenFeed(publish_dataset(tmp_path, D))
    config = ScanConfig(
        version="universe-v1",
        capacity=3,
        min_volume=1,
        min_turnover=Decimal(0),
        min_range_fraction=Decimal(0),
        specs=(FeatureSpec(minutes=1, name="sma", period=3),),
    )
    for i, day in enumerate(S):
        offset = 4 * M + timedelta(seconds=2)
        report = scan(feed, day.session_id, day.open_at + offset, config)
        assert {r.instrument_id: r.directions for r in report.rows} == {
            m.instrument_id: m.directions for m in at(i, offset).members
        }


def test_selection_detects_survivors_and_future_entrants():
    early, late = at(), at(3)
    result = audit_selection(early, LONG, late.eligible(LONG))
    assert not result.matches and result.missing == (B,) and result.unexpected == (C,)
    assert audit_selection(early, LONG, (B, A)).matches
    assert audit_selection(early, SHORT, (A, B)).unexpected == (B,)


def test_suspensions_preserve_listing_but_remove_eligibility():
    suspended = at(changes=(notice(),))
    assert audit_selection(suspended, LONG, (B,)).matches
    assert audit_selection(suspended, LONG, suspended.listed).unexpected == (A,)


@pytest.mark.parametrize("bad", [(A, A), ("SYNALPHA",), [A], (False,)])
def test_selection_rejects_unstable_or_duplicate_keys(bad):
    with pytest.raises(ValueError):
        audit_selection(at(), LONG, bad)


def test_missing_eligibility_cannot_pass_an_empty_selection():
    snapshot = at(data=replace(D, eligibility=()))
    report = audit_selection(snapshot, LONG, ())
    assert not report.matches and report.unresolved == (A, B)


def test_reject_orphan_delisting():
    with pytest.raises(ValueError, match="prior listing"):
        at(3, data=replace(D, instruments=tuple(i for i in D.instruments if i != D.instruments[1])))


def test_direction_specific_unknown_is_not_a_clean_match():
    result = audit_selection(at(), SHORT, (A,))
    assert not result.matches and result.unresolved == (B,)
    assert audit_selection(at(), LONG, (A, B)).matches


def test_no_screening_during_session_break():
    data = generate_synthetic(extended=True)
    day = data.sessions[1]
    with pytest.raises(ValueError, match="continuous"):
        reconstruct(data, day.session_id, day.segments[0].close_at)
