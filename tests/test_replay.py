import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_DOWN, localcontext
from decimal import Decimal as D
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.research.scanner import scan
from trading.simulation.events import canonical, parse_line
from trading.simulation.port import LOCAL, SyntheticPort
from trading.simulation.replay import Session, paired
from trading.simulation.report import finalize, verify

GOLD = Path(__file__).parent / "golden"
COMMIT = "a" * 40


@pytest.fixture(scope="module")
def feed(tmp_path_factory):
    return FrozenFeed(publish_dataset(tmp_path_factory.mktemp("fixtures"), generate_session()))


@pytest.mark.parametrize(
    "expected", [json.loads(line) for line in (GOLD / "session.jsonl").read_text().splitlines()]
)
@pytest.mark.parametrize("low_precision", [False, True])
def test_frozen_session(tmp_path, feed, expected, low_precision):
    with localcontext() as ctx:
        if low_precision:
            ctx.prec = 5
            ctx.rounding = ROUND_DOWN
        check_frozen_session(tmp_path, feed, expected)


def check_frozen_session(tmp_path, feed, expected):
    case = expected["case"]
    s = Session(tmp_path / case, feed, paired(feed, COMMIT, case=case))
    try:
        report = s.play()
        log = b"".join(s.j.stores.lines())
        assert report["result"] == expected["result"]
        assert report["open"] == expected["open"]
        assert report["trades"] == expected["trades"]
        assert report["stress"] == D(expected["stress"])
        b = report["balance"]
        assert b["realized"] == D(expected["realized"])
        assert b["fees"] == D("18.03" if case == "lock" else "23.96")
        assert Fraction(b["equity"]) == 10000 - Fraction(b["fees"]) and b["pending"] == 0
        assert b["restricted"] == b["collateral"] == (400 if case == "lock" else 0)
        assert report["slots"] == 48 and not report["issues"]
        assert parse_line(log.splitlines(True)[-1]).payload.unresolved == (
            4 if case == "lock" else 0
        )
        assert parse_line(log.splitlines(True)[-1]).payload.result == expected["result"]
        assert (
            f"{case} {sha256(log).hexdigest()} {sha256(canonical(report)).hexdigest()}"
            in (GOLD / "replay.sha256").read_text().splitlines()
        )
        with pytest.raises(ValueError):
            finalize(s)
        if case == "base":
            asyncio.run(check_port(SyntheticPort(s.j)))
            s.j.db.execute("UPDATE receipts SET price='999'")
            with pytest.raises(ValueError, match="Trade mismatch"):
                verify(s, s.j.balance())
    finally:
        s.close()


async def check_port(port):
    snap = await port.reconcile()
    assert snap.cursor == len(snap.events) == 4
    assert tuple([e async for e in port.events()]) == snap.events
    assert (await port.lookup(snap.events[0].client_ref)).status == "FOUND"
    assert not (await port.reconcile(4)).events
    with pytest.raises(ValueError):
        await port.reconcile(5)


def test_prefix(tmp_path, feed):
    data = generate_session()
    last = data.candles[-1]
    changed = replace(
        data, candles=(*data.candles[:-1], last.model_copy(update={"volume": last.volume + 1}))
    )
    path = publish_dataset(tmp_path / "later", changed)
    later = FrozenFeed(path)
    assert feed.digest != later.digest
    prefixes = []
    for name, f, c in (("first", feed, COMMIT), ("second", later, "b" * 40)):
        s = Session(tmp_path / name, f, paired(f, c))
        try:
            at = s.session.open_at + timedelta(minutes=8, seconds=2)
            assert at < last.available_at
            assert s.play(until=at) is None
            if f is later:
                assert scan(path, s.session.session_id, at, s.spec.screen) == scan(
                    f, s.session.session_id, at, s.spec.screen
                )
            prefixes.append(b"".join(s.j.stores.lines()))
            assert b'"kind":"FILL"' in prefixes[-1] and b'"kind":"FINAL"' not in prefixes[-1]
            with pytest.raises(ValueError):
                finalize(s)
        finally:
            s.close()
    assert prefixes[0] == prefixes[1]


def test_restart(tmp_path, feed):
    script = """
import os,sys
from pathlib import Path
from datetime import timedelta
from trading.simulation.replay import Session,paired
from trading.data.storage import FrozenFeed,publish_dataset
from trading.data.synthetic import generate_session
p=Path(sys.argv[1])
f=FrozenFeed(publish_dataset(p/'input',generate_session()))
s=Session(p/'restart',f,paired(f,'a'*40))
s.play(until=s.session.open_at+timedelta(minutes=3,seconds=2))
assert s.j.db.execute('SELECT count(*) FROM activations').fetchone()[0]==2
os._exit(73)
"""
    assert subprocess.run([sys.executable, "-c", script, str(tmp_path)]).returncode == 73
    logs = []
    f = FrozenFeed(next((tmp_path / "input").rglob("manifest.json")).parent)
    for name in ("restart", "control"):
        s = Session(tmp_path / name, f, paired(f, COMMIT), resume=name == "restart")
        try:
            if name == "control":
                s.play(until=s.session.open_at + timedelta(minutes=3, seconds=2))
                s.j.reconcile()
            assert s.play()["result"] == "COMPLETE"
            logs.append(b"".join(s.j.stores.lines()))
        finally:
            s.close()
    assert logs[0] == logs[1]


def test_profiles(tmp_path, feed):
    p = paired(feed, COMMIT)
    assert p.run.experiment != paired(feed, COMMIT, fees="B").run.experiment
    with pytest.raises(ValueError, match="capability"):
        Session(
            tmp_path / "disabled", feed, p, capabilities=LOCAL.model_copy(update={"short": False})
        )
    with pytest.raises(ValueError, match="profile"):
        Session(tmp_path / "invalid", feed, replace(p, stress_fraction=D("0.25")))


def test_repeat_and_seal(tmp_path, feed):
    p = paired(feed, "b" * 40)
    s = Session(tmp_path, feed, p)
    try:
        s.play()
        assert (
            sha256(b"".join(s.j.stores.lines())).hexdigest()
            == (GOLD / "replay.sha256").read_text().split()[1]
        )
    finally:
        s.close()
    with pytest.raises(ValueError, match="checkpoint"):
        Session(tmp_path, feed, p, resume=True)


def test_seal_requires_exact_venue_schedule(tmp_path, feed):
    s = Session(tmp_path, feed, paired(feed, COMMIT))
    try:
        while (at := s.next_at()) is not None:
            s.step(at)
        db = s.j.venue.db
        for change in (
            "DELETE FROM evaluations WHERE rowid=1",
            "UPDATE evaluations SET cutoff='wrong' WHERE rowid=1",
            "UPDATE slots SET instrument='unexpected' WHERE rowid=1",
            "DELETE FROM slots WHERE rowid=1",
        ):
            db.execute("SAVEPOINT damage")
            assert db.execute(change).rowcount == 1
            with pytest.raises(ValueError, match="Venue schedule mismatch"):
                finalize(s)
            assert s.j.db.execute("SELECT final FROM driver").fetchone()[0] == 0
            db.execute("ROLLBACK TO damage")
            db.execute("RELEASE damage")
        assert finalize(s)["result"] == "COMPLETE"
    finally:
        s.close()
