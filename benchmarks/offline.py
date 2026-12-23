"""Measure fixed, verified M1 workloads. Run from a locked source checkout."""

import argparse
import json
import platform
import sys
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from trading.data.storage import FrozenFeed, publish_dataset, query_as_of
from trading.data.synthetic import generate_session, generate_synthetic
from trading.data.validation import validate_dataset
from trading.research.aggregation import aggregate_as_of
from trading.research.indicators import indicators
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec
from trading.research.strategy import StrategyRegistry, StrategyState, StrategyVersion, rsi_fixture
from trading.simulation.events import canonical
from trading.simulation.replay import Session, paired

ROOT = Path(__file__).resolve().parents[1]
# Fixed strategy revision for equivalent decisions across benchmark runs.
REVISION = "c724a08c9c7871413333e66e4fcbd382632ef39a"
ALPHA = "syn:ALPHA"
RSI = FeatureSpec(minutes=1, name="rsi", period=2)
SCREEN = ScanConfig(
    version="screen-v1",
    capacity=2,
    specs=(RSI,),
    min_volume=1,
    min_turnover=Decimal(0),
    min_range_fraction=Decimal(0),
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def peak_rss_mib():
    if sys.platform not in ("linux", "darwin"):
        return None
    import resource

    divisor = 1024 if sys.platform == "linux" else 1024**2
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor, 2)


def summary(samples):
    return dict(
        samples_ns=samples,
        median_ms=median(samples) / 1e6,
        min_ms=min(samples) / 1e6,
        max_ms=max(samples) / 1e6,
    )


def once(root):
    timings = {}

    def measure(name, fn, *args, **kwargs):
        start = perf_counter_ns()
        result = fn(*args, **kwargs)
        timings[name] = perf_counter_ns() - start
        return result

    data = measure("generate", generate_synthetic, extended=True)
    coverage = measure("validate", validate_dataset, data)
    path = measure("publish", publish_dataset, root, data)
    feed = measure("verify_load", FrozenFeed, path)
    at = data.sessions[-1].open_at + timedelta(seconds=602)
    for label, source in (("disk", path), ("frozen", feed)):
        rows = measure("query_" + label, query_as_of, source, at, ALPHA)
        report = measure("scan_" + label, scan, source, "extended-7", at, SCREEN)
        if label == "disk":
            reference = (rows, report)
        else:
            require(reference == (rows, report), "Disk and frozen paths disagree")
    require(report.coverage["evaluated"] == 2, "Expected two evaluated instruments")
    registry = StrategyRegistry()
    registry.register(
        StrategyVersion(
            name="fixture", version="v1", source_commit=REVISION, features=(RSI,), ttl_seconds=10
        ),
        rsi_fixture,
    )
    states = [
        StrategyState(instrument_id=k, position=None, state_version="1") for k in report.watchlist
    ]

    def evaluate():
        return [registry.evaluate(report, state, at)[0] for state in states]

    decisions = measure("strategy_pair", evaluate)

    for minutes in (30, 120, 375):
        cut = data.sessions[0].open_at + timedelta(minutes=minutes, seconds=2)
        bars = measure(f"aggregate_{minutes}", aggregate_as_of, feed, ALPHA, "extended-5", cut)
        require(
            {n: len(w) for n, w in bars.items()} == {n: minutes // n for n in (1, 5, 15, 30)},
            "Unexpected interval coverage",
        )
        require(
            all(w.bar is not None for windows in bars.values() for w in windows), "Unexpected gap"
        )
        readings = measure(f"indicators_{minutes}", indicators, bars[1], 14)
        require(len(readings) == minutes and readings[-1].rsi.value is not None, "Missing readings")

    # Recompute from segment start at every close using the same clean bars.
    # No later revisions occur in this session. This isolates indicator CPU work.
    def recompute(windows):
        return tuple(indicators(windows[:n], 14)[-1] for n in range(1, len(windows) + 1))

    repeated = measure("indicator_prefixes_375", recompute, bars[1])
    require(repeated == readings, "Prefix readings disagree with complete series")

    session_feed = FrozenFeed(publish_dataset(root, generate_session()))

    def replay():
        session = Session(root / "replay", session_feed, paired(session_feed, REVISION))
        try:
            result = session.play()
            return result, b"".join(session.j.stores.lines())
        finally:
            session.close()

    result, log = measure("session", replay)
    hashes = [sha256(item).hexdigest() for item in (log, canonical(result))]
    golden = (ROOT / "tests/golden/replay.sha256").read_text().splitlines()
    require("base " + " ".join(hashes) in golden, "Replay fingerprint mismatch")
    require(
        result["result"] == "COMPLETE" and result["slots"] == 48 and result["trades"] == 4,
        "Unexpected replay outcome",
    )
    return timings, dict(
        rows=coverage.candle_rows,
        query_rows=len(rows),
        watchlist=list(report.watchlist),
        decision_keys=[d.decision_key for d in decisions],
        replay_hashes=hashes,
        slots=result["slots"],
        events=len(log.splitlines()),
        trades=result["trades"],
    )


def run(repeats=5, warmups=1):
    require(repeats >= 1 and warmups >= 0, "Invalid repetition count")
    samples = defaultdict(list)
    reference = None
    for index in range(warmups + repeats):
        with TemporaryDirectory(prefix="m1-r15-") as folder:
            elapsed, evidence = once(Path(folder))
        if reference is None:
            reference = evidence
        require(evidence == reference, "Workload changed across repetitions")
        if index >= warmups:
            for name, value in elapsed.items():
                samples[name].append(value)
    stages = {name: summary(values) for name, values in samples.items()}
    seconds = stages["session"]["median_ms"] / 1000
    return dict(
        schema="m1-r15-v1",
        seed=42,
        repeats=repeats,
        warmups=warmups,
        system=platform.system(),
        machine=platform.machine(),
        python=platform.python_version(),
        packages={name: version(name) for name in ("duckdb", "pyarrow", "pydantic")},
        strategy_revision=REVISION,
        trading_source_sha256=sha256(
            b"".join(
                file.relative_to(ROOT).as_posix().encode()
                + b"\0"
                + sha256(file.read_bytes()).digest()
                for file in sorted((ROOT / "trading").rglob("*.py"), key=lambda p: p.as_posix())
            )
        ).hexdigest(),
        lock_sha256=sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        harness_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        peak_process_rss_mib=peak_rss_mib(),
        workload=reference,
        stages=stages,
        slots_per_second=reference["slots"] / seconds,
        events_per_second=reference["events"] / seconds,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("Choose a new output file")
    encoded = json.dumps(run(args.repeats, args.warmups), indent=2, sort_keys=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8", newline="\n") as file:
            print(encoded, file=file)
    else:
        print(encoded)


if __name__ == "__main__":
    main()
