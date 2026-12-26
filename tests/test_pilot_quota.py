"""Shared simulated clocks and isolated pilot reservation evidence."""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from trading.data.pilot_quota import SnapshotBudget
from trading.data.upstox_pilot import ReadBudget


def test_two_readers_share_one_second_and_restart(tmp_path):
    path = tmp_path / "simulation.sqlite"
    start = Barrier(2)

    def requests(operation):
        budget = ReadBudget(state_path=path)
        start.wait(timeout=10)
        return sum(budget.reserve("GET", operation, 1, 0) for _ in range(50))

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(requests, ("minute_history", "full_quote"))) == 50
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from trading.data.upstox_pilot import ReadBudget
b = ReadBudget(state_path=Path(sys.argv[1]))
assert not b.reserve("GET", "minute_intraday", 1, 999)
""",
            str(path),
        ],
        check=True,
    )
    fresh = ReadBudget(state_path=path)
    with pytest.raises(ValueError, match="nondecreasing"):
        fresh.reserve("GET", "full_quote", 1, 998)
    assert fresh.reserve("GET", "full_quote", 1, 1000)


def test_snapshot_restart_and_profile_separation(tmp_path):
    path = tmp_path / "snapshots.sqlite"
    a = SnapshotBudget(state_path=path)
    b = SnapshotBudget(state_path=path)
    for tick in range(0, 30_000, 1000):
        for _ in range(4):
            assert a.reserve("ltp", 50, tick)
            assert b.reserve("ohlc", 1, tick)
        assert not a.reserve("quote", 1, tick + 999)
    with pytest.raises(ValueError, match="profile"):
        ReadBudget(state_path=path)
    restarted = SnapshotBudget(state_path=path)
    assert not restarted.reserve("quote", 1, 59999)
    assert restarted.reserve("quote", 1, 60000)


def test_no_fallback_on_missing_or_damaged_state(tmp_path):
    path = tmp_path / "simulation.sqlite"
    budget = ReadBudget(state_path=path)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM simulation")
    db.close()
    with pytest.raises(ValueError, match="state"):
        budget.reserve("GET", "minute_history", 1, 0)
    path.rename(tmp_path / "lost.sqlite")
    with pytest.raises(sqlite3.OperationalError):
        budget.reserve("GET", "minute_history", 1, 0)
    assert not path.exists()


@pytest.mark.parametrize("minutes,expiry", [(1, 60_000), (4, 1_800_000)])
def test_read_budget_long_windows_after_reopen(tmp_path, minutes, expiry):
    path = tmp_path / "history.sqlite"
    ReadBudget(state_path=path)
    # Seed an admissible prefix without thousands of individual disk commits.
    ticks = [m * 60_000 + s * 1000 for m in range(minutes) for s in range(10) for _ in range(50)]
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO attempts VALUES(?)", ((t,) for t in ticks))
        db.execute("UPDATE simulation SET last_ms=?", (ticks[-1],))
    db.close()
    b = ReadBudget(state_path=path)
    assert not b.reserve("GET", "full_quote", 1, expiry - 1)
    assert b.reserve("GET", "minute_history", 1, expiry)
