"""AUD-11: two instruments share entry controls but have independent exits."""

from decimal import Decimal as D

import pytest
from test_exchange import A, B, bar, market
from test_protection import replay, tick
from test_recovery import kill

from trading.simulation.demo import EXPERIMENT, at, entry
from trading.simulation.run import client_ref, entry_id, h

BETA = "syn:BETA"
PAIR = market(bands=(B, B.model_copy(update={"instrument": BETA})))


def settle_pair(j, start, alpha=None):
    j.advance(at(start + 62))
    for symbol, candle in ((A, alpha or bar(start)), (BETA, bar(start, instrument_id=BETA))):
        j.venue.settle(j.epoch, j.now, symbol, at(start), [candle])
    j.deliver()


def prepare(j):
    j.advance(at(4319))
    for symbol in (A, BETA):
        signal = h("pair", symbol)
        key = entry_id(EXPERIMENT, signal)
        order = entry(j).model_copy(
            update=dict(
                instrument_id=symbol,
                quantity=2,
                intent_id=key,
                client_ref=client_ref(key),
                expires_at=at(4379),
            )
        )
        assert j.admit(order, signal)
        j.dispatch(key)
    settle_pair(j, 4320)
    assert j.position(A) == j.position(BETA) == 2
    return next(j.orders(A, "PROTECT"))[1]


def assert_beta_flattened(j):
    tick(j, 4383)
    assert j.coverage(BETA)["VERIFIED"] == 2
    for start in range(4440, 4620, 60):
        settle_pair(j, start)
        j.monitor()
    tick(j, 4680)
    settle_pair(j, 4620)
    j.monitor()
    [(row, reduce)] = j.orders(BETA, "REDUCE")
    assert row["status"] == "ACCEPTED" and reduce.quantity == 2
    assert j.state_for(BETA)["deadline"] == 1
    settle_pair(j, 4740)
    assert j.position(BETA) == 0


@pytest.mark.parametrize("second", ["CP2", "CP3"])
def test_two_process_deaths_retire_only_fenced_stop(tmp_path, second):
    with replay(tmp_path, m=PAIR) as j:
        child = prepare(j)
    for checkpoint in ("CP2", second):
        kill(
            """
import os,sys
from pathlib import Path
from test_isolation import PAIR,replay
with replay(Path(sys.argv[1]),m=PAIR,create=False) as j:
    j.hook=lambda stage: os._exit(73) if stage==sys.argv[2] else None
    j.monitor()
""",
            tmp_path,
            checkpoint,
        )
    with replay(tmp_path, m=PAIR, create=False) as j:
        row = j.row(child.intent_id)
        if second == "CP3":
            assert (row["attempts"], row["status"], row["reserved"]) == (2, "ACCEPTED", 2)
            assert j.state_for(A)["reason"] is None
            tick(j, 4383)
            assert j.coverage(A)["VERIFIED"] == 2
            assert not list(j.orders(A, "REDUCE"))
            return
        assert (row["attempts"], row["status"], row["reserved"]) == (2, "NOT_ACCEPTED", 0)
        assert j.state_for(A)["reason"] == "PROTECT"
        assert j.db.execute(
            "SELECT 1 FROM observed WHERE instrument=? AND kind='COVERAGE_FAILURE'", (A,)
        ).fetchone()
        assert j.halted(BETA)
        j.monitor()
        assert len(list(j.orders(A, "REDUCE"))) == 1
        assert_beta_flattened(j)
        assert j.position(A) == 0


def test_unproven_stop_stays_reserved_while_beta_exits(tmp_path):
    with replay(tmp_path, m=PAIR) as j:
        child = prepare(j)

        def crash(stage):
            if stage == "CP2":
                raise InterruptedError

        j.hook = crash
        with pytest.raises(InterruptedError):
            j.monitor()
        j.hook = lambda stage: None
        j.reconcile()
        assert j.halted(BETA)
        j.request_exit(A, "STRATEGY")
        j.monitor()
        assert_beta_flattened(j)
        assert j.row(child.intent_id)["reserved"] == 2
        assert j.position(A) == 2 and not list(j.orders(A, "REDUCE"))


def test_flip_is_quarantined_across_restart(tmp_path):
    with replay(tmp_path, m=PAIR) as j:
        child = prepare(j)
        j.monitor()
        tick(j, 4383)
        j.intervene(A, D(99), survivor=child.intent_id)
        settle_pair(j, 4440, bar(4440, ("100", "101", "98", "100")))
        settle_pair(j, 4500)
        assert j.position(A) == -2
    with replay(tmp_path, m=PAIR, create=False) as j:
        assert j.halted(BETA)
        j.request_exit(A, "STRATEGY")
        j.request_exit(BETA, "STRATEGY")
        j.monitor()
        tick(j, 4563)
        assert not list(j.orders(A, "REDUCE"))
        assert len(list(j.orders(BETA, "REDUCE"))) == 1
        settle_pair(j, 4620)
        assert j.position(A) == -2 and j.position(BETA) == 0


def test_incomplete_snapshot_keeps_global_hold(tmp_path):
    with replay(tmp_path, m=PAIR) as j:
        prepare(j)
        j.reconcile(complete=False)
        j.monitor()
        assert all(
            next(j.orders(symbol, "PROTECT"))[0]["status"] == "READY" for symbol in (A, BETA)
        )


def test_unconfirmed_cancel_does_not_abort_monitor(tmp_path):
    with replay(tmp_path, m=PAIR) as j:
        child = prepare(j)
        j.monitor()
        tick(j, 4383)

        def crash(stage):
            if stage == "CANCEL_COMMIT":
                raise InterruptedError

        j.hook = crash
        with pytest.raises(InterruptedError):
            j.cancel_order(child)
        j.hook = lambda stage: None
        j.request_exit(A, "STRATEGY")
        j.request_exit(BETA, "STRATEGY")
        j.monitor()
        assert j.halted(BETA)
        tick(j, 4384)
        assert j.row(child.intent_id)["reserved"] == 2
        assert not list(j.orders(A, "REDUCE"))
        assert len(list(j.orders(BETA, "REDUCE"))) == 1
        with pytest.raises(RuntimeError, match="Unconfirmed cancellation"):
            j.cancel_order(child)
