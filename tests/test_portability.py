"""R16: compare fresh interpreters, then check portable evidence against shared goldens."""

import ast
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, getcontext
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import duckdb

from trading.data.storage import FrozenFeed, publish_dataset, query_as_of
from trading.data.synthetic import generate_session, generate_synthetic
from trading.research.identity import candle_key, logical_key
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec
from trading.research.strategy import StrategyRegistry, StrategyState, StrategyVersion, rsi_fixture

ROOT = Path(__file__).resolve().parents[1]
GOLD = ROOT / "tests/golden/portability.json"


def evidence(root, zone, paired):
    data = generate_session() if paired else generate_synthetic(extended=True)
    path = publish_dataset(root, data)
    feed = FrozenFeed(path)
    sid = "paired-6" if paired else "extended-7"
    session = next(s for s in data.sessions if s.session_id == sid)
    at = (session.open_at + timedelta(seconds=182 if paired else 602)).astimezone(ZoneInfo(zone))
    rows = query_as_of(path, at)
    assert rows and rows == query_as_of(feed, at)
    assert all(type(value) is Decimal for c in rows for value in (c.open, c.high, c.low, c.close))
    specs = (FeatureSpec(minutes=1, name="rsi", period=2),)
    config = ScanConfig(
        version="screen-v1",
        capacity=2,
        specs=specs,
        min_volume=1,
        min_turnover=Decimal("0E-8"),
        min_range_fraction=Decimal("-0"),
    )
    report = scan(feed, sid, at, config)
    registry = StrategyRegistry()
    registry.register(
        StrategyVersion(
            name="fixture", version="v1", source_commit="a" * 40, features=specs, ttl_seconds=10
        ),
        rsi_fixture,
    )
    state = StrategyState(instrument_id="syn:ALPHA", position=None, state_version="1")
    (result,) = registry.evaluate(report, state, report.as_of)
    return dict(
        portable=dict(
            minutes=logical_key("known-minutes", [candle_key(c) for c in rows]),
            partitions=sorted(a.relative_path for a in feed.manifest.artifacts),
            config=report.config_hash,
            screen=report.screen_key,
            snapshot=result.snapshot_key,
            decision=result.decision_key,
            signal=result.signal_key,
        ),
        local=dict(
            manifest=feed.digest, snapshot=result.snapshot_id, candidate=result.candidate_id
        ),
    )


def probe():
    root, zone, precision, clock = sys.argv[1:]
    if hasattr(time, "tzset"):
        time.tzset()
        assert datetime.fromtimestamp(1700000000, UTC).astimezone().utcoffset() == (
            timedelta(0) if zone == "UTC" else timedelta(hours=5, minutes=30)
        )
    ctx = getcontext()
    ctx.prec = int(precision)
    if ctx.prec == 5:
        ctx.rounding = ROUND_DOWN
    connect = duckdb.connect
    initial = []

    def configured(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute("SET TimeZone = ?", [zone])
        initial.append(db.execute("SELECT current_setting('TimeZone')").fetchone()[0])
        return db

    with (
        patch.object(duckdb, "connect", configured),
        patch.object(time, "time", return_value=float(clock)),
    ):
        results = [evidence(Path(root), zone, paired) for paired in (False, True)]
    assert initial and set(initial) == {zone}
    print(json.dumps(results, sort_keys=True))


def test_process_portability(tmp_path):
    baseline = None
    for i, (seed, zone, precision, clock) in enumerate(
        (
            (0, "UTC", 28, 1600000000),
            (12345, "UTC", 28, 1600000000),
            (0, "Asia/Kolkata", 28, 1600000000),
            (0, "UTC", 5, 1600000000),
            (0, "UTC", 28, 1900000000),
            (12345, "Asia/Kolkata", 5, 1900000000),
        )
    ):
        command = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0,'tests'); from test_portability import probe; probe()",
            str(tmp_path / str(i)),
            zone,
            str(precision),
            str(clock),
        ]
        result = json.loads(
            subprocess.check_output(
                command,
                cwd=ROOT,
                env=dict(os.environ, PYTHONHASHSEED=str(seed), TZ=zone),
                text=True,
            )
        )
        if baseline is None:
            baseline = result
        assert result == baseline, (seed, zone, precision, clock)
    assert [r["portable"] for r in baseline] == json.loads(GOLD.read_text())


def test_no_direct_wall_clock_reads():
    for path in (ROOT / "trading").rglob("*.py"):
        if path.name == "__main__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        direct = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "time"
            for alias in node.names
            if alias.name in {"time", "time_ns"}
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = node.func
            if isinstance(target, ast.Name):
                assert target.id not in direct, (path, node.lineno)
            if isinstance(target, ast.Attribute):
                assert target.attr not in {"now", "utcnow", "today", "time_ns"}, (path, node.lineno)
                assert ast.unparse(target) != "time.time", (path, node.lineno)
