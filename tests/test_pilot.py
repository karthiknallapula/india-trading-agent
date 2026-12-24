from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading.data.pilot import MINUTE, Observation, Window, assess
from trading.data.pilot_quota import SnapshotBudget
from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain import QualityFlag, RightsStatus
from trading.research.aggregation import aggregate_as_of

DATA = generate_synthetic()
FIRST = DATA.candles[0]


def observation(c=FIRST, **changes):
    return Observation.model_validate(
        dict(
            candle=c,
            label="start",
            unit="ms",
            epoch=int(c.start_at.timestamp()) * 1000,
            received_at=c.available_at,
            uncertainty_ms=0,
            volume_kind="interval_shares",
        )
        | changes
    )


def window(**changes):
    return Window.model_validate(
        dict(
            source=DATA.source,
            instrument=DATA.instruments[0],
            session=DATA.sessions[0],
            start=FIRST.start_at,
            end=FIRST.end_at,
            as_of=FIRST.end_at + timedelta(seconds=5),
            observations=(observation(),),
        )
        | changes
    )


def test_roundtrip_matches_existing_replay(tmp_path):
    w = Window.model_validate_json(window().model_dump_json())
    path = publish_dataset(tmp_path, DATA)
    bar = aggregate_as_of(path, FIRST.instrument_id, w.session.session_id, w.as_of, (1,))[1][0].bar
    assert assess(w).candles == bar.inputs == (FIRST,)
    end = observation(label="end", unit="s", epoch=int(FIRST.end_at.timestamp()))
    assert assess(window(observations=(end,))).candles == (FIRST,)


@pytest.mark.parametrize(
    "changes",
    [
        {"epoch": int(FIRST.start_at.timestamp())},
        {"epoch": True},
        {"unit": "auto"},
        {"label": "end"},
        {"volume_kind": "cumulative"},
        {"volume_kind": "depth"},
        {"received_at": FIRST.start_at},
        {"received_at": FIRST.available_at + MINUTE},
        {"received_at": FIRST.end_at.replace(tzinfo=None)},
        {"uncertainty_ms": -1},
        {"uncertainty_ms": 5001},
        {"unknown": 1},
    ],
)
def test_invalid_evidence(changes):
    with pytest.raises(ValueError):
        observation(**changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"volume": False},
        {"volume": 0},
        {"volume": 1.2},
        {"volume": -1},
        {"close": "100.16"},
        {"open": 100.0},
        {"low": "101.00"},
        {"quality_flags": (QualityFlag.UNKNOWN_VOLUME,)},
        {"is_complete": False},
        {"revision": 1},
        {"instrument_id": "syn:OTHER"},
    ],
)
def test_untrusted_candle_revalidated(changes):
    with pytest.raises(ValueError):
        assess(window(observations=(observation(FIRST.model_copy(update=changes)),)))


def test_missing_and_late_are_explicit_no_partial_output():
    rows = tuple(observation(c) for c in DATA.candles[:3])
    end = FIRST.start_at + 4 * MINUTE
    w = window(end=end, as_of=end, observations=rows[::-1])
    result = assess(w)
    assert result.missing == (end - MINUTE,)
    assert result.late == (FIRST.end_at,)
    assert result.candles == ()
    assert assess(window(observations=())).missing == (FIRST.start_at,)


def test_revision_arrival_never_falls_back():
    first, correction = map(observation, DATA.candles[3:5])
    c = first.candle
    w = window(start=c.start_at, end=c.end_at, as_of=c.available_at, observations=(first,))
    assert assess(w).candles == (c,)
    changed = w.model_copy(update={"observations": (correction, first)})
    with pytest.raises(ValueError, match="Future"):
        assess(changed)
    later = changed.model_copy(update={"as_of": correction.candle.available_at})
    assert assess(later).late == (c.start_at,)
    assert not assess(later).candles
    with pytest.raises(ValueError, match="revision"):
        assess(later.model_copy(update={"observations": (correction,)}))


def test_conservative_deadline_and_uncertainty():
    for margin, ok in [(3000, True), (3001, False)]:
        w = window(observations=(observation(uncertainty_ms=margin),))
        assert bool(assess(w).candles) == ok
    assert not assess(
        window(as_of=FIRST.available_at, observations=(observation(uncertainty_ms=1),))
    ).candles


@pytest.mark.parametrize(
    "changes",
    [
        {"source": DATA.source.model_copy(update={"rights_status": s})}
        for s in (RightsStatus.DENIED, RightsStatus.UNCLEAR)
    ]
    + [
        {"source": DATA.source.model_copy(update={"source_sha256": "0" * 64})},
        {"session": DATA.sessions[1]},
        {"instrument": DATA.instruments[1]},
        {"start": FIRST.start_at - MINUTE},
        {"as_of": FIRST.end_at},
        {"start": FIRST.start_at + timedelta(seconds=1)},
        {"observations": (observation(), observation())},
        {"instrument": DATA.instruments[0].model_copy(update={"effective_to": FIRST.start_at})},
    ],
)
def test_fail_closed_even_on_model_copy(changes):
    with pytest.raises(ValueError):
        assess(window().model_copy(update=changes))


@pytest.mark.parametrize(
    "op,n",
    [
        ("order", 1),
        ("account", 1),
        ("history", 1),
        ("ltp", 51),
        ("quote", 2),
        ("ohlc", 0),
        ("ltp", True),
    ],
)
def test_operation_scope(op, n):
    with pytest.raises(ValueError):
        SnapshotBudget().reserve(op, n, 0)


def test_shared_budget_boundaries_and_retries():
    budget = SnapshotBudget()
    for second in range(30):
        t = second * 1000
        assert all(budget.reserve("ltp", 50, t) for _ in range(8))
        assert not budget.reserve("ohlc", 50, t + 999)
    assert not budget.reserve("quote", 1, 59999)
    assert budget.reserve("quote", 1, 60000)
    with pytest.raises(ValueError):
        budget.reserve("quote", 1, 59999)


@given(st.lists(st.integers(0, 2000), min_size=10, max_size=100))
def test_rolling_budget_against_full_log(times):
    budget = SnapshotBudget()
    log = []
    for t in sorted(times):
        allowed = sum(t - x < 1000 for x in log) < 8 and sum(t - x < 60000 for x in log) < 240
        assert budget.reserve("ltp", 1, t) == allowed
        if allowed:
            log.append(t)
