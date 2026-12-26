"""Independent SQLite durability boundaries for one local simulation pair."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .events import Record, Recovery, parse_line
from .run import h

COMMON = """
CREATE TABLE meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 role TEXT NOT NULL,pair TEXT NOT NULL,experiment TEXT NOT NULL,manifest TEXT NOT NULL,
 epoch INTEGER NOT NULL DEFAULT 0, instant TEXT NOT NULL);
PRAGMA user_version=2;
"""
ENGINE = """
CREATE TABLE claims(signal TEXT PRIMARY KEY, intent TEXT NOT NULL UNIQUE);
CREATE TABLE outbox(intent TEXT PRIMARY KEY, ref TEXT NOT NULL UNIQUE, body TEXT NOT NULL,
 status TEXT NOT NULL, sent_epoch INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
 reserved INTEGER NOT NULL CHECK(reserved>=0),filled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE receipts(trade TEXT PRIMARY KEY,intent TEXT NOT NULL REFERENCES outbox,
 qty INTEGER NOT NULL CHECK(qty>0), price TEXT NOT NULL, evidence TEXT NOT NULL);
CREATE TABLE positions(instrument TEXT PRIMARY KEY,quantity INTEGER NOT NULL);
CREATE TABLE children(trade TEXT PRIMARY KEY REFERENCES receipts, intent TEXT UNIQUE NOT NULL,
 qty INTEGER NOT NULL, trigger TEXT NOT NULL, price TEXT NOT NULL);
CREATE TABLE deferred_block(code TEXT PRIMARY KEY,opened TEXT NOT NULL);
CREATE TABLE blocks(code TEXT PRIMARY KEY);
CREATE TABLE progress(singleton INTEGER PRIMARY KEY CHECK(singleton=1),cursor INTEGER NOT NULL);
INSERT INTO progress VALUES(1,0);
CREATE TABLE timers(id TEXT PRIMARY KEY,due TEXT NOT NULL,body TEXT NOT NULL);
CREATE TABLE streams(stream TEXT NOT NULL,seq INTEGER NOT NULL,event_id TEXT UNIQUE NOT NULL,
 kind TEXT NOT NULL,observed TEXT NOT NULL,line BLOB NOT NULL,
 cause TEXT NOT NULL,source TEXT NOT NULL,occurrence INTEGER NOT NULL,
 phase INTEGER NOT NULL,pass_no INTEGER NOT NULL,
 PRIMARY KEY(stream,seq),UNIQUE(stream,cause,kind,source),UNIQUE(stream,cause,kind,occurrence));
CREATE VIEW journal AS SELECT seq,event_id,kind,observed,CAST(line AS TEXT) AS record
 FROM streams WHERE stream='economic' ORDER BY seq;
CREATE VIEW recovery AS SELECT seq,kind,observed,CAST(line AS TEXT) AS record
 FROM streams WHERE stream='recovery' ORDER BY seq;
CREATE TRIGGER immutable_update BEFORE UPDATE ON streams BEGIN
 SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER immutable_delete BEFORE DELETE ON streams BEGIN
 SELECT RAISE(ABORT,'append only'); END;
"""
VENUE = """
CREATE TABLE orders(seq INTEGER PRIMARY KEY,intent TEXT UNIQUE NOT NULL,ref TEXT UNIQUE NOT NULL,
 body TEXT NOT NULL,
 accepted TEXT NOT NULL,working TEXT NOT NULL,filled INTEGER NOT NULL DEFAULT 0,
 cancel_at TEXT, terminal_after TEXT, sealed INTEGER NOT NULL DEFAULT 0,
 ack_pending INTEGER NOT NULL DEFAULT 1);
CREATE TABLE cancels(id TEXT PRIMARY KEY, target TEXT UNIQUE REFERENCES orders(intent),
 requested TEXT NOT NULL);
CREATE TABLE slots(instrument TEXT NOT NULL,start TEXT NOT NULL,budget INTEGER NOT NULL,
 used INTEGER NOT NULL CHECK(used>=0 AND used<=budget),PRIMARY KEY(instrument,start));
CREATE TABLE deliveries(seq INTEGER PRIMARY KEY,trade TEXT NOT NULL UNIQUE,
 intent TEXT NOT NULL REFERENCES orders(intent),qty INTEGER NOT NULL CHECK(qty>0),
 price TEXT NOT NULL,
 start TEXT NOT NULL,evaluated TEXT NOT NULL,due TEXT NOT NULL,
 acknowledged INTEGER NOT NULL DEFAULT 0, UNIQUE(intent,start));
"""


def stamp(at: datetime):
    if at.utcoffset() is None:
        raise ValueError("Naive virtual time")
    return at.astimezone(UTC).isoformat(timespec="microseconds")


@contextmanager
def atomic(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def connect(path: Path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def new_pair(root):
    """Publish only after both SQLite files and all driver tables are closed."""
    root.parent.mkdir(parents=True, exist_ok=True)
    if root.exists() and (not root.is_dir() or root.is_symlink() or any(root.iterdir())):
        raise FileExistsError(root)
    with TemporaryDirectory(dir=root.parent, prefix=".pair-") as staging:
        yield Path(staging)
        # Windows cannot rename over an empty directory. Never remove its contents.
        if root.exists():
            root.rmdir()
        Path(staging).rename(root)


class Stores:
    def __init__(self, root: Path, experiment: str, manifest: str, at: datetime, *, create=False):
        self.experiment = experiment
        paths = [root / "engine.sqlite", root / "venue.sqlite"]
        if create:
            root.mkdir(parents=True, exist_ok=True)
            pair = uuid4().hex
            if any(p.exists() for p in paths):
                raise FileExistsError(root)
            for path, ddl in zip(paths, (ENGINE, VENUE), strict=True):
                path.touch(exist_ok=False)
                db = connect(path)
                try:
                    db.executescript(COMMON + ddl)
                    db.execute(
                        "INSERT INTO meta VALUES(1,?,?,?,?,0,?)",
                        (path.stem, pair, experiment, manifest, stamp(at)),
                    )
                finally:
                    db.close()
        self.engine = connect(paths[0])
        try:
            self.venue = connect(paths[1])
            pairs = set()
            for db, role in [(self.engine, "engine"), (self.venue, "venue")]:
                meta = db.execute("SELECT * FROM meta").fetchone()
                if (
                    not meta
                    or (meta["role"], meta["experiment"], meta["manifest"])
                    != (role, experiment, manifest)
                    or db.execute("PRAGMA user_version").fetchone()[0] != 2
                ):
                    raise ValueError("Wrong role, manifest or schema")
                pairs.add(meta["pair"])
            if len(pairs) != 1:
                raise ValueError("Mismatched stores")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.engine.close()
        if hasattr(self, "venue"):
            self.venue.close()

    def append(
        self,
        at,
        payload,
        cause,
        *,
        instrument=None,
        intent=None,
        order=None,
        trade=None,
        effective=None,
        evaluated=None,
        phase=2,
        source=None,
    ):
        if not self.engine.in_transaction:
            raise RuntimeError("Journal outside transaction")
        stream = "recovery" if isinstance(payload, Recovery) else "economic"
        group = (stream, cause, payload.kind)
        occurrence = self.engine.execute(
            "SELECT COUNT(*) FROM streams WHERE stream=? AND cause=? AND kind=?", group
        ).fetchone()[0]
        # A recovery observation is itself a new attempt. Economic events instead
        # identify the upstream action, independent of stream length or epoch.
        if stream == "recovery":
            source = occurrence
        key = h("source", cause, payload.kind, instrument, intent, order, trade, source)
        prior = self.engine.execute(
            "SELECT line FROM streams WHERE stream=? AND cause=? AND kind=? AND source=?",
            (*group, key),
        ).fetchone()
        if prior:
            old = parse_line(prior[0])
            if (old.payload, old.effective_at, old.evaluated_at) != (payload, effective, evaluated):
                raise ValueError("Conflicting event source")
            return
        last = self.engine.execute(
            "SELECT seq,observed,phase,pass_no FROM streams WHERE stream=? "
            "ORDER BY seq DESC LIMIT 1",
            (stream,),
        ).fetchone()
        seq = last["seq"] + 1 if last else 1
        pass_no = 0
        if last and last["observed"] == stamp(at):
            pass_no = last["pass_no"] + int(phase < last["phase"])
        r = Record(
            v=2,
            experiment=self.experiment,
            seq=seq,
            phase=phase,
            pass_no=pass_no,
            at=at,
            effective_at=effective,
            evaluated_at=evaluated,
            reported_at=at if effective else None,
            cause=cause,
            source_key=key,
            occurrence=occurrence,
            instrument=instrument,
            intent=intent,
            order=order,
            trade=trade,
            payload=payload,
        )
        self.engine.execute(
            "INSERT INTO streams VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                stream,
                seq,
                r.event_id,
                payload.kind,
                stamp(at),
                r.line(),
                cause,
                key,
                occurrence,
                phase,
                pass_no,
            ),
        )

    def lines(self, stream="economic"):
        for seq, (line,) in enumerate(
            self.engine.execute("SELECT line FROM streams WHERE stream=? ORDER BY seq", (stream,)),
            1,
        ):
            r = parse_line(line)
            if (
                r.seq != seq
                or r.experiment != self.experiment
                or (stream == "recovery") != isinstance(r.payload, Recovery)
            ):
                raise ValueError("Bad stream")
            yield line
