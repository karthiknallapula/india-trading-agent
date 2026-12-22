"""Independent restart controls and direct venue counts, including process death."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from trading.data.synthetic import generate_synthetic
from trading.simulation.clock import Clock, Work, first_bar
from trading.simulation.demo import ENTRY, SIGNAL, at, cancel, entry, open_demo, run
from trading.simulation.venue_store import Fenced


def golden(name):
    return [
        json.loads(line)
        for line in (Path(__file__).parent / "golden" / f"{name}.jsonl").read_text().splitlines()
    ]


def die(root, stage):
    script = """
import os,sys
from pathlib import Path
from decimal import Decimal
from trading.simulation.demo import open_demo,entry,at,ENTRY,SIGNAL
def hook(stage):
    if stage==sys.argv[2]:os._exit(73)
j=open_demo(Path(sys.argv[1]),create=True,hook=hook)
j.admit(entry(j),SIGNAL)
j.dispatch(ENTRY)
j.advance(at(182))
j.venue.record_fill(j.epoch,ENTRY,at(120),4,Decimal("99"),4)
hook("VENUE_COMMIT")
j.deliver()
"""
    assert (
        subprocess.run([sys.executable, "-c", script, str(root), stage], timeout=30).returncode
        == 73
    )


def fill(j):
    j.advance(at(182))
    j.venue.record_fill(j.epoch, ENTRY, at(120), 4, Decimal("99"), 4)
    j.deliver()


def projection(j):
    return [list(j.stores.lines())] + [
        list(map(tuple, j.db.execute(f"SELECT * FROM {table} ORDER BY rowid")))
        for table in ("claims", "receipts", "positions", "children", "blocks")
    ]


@pytest.mark.parametrize("case", golden("restart"), ids=lambda r: r["checkpoint"])
def test_process_death(tmp_path, case):
    stage = case["checkpoint"]
    die(tmp_path, stage)
    with (
        closing(open_demo(tmp_path)) as j,
        closing(open_demo(tmp_path / "control", create=True)) as ref,
    ):
        if stage == "CP1":
            assert j.row(ENTRY) is None
            assert j.admit(entry(j), SIGNAL)
            j.dispatch(ENTRY)
        assert not j.admit(entry(j), SIGNAL)
        ref.admit(entry(ref), SIGNAL)
        ref.dispatch(ENTRY, decline=stage == "CP2")
        ref.reconcile()
        row = j.row(ENTRY)
        assert (
            dict(
                checkpoint=stage,
                claimed=j.db.execute("SELECT count(*) FROM claims").fetchone()[0],
                accepted=j.venue.db.execute("SELECT count(*) FROM orders").fetchone()[0],
                reserved=row["reserved"],
                status=row["status"],
            )
            == case
        )
        assert not j.db.execute("SELECT * FROM positions").fetchall()
        if stage == "CP3":
            ops = [json.loads(line)["payload"] for line in j.stores.lines("recovery")]
            assert [v["operation"] for v in ops if v["checkpoint"] == "epoch-2"] == [
                "RECONCILE",
                "LOOKUP",
                "RESTORE",
            ]
        if stage != "CP2":
            fill(j)
            fill(ref)
        assert projection(j) == projection(ref)
        assert list(j.stores.lines("recovery")) != list(ref.stores.lines("recovery"))


@pytest.mark.parametrize("stage", ["VENUE_COMMIT", "BEFORE_ACK"])
def test_unacknowledged(tmp_path, stage):
    die(tmp_path, stage)
    with (
        closing(open_demo(tmp_path)) as j,
        closing(open_demo(tmp_path / "clean", create=True)) as ref,
    ):
        ref.admit(entry(ref), SIGNAL)
        ref.dispatch(ENTRY)
        fill(ref)
        ref.reconcile()
        assert j.venue.db.execute("SELECT acknowledged FROM deliveries").fetchone()[0] == 0
        j.deliver()
        assert j.venue.db.execute("SELECT acknowledged FROM deliveries").fetchone()[0] == 1
        assert projection(j) == projection(ref)
        assert j.db.execute("SELECT quantity FROM positions").fetchone()[0] == 4


def test_terminal_and_duplicate(tmp_path):
    assert run(tmp_path) == golden("late_fill")
    with closing(open_demo(tmp_path)) as j:
        assert j.row(ENTRY)["status"] == "CANCELLED"
        assert len(list(j.stores.lines())) == len(
            (tmp_path / "economic.jsonl").read_bytes().splitlines()
        )
        for db in (j.db, j.venue.db):
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert j.db.execute("SELECT SUM(qty) FROM children").fetchone()[0] == 6
        with pytest.raises(sqlite3.IntegrityError):
            j.db.execute("DELETE FROM streams")


def test_unproven(tmp_path):
    die(tmp_path, "CP2")
    with closing(open_demo(tmp_path, complete=False)) as j:
        assert j.row(ENTRY)["reserved"] == 10
        assert j.db.execute("SELECT code FROM blocks").fetchone()[0] == "UNKNOWN_WRITE"
        with pytest.raises(RuntimeError):
            j.admit(entry(j), SIGNAL)
        j.reconcile()
        assert j.row(ENTRY)["status"] == "NOT_ACCEPTED"
        assert not j.admit(entry(j), SIGNAL)
        with pytest.raises(RuntimeError):
            j.dispatch(ENTRY)
        assert not j.venue.db.execute("SELECT * FROM orders").fetchall()


def test_fencing_and_timers(tmp_path):
    with closing(open_demo(tmp_path, create=True)) as old:
        timer = Work(
            at=at(100),
            phase=2,
            substep=1,
            priority=1,
            source="engine",
            economic_seq=1,
            cause=ENTRY,
            instrument="syn:ALPHA",
        )
        old.admit(entry(old), SIGNAL, timer=timer)
        with closing(open_demo(tmp_path)) as new:
            assert new.timers() == [timer]
            with pytest.raises(Fenced):
                old.dispatch(ENTRY)
            with pytest.raises(Fenced):
                old.venue.accept(entry(old), old.now)
            new.dispatch(ENTRY)
            with pytest.raises(Fenced):
                old.venue.cancel(cancel(old), old.now, last_end=None)


def test_child_revalidation(tmp_path):
    def stop(stage):
        if stage == "CP2":
            raise InterruptedError

    with closing(open_demo(tmp_path, create=True)) as j:
        j.admit(entry(j), SIGNAL)
        j.dispatch(ENTRY)
        fill(j)
        i = j.db.execute("SELECT intent FROM children").fetchone()[0]
        j.hook = stop
        with pytest.raises(InterruptedError):
            j.dispatch(i)
    with closing(open_demo(tmp_path)) as j:
        with pytest.raises(ValueError):
            j.retry_child(i, lambda o, t: False)
        j.retry_child(i, lambda o, t: o.quantity == 4 and t == at(182) and o.owner_epoch == 2)
        with pytest.raises(RuntimeError):
            j.retry_child(i, lambda o, t: True)
        assert j.row(i)["attempts"] == 2
        assert (
            j.venue.db.execute("SELECT count(*) FROM orders WHERE intent=?", (i,)).fetchone()[0]
            == 1
        )


def test_conflict(tmp_path):
    run(tmp_path)
    with closing(open_demo(tmp_path)) as j:
        j.venue.db.execute("UPDATE deliveries SET price='98' WHERE seq=1")
        j.reconcile()
        assert j.db.execute("SELECT code FROM blocks").fetchone()[0] == "CONFLICTING_DUPLICATE"
        assert j.db.execute("SELECT quantity FROM positions").fetchone()[0] == 6
    with closing(open_demo(tmp_path)) as j:
        with pytest.raises(RuntimeError):
            j.admit(entry(j), SIGNAL)


def test_pair(tmp_path):
    run(tmp_path)
    with pytest.raises(FileExistsError):
        run(tmp_path)
    other = tmp_path / "other"
    run(other)
    (tmp_path / "venue.sqlite").unlink()
    with pytest.raises(sqlite3.OperationalError):
        open_demo(tmp_path)
    (other / "venue.sqlite").replace(tmp_path / "venue.sqlite")
    with pytest.raises(ValueError):
        open_demo(tmp_path)


def delayed(root, mode):
    clock = Clock(max_delivery_us=65_000_000)
    j = open_demo(root, create=True, clock=clock)
    try:
        j.admit(entry(j), SIGNAL)
        j.dispatch(ENTRY)
        j.advance(at(242))
        j.venue.record_fill(j.epoch, ENTRY, at(180), 4, Decimal("99"), 4, delay_us=63_000_000)
        j.advance(at(298))
        if mode == "restart":
            j.close()
            j = open_demo(root, clock=clock)
        elif mode == "matched":
            j.reconcile()
        else:
            assert j.row(ENTRY)["reserved"] == 10
            j.advance(at(305))
            j.deliver()
        i = j.db.execute("SELECT intent FROM children").fetchone()[0]
        j.dispatch(i)
        working = j.venue.db.execute("SELECT working FROM orders WHERE intent=?", (i,)).fetchone()[
            0
        ]
        j.advance(at(305))
        j.deliver()
        return working, projection(j)
    finally:
        j.close()


def test_reconcile_changes_child_time(tmp_path):
    result = delayed(tmp_path / "restart", "restart")
    assert result == delayed(tmp_path / "matched", "matched")
    late = delayed(tmp_path / "late", "late")
    session = generate_synthetic(extended=True).sessions[1]
    assert datetime.fromisoformat(result[0]) == at(299)
    assert first_bar(session, datetime.fromisoformat(result[0])) == at(300)
    assert first_bar(session, datetime.fromisoformat(late[0])) == at(360)
    assert late[1] != result[1]


def test_no_early_release(tmp_path):
    with closing(open_demo(tmp_path, create=True)) as j:
        j.admit(entry(j), SIGNAL)
        j.dispatch(ENTRY)
        fill(j)
        j.advance(at(239))
        j.venue.cancel(cancel(j), j.now, last_end=at(240))
        j.advance(at(240))
        j.reconcile()
        assert j.row(ENTRY)["reserved"] == 6
        j.advance(at(242))
        j.venue.record_fill(j.epoch, ENTRY, at(180), 2, Decimal("100"), 2, delay_us=30_000_000)
        j.advance(at(250))
        j.deliver()
        assert j.row(ENTRY)["reserved"] == 6
        j.advance(at(272))
        j.deliver()
        assert j.row(ENTRY)["reserved"] == 4
        j.reconcile()
        assert j.row(ENTRY)["reserved"] == 0


def test_terminal_seal_and_budget_rollback(tmp_path):
    with closing(open_demo(tmp_path, create=True)) as j:
        j.admit(entry(j), SIGNAL)
        j.dispatch(ENTRY)
        j.advance(at(239))
        j.venue.cancel(cancel(j), j.now, last_end=at(240))
        j.advance(at(242))
        with pytest.raises(sqlite3.IntegrityError):
            j.venue.record_fill(j.epoch, ENTRY, at(180), 2, Decimal("100"), 1)
        assert not j.venue.db.execute("SELECT * FROM slots").fetchall()
        j.reconcile()
        assert j.row(ENTRY)["reserved"] == 0
        with pytest.raises(ValueError):
            j.venue.record_fill(j.epoch, ENTRY, at(180), 2, Decimal("100"), 2)


def test_lost_history_blocks(tmp_path):
    run(tmp_path)
    with closing(open_demo(tmp_path)) as j:
        j.venue.db.execute("DELETE FROM deliveries WHERE seq=2")
        j.reconcile()
        assert j.db.execute("SELECT code FROM blocks").fetchone()[0] == "SYSTEM_UNCERTAINTY"
        assert j.db.execute("SELECT cursor FROM progress").fetchone()[0] == 2
