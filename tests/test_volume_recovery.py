"""Cumulative counter recovery in synthetic replay."""

from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trading.simulation.volume_recovery import MINUTE, Reading, fixture, reconstruct, rehearse

SESSIONS, READINGS, EXPECTED = fixture()
SESSION = SESSIONS[-1]
SYMBOL = "syn:ALPHA"


def sample(i, total, epoch=0):
    at = SESSION.open_at + i * MINUTE
    return Reading(
        instrument_id=SYMBOL,
        session_id=SESSION.session_id,
        boundary=at,
        received=at,
        epoch=epoch,
        shares=total,
    )


def replay(rows, n):
    return reconstruct(SESSION, SYMBOL, rows, SESSION.open_at + n * MINUTE)


def test_reconnect_and_backfill():
    report = rehearse()
    assert report["verified_minutes"] == 64
    before, other, after, other_after = report["samples"]
    assert before["duplicates"] == after["duplicates"] == 1
    assert before["volumes"][3:5] == [None, None]
    assert before["issues"] == {4: "MISSING"} and before["total"] is None
    assert after["volumes"] == EXPECTED[SESSION.session_id, SYMBOL][:7]
    assert (
        other["volumes"] == other_after["volumes"] == EXPECTED[SESSION.session_id, "syn:BETA"][:7]
    )
    assert {k: v["unknown_minutes"] for k, v in report["cases"].items()} == dict(
        reset=1, conflict=2, regression=21, permanent_gap=2
    )


def test_missing_opening_baseline_is_not_zero():
    r = replay([sample(1, 1300), sample(2, 1300)], 2)
    assert r == dict(volumes=[None, 0], issues={0: "MISSING"}, duplicates=0, total=None)


def test_reset_even_if_counter_increases():
    rows = [sample(0, 100), sample(1, 140), sample(2, 200, 1), sample(3, 210, 1)]
    assert replay(rows, 3) == dict(
        volumes=[40, None, 10], issues={2: "RESET"}, duplicates=0, total=None
    )


def test_regression_latches_until_new_epoch():
    rows = [
        sample(0, 100),
        sample(1, 120),
        sample(2, 40),
        sample(3, 130),
        sample(4, 0, 1),
        sample(5, 7, 1),
    ]
    r = replay(rows, 5)
    assert r["volumes"] == [20, None, None, None, 7]
    assert r["issues"] == {2: "REGRESSION", 3: "UNTRUSTED", 4: "RESET"}
    assert r["total"] is None


def test_epoch_rollback_does_not_restore_trust():
    rows = [sample(0, 15, 2), sample(1, 200, 1), sample(2, 30, 2)]
    assert replay(rows, 2)["volumes"] == [None, None]


def test_conflict_visibility_and_order_independence():
    rows = [sample(i, 100 * i) for i in range(5)]
    conflict = sample(2, 210).model_copy(update={"received": rows[4].received})
    stream = [*rows, conflict, rows[2]]
    assert replay(stream, 3)["total"] == 300
    r = replay(stream, 4)
    assert r == replay(reversed(stream), 4)
    assert r == dict(
        volumes=[100, None, None, 100], issues={2: "CONFLICT"}, duplicates=1, total=None
    )


@given(st.lists(st.integers(0, 10**9), min_size=2, max_size=24), st.integers(0, 10**12))
def test_conservation_under_retransmission_and_loss(deltas, baseline):
    rows = [sample(0, baseline)]
    for i, delta in enumerate(deltas, 1):
        rows.append(sample(i, rows[-1].shares + delta))
    n = len(deltas)
    r = replay([*reversed(rows), *rows], n)
    assert r == dict(volumes=deltas, total=sum(deltas), issues={}, duplicates=n + 1)
    mid = n // 2
    missing = replay(rows[:mid] + rows[mid + 1 :], n)
    assert missing["volumes"] == deltas[: mid - 1] + [None, None] + deltas[mid + 1 :]
    assert missing["total"] is None


@pytest.mark.parametrize("value", [True, -1, 2.5, "100"])
def test_invalid_counts(value):
    with pytest.raises(ValueError):
        sample(0, value)


def test_invalid_timing():
    row = sample(1, 10)
    for change in (
        dict(received=SESSION.open_at),
        dict(boundary=row.boundary - timedelta(seconds=1)),
    ):
        with pytest.raises(ValueError):
            replay([row.model_copy(update=change)], 2)
    with pytest.raises(ValueError):
        replay([sample(25, 10)], 26)
    with pytest.raises(ValueError):
        reconstruct(SESSION, SYMBOL, [], SESSION.open_at.replace(tzinfo=None))
