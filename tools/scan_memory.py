"""M2.5.18. Measure Python allocation peaks separately from latency tests."""

import gc
import json
import tracemalloc
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset
from trading.research.scanner import PriorSessionCache
from trading.simulation.scan_load import _measure, delayed_roster


def profile(feed):
    if tracemalloc.is_tracing():
        raise RuntimeError("Run in a fresh process without allocation tracing")
    cache = PriorSessionCache()
    _measure(feed, 25, 2, prior_cache=cache)
    samples = []
    for lag in (2, 11, 12):
        before = gc.get_stats()
        tracemalloc.start()
        try:
            report, _ = _measure(feed, 25, lag, prior_cache=cache)
            current, peak = tracemalloc.get_traced_memory()
            after = gc.get_stats()
        finally:
            tracemalloc.stop()
        samples.append(
            dict(
                seconds_after_bar=lag,
                screen_key=report.screen_key,
                traced_bytes=current,
                peak_bytes=peak,
                collections_by_generation=[
                    b["collections"] - a["collections"] for a, b in zip(before, after, strict=True)
                ],
            )
        )
        del report
    return samples


def main():
    with TemporaryDirectory() as folder:
        feed = FrozenFeed(publish_dataset(Path(folder), delayed_roster(500)))
        result = dict(
            synthetic_only=True,
            size=500,
            capacity=25,
            manifest=feed.digest,
            gc_enabled=gc.isenabled(),
            gc_thresholds=gc.get_threshold(),
            samples=profile(feed),
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
