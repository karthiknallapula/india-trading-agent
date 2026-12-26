"""Process-death and matched-control checks for the synthetic driver."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from test_exchange import send
from test_protection import replay

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation.demo import ENTRY, SIGNAL, at, entry, open_demo
from trading.simulation.events import canonical, parse_line
from trading.simulation.replay import Session, paired


def kill(script, *args):
    env = dict(
        os.environ, PYTHONPATH=os.pathsep.join([str(Path.cwd()), str(Path(__file__).parent)])
    )
    result = subprocess.run([sys.executable, "-c", script, *map(str, args)], env=env, timeout=120)
    assert result.returncode == 73


@pytest.mark.parametrize("stage", ["CANCEL_COMMIT", "CANCEL_ACCEPTED"])
def test_cancel_crash(tmp_path, stage):
    kill(
        """
import os,sys
from pathlib import Path
from test_exchange import send
from test_protection import replay
with replay(Path(sys.argv[1])) as j:
    send(j,2)
    j.hook=lambda name: os._exit(73) if name==sys.argv[2] else None
    j.cancel_order(next(j.orders())[1])
""",
        tmp_path / "killed",
        stage,
    )
    with replay(tmp_path / "control") as control, replay(tmp_path / "killed", create=False) as j:
        send(control, 2)
        control.cancel_order(next(control.orders())[1])
        for engine in (j, control):
            engine.reconcile()
            engine.advance(at(1))
            engine.reconcile()
            assert engine.row(ENTRY)["reserved"] == 0
            assert engine.venue.db.execute("SELECT count(*) FROM cancels").fetchone()[0] == 1
            assert sum(b"CANCEL_REQUESTED" in line for line in engine.stores.lines()) == 1
        assert tuple(j.db.execute("SELECT status,attempts FROM cancel_outbox").fetchone()) == (
            "ACCEPTED",
            2 if stage == "CANCEL_COMMIT" else 1,
        )
        assert list(j.stores.lines()) == list(control.stores.lines())


def test_hold_only_if_work_affected(tmp_path):
    with closing(open_demo(tmp_path, create=True)) as j:
        j.reconcile(complete=False)
        j.reconcile()
        assert not list(j.stores.lines())
        assert any(b"HOLD" in line for line in j.stores.lines("recovery"))
        j.reconcile(complete=False)
        with pytest.raises(RuntimeError, match="Blocked"):
            j.admit(entry(j), SIGNAL)
        j.reconcile()
        assert [parse_line(line).payload.transition for line in j.stores.lines()] == [
            "OPEN",
            "RESOLVED",
        ]


def test_sources_are_local_and_duplicates_do_not_consume_sequences(tmp_path):
    with (
        closing(open_demo(tmp_path / "one", create=True)) as j,
        closing(open_demo(tmp_path / "two", create=True)) as control,
    ):
        with j.write():
            j.block("SIGN_FLIP")
        for engine in (j, control):
            with engine.write():
                engine.block("LOSS_CAP")
                engine._incident("LOSS_CAP", True)
                engine.block("LOSS_CAP", False)
        a, b = ([parse_line(line) for line in engine.stores.lines()] for engine in (j, control))
        assert [r.seq for r in a] == [1, 2, 3]
        assert [r.occurrence for r in a] == [0, 0, 1]
        assert [r.event_id for r in a[1:]] == [r.event_id for r in b]


def scenario(feed):
    p = paired(feed, "a" * 40)
    p = replace(p, limits=p.limits.model_copy(update={"positions": 1}))
    return replace(p, run=p.run.model_copy(update={"risk_profile": p.profiles()[0]}))


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("input"), generate_session())


@pytest.mark.parametrize(
    "stage,accepted,fills",
    [
        ("CP1", 0, 0),
        ("CP2", 0, 0),
        ("CP3", 1, 0),
        ("CP4", 1, 0),
        ("VENUE_COMMIT", 1, 1),
        ("BEFORE_ACK", 1, 1),
    ],
)
def test_interrupted_pass(tmp_path, dataset, stage, accepted, fills):
    root = tmp_path / "crash"
    kill(
        """
