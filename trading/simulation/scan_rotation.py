"""Offline partial publication loss across a changing synthetic watchlist."""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset
from trading.research.identity import candle_key
from trading.research.scanner import PriorSessionCache, scan
from trading.research.snapshot import FeatureSpec, build_snapshot

from .scan_load import CONFIG, load_key, wide_roster

# A new pending order consumes the last research slot at minute four.
# At minute five the slot returns, but its occupant still lacks minute four.
CHECKPOINTS = (182, 242, 302, 312, 362, 422, 431.999999, 432)
ARRIVALS = {load_key(0): 362, load_key(1): 312, load_key(12): 312, load_key(10): 432}
SCREEN = CONFIG.model_copy(
    update=dict(
        version="m2520-v1",
        capacity=5,
        specs=(*CONFIG.specs, FeatureSpec(minutes=1, name="rsi", period=2)),
    )
)


def interrupted(data, arrivals):
    start = data.sessions[1].open_at
    rows = []
    for c in data.candles:
        if c.end_at == start + timedelta(minutes=4) and c.instrument_id in arrivals:
            offset = arrivals[c.instrument_id]
            if offset is None:
                continue
            at = start + timedelta(seconds=offset)
            context = c.context.model_copy(update={"recorded_at": at})
            c = c.model_copy(update={"available_at": at, "context": context})
        rows.append(c)
    return replace(data, candles=tuple(rows))


def checkpoint(feed, seconds, cache=None):
    session = feed.dataset.sessions[1]
    at = session.open_at + timedelta(seconds=seconds)
    pending = (load_key(1), load_key(2)) if 242 <= seconds < 302 else (load_key(1),)
    report = scan(
        feed,
        session.session_id,
        at,
        SCREEN,
        held=(load_key(0),),
        pending=pending,
        prior_cache=cache,
    )
    # A reserved slot alone says nothing about freshness. Review those inputs separately.
    monitors = {
        key: build_snapshot(
            feed, key, session.session_id, at, SCREEN.specs, config_version=SCREEN.version
        )
        for key in report.held + report.pending
    }
    return report, monitors


def rehearse(root):
    data = wide_roster(16)
    clean = FrozenFeed(publish_dataset(root / "control", data))
    feed = FrozenFeed(publish_dataset(root / "delayed", interrupted(data, ARRIVALS)))
    start = data.sessions[1].open_at
    delayed_keys = {
        c.instrument_id: candle_key(
            c.model_copy(
                update={"available_at": start + timedelta(seconds=ARRIVALS[c.instrument_id])}
            )
        )
        for c in data.candles
        if c.instrument_id in ARRIVALS and c.end_at == start + timedelta(minutes=4)
    }
    cache = PriorSessionCache()
    previous = ()
    samples = []
    for seconds in CHECKPOINTS:
        report, monitors = checkpoint(feed, seconds, cache)
        control, baseline = checkpoint(clean, seconds)
        if report.watchlist != control.watchlist or report.screen_key != control.screen_key:
            raise ValueError("Current publications changed the prior-session ranking")
        watch = report.watchlist
        research = set(watch) - set(monitors)
        expected = {key for key, arrival in ARRIVALS.items() if 242 <= seconds < arrival}
        ready = {r.instrument_id for r in report.rows if r.candidates}
        gaps = {r.instrument_id for r in report.rows if "INPUT_GAP" in r.reasons}
        impaired = {k for k, s in monitors.items() if not s.ready_at(report.as_of)}
        if (
            watch[: len(monitors)] != tuple(monitors)
            or len(watch) != SCREEN.capacity
            or ready != research - expected
            or gaps != research & expected
            or impaired != set(monitors) & expected
        ):
            raise ValueError("Partial outage coverage mismatch")
        # Compare actual feature values as well as eligibility at the same cutoff.
        reference = {r.instrument_id: r.snapshot for r in control.rows if r.snapshot}
        visible = {r.instrument_id: r.snapshot for r in report.rows if r.snapshot}
        for key in set(watch) - expected:
            actual, normal = (
                (monitors[key], baseline[key])
                if key in monitors
                else (visible[key], reference[key])
            )
            # Receipt time participates in identity. Only minute four may differ.
            keys = tuple(
                delayed_keys[key]
                if key in delayed_keys and ref.start_at == start + timedelta(minutes=3)
                else ref.content_key
                for ref in normal.inputs
            )
            if (
                actual.gaps
                or actual.features != normal.features
                or tuple(ref.content_key for ref in actual.inputs) != keys
            ):
                raise ValueError("Healthy or recovered inputs differ from control")
        samples.append(
            dict(
                seconds=seconds,
                watchlist=watch,
                added=sorted(set(watch) - set(previous)),
                removed=sorted(set(previous) - set(watch)),
                candidates=sorted(ready),
                research_gaps=sorted(gaps),
                monitor_gaps=sorted(impaired),
                capacity_omissions=report.coverage["capacity_omissions"],
            )
        )
        previous = watch
    return dict(synthetic_only=True, roster=16, capacity=SCREEN.capacity, samples=samples)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        print(json.dumps(rehearse(Path(folder)), sort_keys=True, indent=2))
