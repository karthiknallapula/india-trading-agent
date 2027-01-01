"""Synthetic load fixtures and offline watchlist capacity measurements."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from time import perf_counter_ns

from trading.data.storage import FrozenFeed, publish_dataset, query_as_of
from trading.data.synthetic import generate_lifecycle
from trading.research.scanner import PriorSessionCache, ScanConfig, scan
from trading.research.snapshot import FeatureSpec

CONFIG = ScanConfig(
    version="syn6-v1",
    capacity=7,
    min_volume=2000,
    min_turnover=Decimal(500000),
    min_range_fraction=Decimal(0),
    specs=(FeatureSpec(minutes=1, name="sma", period=3),),
)


def load_key(i):
    return f"syn:LOAD{i:04d}"


def wide_roster(size):
    base = generate_lifecycle()
    instruments = list(base.instruments)
    eligibility = list(base.eligibility)
    candles = list(base.candles)
    templates = [c for c in base.candles if c.instrument_id == "syn:ALPHA"]
    first = base.sessions[0].session_id
    for i in range(size - 2):
        key = load_key(i)
        fields = dict(instrument_id=key, symbol=f"SYNLOAD{i:04d}")
        instruments.append(base.instruments[0].model_copy(update=fields))
        eligibility.append(base.eligibility[0].model_copy(update=dict(instrument_id=key)))
        for c in templates:
            # Tied pairs reverse order as groups on the second day.
            increasing = c.context.session_id == first
            volume = 1000 + (i // 2 if increasing else size - i // 2)
            if i < 2:
                volume = (100, 300)[i]
            context = c.context.model_copy(update=dict(trace_id=f"load{i}-{c.context.trace_id}"))
            update = dict(instrument_id=key, volume=volume, context=context)
            candles.append(c.model_copy(update=update))
    return replace(
        base,
        instruments=tuple(instruments),
        eligibility=tuple(eligibility),
        candles=tuple(candles),
    )


def delayed_roster(size):
    """Delay one monitor and the first ranked name by ten extra seconds."""
    data = wide_roster(size)
    end = data.sessions[1].open_at + timedelta(minutes=4)
    delayed = {load_key(0), load_key(size - 4)}
    available = end + timedelta(seconds=12)
    candles = []
    for c in data.candles:
        if c.end_at == end and c.instrument_id in delayed:
            context = c.context.model_copy(update={"recorded_at": available})
            c = c.model_copy(update={"available_at": available, "context": context})
        candles.append(c)
    return replace(data, candles=tuple(candles))


def _measure(feed, capacity, lag, *, prior_cache=None):
    session = feed.dataset.sessions[1]
    end = session.open_at + timedelta(minutes=4)
    at = end + timedelta(seconds=lag)
    held, pending = load_key(0), load_key(1)
    config = CONFIG.model_copy(update={"capacity": capacity, "version": "m2515-v1"})
    start = perf_counter_ns()
    report = scan(
        feed,
        session.session_id,
        at,
        config,
        held=(held,),
        pending=(pending,),
        prior_cache=prior_cache,
    )
    elapsed = perf_counter_ns() - start
    watch = set(report.watchlist)
    monitors = {r.instrument_id for r in report.rows if r.monitor_only}
    candidates = {r.instrument_id for r in report.rows if r.candidates}
    if (
        report.watchlist[:2] != (held, pending)
        or monitors != {held, pending}
        or monitors & candidates
        or len(watch) > capacity
    ):
        raise ValueError("Mandatory watchlist coverage failed")

    # Monitor-only rows have no snapshot. Audit their visible bar ages separately.
    latest = {}
    for c in query_as_of(feed, at, start_at=session.open_at):
        key = c.instrument_id
        if key in watch:
            latest[key] = max(c.end_at, latest.get(key, c.end_at))
    stale = {key for key in watch if key not in latest or latest[key] < end}
    gaps = {r.instrument_id for r in report.rows if "INPUT_GAP" in r.reasons}
    if stale & candidates or gaps != stale - monitors:
        raise ValueError("Unexpected last-minute gap handling")

    def age(key):
        return int((at - latest[key]).total_seconds()) if key in latest else None

    return report, dict(
        capacity=capacity,
        seconds_after_bar=lag,
        scan_ms=round(elapsed / 1_000_000, 3),
        coverage=report.coverage,
        held_bar_age_seconds=age(held),
        pending_bar_age_seconds=age(pending),
        behind_latest_bar=sorted(stale),
        screen_key=report.screen_key,
    )


def _latency(times):
    ordered = sorted(times)
    return {f"p{percent}": ordered[(percent * len(times) - 1) // 100] for percent in (50, 95, 99)}


def benchmark(root, size, capacity=25, *, cycles=1):
    """Compare bounded scans with a later full scan of the same completed window."""
    if type(size) is not int or not 8 <= size <= 2048 or size % 2:
        raise ValueError("Expected even roster size from 8 to 2048")
    if type(capacity) is not int or not 2 <= capacity <= size:
        raise ValueError("Invalid capacity")
    if type(cycles) is not int or not 1 <= cycles <= 100:
        raise ValueError("Invalid cycle count")
    feed = FrozenFeed(publish_dataset(root, delayed_roster(size)))
    session = feed.dataset.sessions[1]
    try:
        scan(
            feed,
            session.session_id,
            session.open_at,
            CONFIG.model_copy(update={"capacity": 1}),
            held=(load_key(0),),
            pending=(load_key(1),),
        )
    except ValueError as error:
        if "Monitoring capacity exceeded" not in str(error):
            raise
    else:
        raise ValueError("Scanner dropped a mandatory subscription")

    prior_cache = PriorSessionCache()
    measured = {}
    times = []
    for _ in range(cycles):
        for lag in (2, 11, 12):
            report, sample = _measure(feed, capacity, lag, prior_cache=prior_cache)
            times.append(sample.pop("scan_ms"))
            if lag in measured and measured[lag] != (report, sample):
                raise ValueError("Non-reproducible scan")
            measured[lag] = report, sample
    full, reference = _measure(feed, size, 12)
    ready = {r.instrument_id for r in full.rows if r.candidates}
    if ready != {load_key(i) for i in range(2, size - 2)}:
        raise ValueError("Unexpected reference roster")
    samples = []
    for report, sample in measured.values():
        selected = {r.instrument_id for r in report.rows if r.candidates}
        omitted = {r.instrument_id for r in report.rows if "CAPACITY" in r.reasons}
        delayed = {r.instrument_id for r in report.rows if "INPUT_GAP" in r.reasons}
        total = len(selected) + len(omitted) + len(delayed)
        if (selected | omitted | delayed) != ready or total != len(ready):
            raise ValueError("Unreconciled candidate coverage")
        samples.append(sample | dict(missed_capacity=len(omitted), missed_delayed=len(delayed)))
    return dict(
        size=size,
        manifest=feed.digest,
        overflow_rejected=True,
        bounded_scan_ms=times,
        latency_ms=_latency(times),
        first_scan_ms=times[0],
        warm_latency_ms=_latency(times[1:]),
        samples=samples,
        reference=reference,
    )
