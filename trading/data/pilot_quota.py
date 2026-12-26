"""Rolling windows for simulated time only. No broker or network access."""

import sqlite3
from collections import deque
from contextlib import closing
from pathlib import Path


class RollingBudget:
    """One simulated user and limit profile per file, or one isolated memory instance."""

    def __init__(self, limits, state_path: Path | None):
        self._limits = limits
        self._times: deque[int] = deque()
        self._last = -1
        self._path = state_path.absolute() if state_path is not None else None
        if self._path is not None:
            with closing(sqlite3.connect(self._path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                    db.execute(
                        "CREATE TABLE simulation(id INTEGER PRIMARY KEY, "
                        "profile TEXT NOT NULL, last_ms INTEGER NOT NULL)"
                    )
                    db.execute("INSERT INTO simulation VALUES(1, ?, -1)", (str(limits),))
                    db.execute(
                        "CREATE TABLE attempts(at_ms INTEGER NOT NULL CHECK(at_ms>=0)) STRICT"
                    )
                    db.execute("CREATE INDEX by_time ON attempts(at_ms)")
                self._read_clock(db)
                db.commit()

    def _read_clock(self, db):
        row = db.execute("SELECT profile,last_ms FROM simulation WHERE id=1").fetchone()
        if not row or row[0] != str(self._limits) or type(row[1]) is not int or row[1] < -1:
            raise ValueError("Invalid simulated quota state or limit profile")
        return row[1]

    def reserve(self, now_ms: int) -> bool:
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("Expected nonnegative integer milliseconds")
        if self._path is None:
            if now_ms < self._last:
                raise ValueError("Expected nondecreasing monotonic milliseconds")
            self._last = now_ms
            while self._times and self._times[0] <= now_ms - self._limits[-1][0]:
                self._times.popleft()
            for duration, limit in self._limits:
                if len(self._times) >= limit and self._times[-limit] > now_ms - duration:
                    return False
            self._times.append(now_ms)
            return True

        # Never recreate a missing file or fall back to memory on a failed reservation.
        uri = self._path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            if now_ms < self._read_clock(db):
                raise ValueError("Expected nondecreasing monotonic milliseconds")
            db.execute("DELETE FROM attempts WHERE at_ms<=?", (now_ms - self._limits[-1][0],))
            allowed = all(
                db.execute(
                    "SELECT count(*) FROM attempts WHERE at_ms>?", (now_ms - duration,)
                ).fetchone()[0]
                < limit
                for duration, limit in self._limits
            )
            db.execute("UPDATE simulation SET last_ms=? WHERE id=1", (now_ms,))
            if allowed:
                db.execute("INSERT INTO attempts VALUES(?)", (now_ms,))
            db.commit()
            return allowed


class SnapshotBudget:
    """Share state_path across snapshot simulations for the same user and clock."""

    def __init__(self, *, state_path: Path | None = None):
        self._budget = RollingBudget(((1000, 8), (60_000, 240)), state_path)

    def reserve(self, operation: str, symbols: int, now_ms: int) -> bool:
        if type(operation) is not str or operation not in ("quote", "ltp", "ohlc"):
            raise ValueError("Operation outside synthetic snapshot scope")
        if type(symbols) is not int or not 1 <= symbols <= (1 if operation == "quote" else 50):
            raise ValueError("Invalid snapshot batch")
        return self._budget.reserve(now_ms)