import os,sys
from pathlib import Path
from datetime import timedelta
from test_recovery import scenario,Session,FrozenFeed
feed=FrozenFeed(Path(sys.argv[1]))
s=Session(Path(sys.argv[2]),feed,scenario(feed))
s.play(until=s.session.open_at+timedelta(seconds=182))
def hook(name):
    if name==sys.argv[3]:
        if name=="VENUE_COMMIT" and not s.j.venue.db.execute("SELECT 1 FROM deliveries").fetchone():
            return
        os._exit(73)
s.j.hook=hook
s.play()
""",
        dataset,
        root,
        stage,
    )
    feed = FrozenFeed(dataset)
    p = scenario(feed)
    with pytest.raises(ValueError, match="checkpoint"):
        Session(root, feed, p, resume=True)
    report = Session.recover(root, feed, p)
    assert report["result"] == "INCOMPLETE_CRITICAL"
    assert "interrupted_pass" in report["issues"] and report["trades"] == fills
    with closing(sqlite3.connect(root / "venue.sqlite")) as venue:
        assert venue.execute("SELECT count(*) FROM orders").fetchone()[0] == accepted
        assert not venue.execute("SELECT 1 FROM deliveries WHERE acknowledged=0").fetchone()
    with closing(sqlite3.connect(root / "engine.sqlite")) as db:
        assert db.execute("SELECT report FROM driver").fetchone()[0] == canonical(report)
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == fills
        lines = [
            row[0]
            for row in db.execute("SELECT line FROM streams WHERE stream='economic' ORDER BY seq")
        ]
        if stage == "VENUE_COMMIT":
            recovery = b"".join(
                row[0]
                for row in db.execute(
                    "SELECT line FROM streams WHERE stream='recovery' ORDER BY seq"
                )
            )
            hashes = [
                sha256(data).hexdigest() for data in (b"".join(lines), canonical(report), recovery)
            ]
            golden = Path(__file__).parent / "golden/interrupted.sha256"
            assert [stage, *hashes] == golden.read_text().split()
        assert parse_line(lines[-1]).payload.result == report["result"]
        assert sum(parse_line(line).payload.kind == "FINAL" for line in lines) == 1
    with pytest.raises(ValueError, match="checkpoint"):
        Session.recover(root, feed, p)
    # Same interrupted boundary without process death. A second step must be refused.
    control = tmp_path / "control"
    with closing(Session(control, feed, p)) as s:
        s.play(until=s.session.open_at + timedelta(seconds=182))

        def stop(name):
            if name == stage and (
                name != "VENUE_COMMIT"
                or s.j.venue.db.execute("SELECT 1 FROM deliveries").fetchone()
            ):
                raise InterruptedError

        s.j.hook = stop
        with pytest.raises(InterruptedError):
            s.play()
        with pytest.raises(ValueError, match="checkpoint"):
            s.step(s.next_at())
    assert Session.recover(control, feed, p) == report
    with closing(sqlite3.connect(control / "engine.sqlite")) as db:
        assert [
            r[0]
            for r in db.execute("SELECT line FROM streams WHERE stream='economic' ORDER BY seq")
        ] == lines


def test_pair_creation_failure_never_publishes_partial_state(tmp_path, monkeypatch):
    from trading.simulation import stores

    original = stores.connect

    def fail_venue(path):
        if path.stem == "venue":
            raise OSError("failed to initialize venue")
        return original(path)

    root = tmp_path / "run"
    with monkeypatch.context() as patch:
        patch.setattr(stores, "connect", fail_venue)
        with pytest.raises(OSError, match="initialize venue"):
            open_demo(root, create=True)
    assert not root.exists()
    with closing(open_demo(root, create=True)):
        assert (root / "engine.sqlite").exists() and (root / "venue.sqlite").exists()


def test_resume_rolls_back_hot_engine_journal(tmp_path, dataset):
    feed = FrozenFeed(dataset)
    p = scenario(feed)
    with closing(Session(tmp_path, feed, p)) as s:
        s.step(s.next_at())
        done = s.done
    kill(
        """
import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=2")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE driver SET busy=1")
db.executemany("INSERT INTO research VALUES('x','x',zeroblob(16384),'x')",[()]*32)
os._exit(73)
""",
        tmp_path / "engine.sqlite",
    )
    assert (tmp_path / "engine.sqlite-journal").stat().st_size > 0
    with closing(Session(tmp_path, feed, p, resume=True)) as resumed:
        assert resumed.done == done
        assert not resumed.j.db.execute("SELECT 1 FROM research WHERE symbol='x'").fetchone()
        resumed.step(resumed.next_at())
