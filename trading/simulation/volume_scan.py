"""Offline propagation of synthetic counter gaps into required scanner features."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.domain.market import QualityFlag
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec

from .volume_recovery import MINUTE, fixture, reconstruct

TARGET = "syn:ALPHA"
OTHER = "syn:BETA"
SCREEN = ScanConfig(
    version="m2522-v1",
    capacity=2,
    min_volume=1,
    min_turnover=Decimal(0),
    min_range_fraction=Decimal(0),
    specs=(
        FeatureSpec(minutes=1, name="volume_ratio", period=3),
        FeatureSpec(minutes=1, name="vwap_proxy"),
    ),
)


def counter_dataset(readings):
    """Rebuild the final ALPHA session from price templates and observed counters."""
    data = generate_session()
    session = data.sessions[-1]

    def selected(symbol, sid):
        return symbol == TARGET and sid == session.session_id

    rows = [c for c in data.candles if not selected(c.instrument_id, c.context.session_id)]
    prices = sorted(
        (c for c in data.candles if selected(c.instrument_id, c.context.session_id)),
        key=lambda c: c.end_at,
    )
    stream = [r for r in readings if selected(r.instrument_id, r.session_id)]
    times = {c.available_at for c in prices} | {r.received for r in stream}
    published = {}
    for at in sorted(times):
        volumes = reconstruct(session, TARGET, stream, at)["volumes"]
        for i, volume in enumerate(volumes):
            template = prices[i]
            if template.available_at > at:
                continue
            old = published.get(i)
            if volume == (old.volume if old and old.is_complete else None):
                continue
            revision = old.revision + 1 if old else 0
            context = template.context.model_copy(
                update=dict(recorded_at=at, trace_id=f"volume-{i}-{revision}")
            )
            # A late conflict retracts the earlier value without fabricating a zero.
            candle = template.model_copy(
                update=dict(
                    context=context,
                    available_at=at,
                    revision=revision,
                    volume=old.volume if volume is None else volume,
                    is_complete=volume is not None,
                    quality_flags=(QualityFlag.UNKNOWN_VOLUME,) if volume is None else (),
                )
            )
            rows.append(candle)
            published[i] = candle
    return replace(data, candles=tuple(rows))


def delayed_stream():
    sessions, readings, _ = fixture()
    start = sessions[-1].open_at
    receipt = start + 10 * MINUTE + timedelta(seconds=12)
    return [
        r.model_copy(update={"received": receipt})
        if r.instrument_id == TARGET and r.boundary == start + 5 * MINUTE
        else r
        for r in readings
    ], receipt


def inspect(feed, at):
    session = feed.dataset.sessions[-1]
    report = scan(feed, session.session_id, at, SCREEN)
    return {row.instrument_id: row for row in report.rows}


def rehearse(root):
    readings, receipt = delayed_stream()
    feed = FrozenFeed(publish_dataset(root / "delayed", counter_dataset(readings)))
    normal = FrozenFeed(publish_dataset(root / "control", generate_session()))
    start = feed.dataset.sessions[-1].open_at
    samples = []
    times = [start + i * MINUTE + timedelta(seconds=2) for i in (4, 5, 6, 9, 10)]
    for at in [*times, receipt - timedelta(microseconds=1), receipt]:
        control = inspect(normal, at)
        rows = inspect(feed, at)
        for key, row in rows.items():
            ref = control[key]
            if not ref.candidates or row.rank != ref.rank or not row.watched:
                raise ValueError("Unexpected screen coverage")
            affected = key == TARGET and times[1] <= at < receipt
            if row.candidates != (() if affected else ref.candidates):
                raise ValueError("Unexpected candidate eligibility")
            for f in row.snapshot.features:
                expected = next(v for v in ref.snapshot.features if v.spec == f.spec)
                if affected and (f.spec.name == "vwap_proxy" or at < times[-1]):
                    if f.reason != "INPUT_GAP":
                        raise ValueError("Missing volume was used")
                elif (f.value, f.reason) != (expected.value, expected.reason):
                    raise ValueError("Feature disagrees with uninterrupted control")
        target = rows[TARGET]
        samples.append(
            dict(
                at=at.isoformat(),
                missing_minutes=len(target.snapshot.gaps),
                candidates=sorted(k for k, r in rows.items() if r.candidates),
                features={f.spec.name: f.reason or str(f.value) for f in target.snapshot.features},
            )
        )
    return dict(synthetic_only=True, backfill_at=receipt.isoformat(), samples=samples)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        print(json.dumps(rehearse(Path(folder)), indent=2, sort_keys=True))
