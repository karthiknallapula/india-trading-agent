"""Offline cash-equity screen and capacity-bounded replay watchlist."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext
from hashlib import sha256
from pathlib import Path

from pydantic import Field, model_validator

from trading.data.storage import load_dataset
from trading.data.validation import select_as_of
from trading.domain.common import Identifier, Model, PositiveCount, Sha256, UtcTimestamp
from trading.domain.reference import Direction, InstrumentStatus, SegmentKind, SessionKind

from .identity import candle_key, logical_key
from .snapshot import FeatureSnapshot, FeatureSpec, build_snapshot


class ScanConfig(Model):
    capacity: PositiveCount
    specs: tuple[FeatureSpec, ...]
    min_volume: PositiveCount = 1
    min_turnover: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    min_range_fraction: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    version: Identifier = "screen-v1"

    @model_validator(mode="after")
    def check(self):
        if not any(s.required for s in self.specs) or len({s.key for s in self.specs}) != len(
            self.specs
        ):
            raise ValueError("Distinct specs including a required feature are needed")
        return self


class Metrics(Model):
    volume: int
    turnover: Decimal
    range_fraction: Decimal


class ScanRow(Model):
    instrument_id: Identifier
    directions: tuple[Direction, ...]
    reasons: tuple[Identifier, ...]
    metrics: Metrics | None
    rank: PositiveCount | None
    watched: bool
    monitor_only: bool
    snapshot: FeatureSnapshot | None

    @property
    def candidates(self) -> tuple[Direction, ...]:
        if (
            self.watched
            and not self.monitor_only
            and self.snapshot
            and self.snapshot.quality == "READY"
        ):
            return self.directions
        return ()


class ScanReport(Model):
    config: ScanConfig
    manifest_hash: Sha256
    screen_key: Sha256
    session_id: Identifier
    prior_session_id: Identifier | None
    as_of: UtcTimestamp
    held: tuple[Identifier, ...]
    pending: tuple[Identifier, ...]
    watchlist: tuple[Identifier, ...]
    rows: tuple[ScanRow, ...]

    @property
    def coverage(self) -> dict[str, int]:
        return dict(
            universe=len(self.rows),
            eligible=sum(bool(r.directions) for r in self.rows),
            screened=sum(r.metrics is not None for r in self.rows),
            ranked=sum(r.rank is not None for r in self.rows),
            watched=len(self.watchlist),
            evaluated=sum(r.snapshot is not None for r in self.rows),
            candidates=sum(bool(r.candidates) for r in self.rows),
            omitted=sum(not r.watched for r in self.rows),
            prior_missing=sum(
                bool({"PRIOR_GAP", "NO_PRIOR_SESSION"}.intersection(r.reasons)) for r in self.rows
            ),
            capacity_omissions=sum("CAPACITY" in r.reasons for r in self.rows),
            monitor_only=sum(r.monitor_only for r in self.rows),
            gaps=sum("INPUT_GAP" in r.reasons for r in self.rows),
            stale=sum("STALE" in r.reasons for r in self.rows),
        )


def _prior(sessions, current):
    calendar = {s.trade_date: s for s in sessions if s.available_at <= current.open_at}
    day = current.trade_date - timedelta(days=1)
    while day in calendar:
        s = calendar[day]
        if s.kind != SessionKind.NON_TRADING:
            return s if s.close_at and s.close_at <= current.open_at else None
        day -= timedelta(days=1)
    return None


def _metrics(rows):
    with localcontext(Context(prec=34)):
        return Metrics(
            volume=sum(c.volume for c in rows),
            turnover=sum(c.close * c.volume for c in rows),
            range_fraction=(max(c.high for c in rows) - min(c.low for c in rows)) / rows[-1].close,
        )


def _rank(metrics):
    # Stable second sort avoids Decimal negation under the caller's precision.
    return sorted(sorted(metrics), key=lambda k: metrics[k].turnover, reverse=True)


def scan(
    path: Path,
    session_id: str,
    as_of: datetime,
    config: ScanConfig,
    *,
    held: tuple[str, ...] = (),
    pending: tuple[str, ...] = (),
) -> ScanReport:
    """Rank from prior data known at open. Recheck eligibility at the decision."""
    if as_of.utcoffset() is None:
        raise ValueError("Expected aware time")
    t = as_of.astimezone(UTC)
    config = ScanConfig.model_validate(config)
    data, _ = load_dataset(path)
    digest = sha256((path / "manifest.json").read_bytes()).hexdigest()
    current = next(
        (
            s
            for s in data.sessions
            if s.session_id == session_id
            and s.available_at <= t
            and any(
                g.kind == SegmentKind.CONTINUOUS and g.open_at <= t < g.close_at for g in s.segments
            )
        ),
        None,
    )
    if current is None:
        raise ValueError("No active continuous session")
    if any(
        not isinstance(group, tuple) or any(not isinstance(k, str) or not k for k in group)
        for group in (held, pending)
    ):
        raise ValueError("Expected tuples of instrument IDs")
    held = tuple(sorted(set(held)))
    pending = tuple(sorted(set(pending)))
    reserved = held + tuple(sorted(set(pending) - set(held)))
    if len(reserved) > config.capacity:
        raise ValueError("Monitoring capacity exceeded. Cannot drop held or pending instruments")
    prior = _prior(data.sessions, current)
    history = defaultdict(list)
    expected = 0
    if prior:
        expected = sum(
            (g.close_at - g.open_at) // timedelta(minutes=1)
            for g in prior.segments
            if g.kind == SegmentKind.CONTINUOUS
        )
        for c in select_as_of(data.candles, current.open_at):
            if c.context.session_id == prior.session_id:
                history[c.instrument_id].append(c)
    instruments = {i.instrument_id: i for i in data.instruments if i.available_at <= t}
    history_by_id = defaultdict(list)
    for fact in data.eligibility:
        if fact.available_at <= t:
            history_by_id[fact.instrument_id].append(fact)

    def latest(key, at):
        return max(
            (e for e in history_by_id[key] if e.known_and_effective(at, at)),
            key=lambda e: e.available_at,
            default=None,
        )

    eligibility = {
        k: (latest(k, current.open_at), latest(k, t)) for k in instruments.keys() | set(reserved)
    }
    universe = sorted(set(instruments) | set(reserved))
    reasons = defaultdict(list)
    directions = {}
    metrics = {}
    passed = {}
    for key in universe:
        inst = instruments.get(key)
        opening, now = eligibility[key]
        issues = reasons[key]
        directions[key] = ()
        if (
            not inst
            or inst.status != InstrumentStatus.ACTIVE
            or inst.series != "EQ"
            or not all(inst.known_and_effective(at, at) for at in (current.open_at, t))
        ):
            issues.append("INSTRUMENT_UNAVAILABLE")
            continue
        directions[key] = tuple(
            d
            for d in Direction
            if opening
            and now
            and opening.permits_research(d, current.open_at, current.open_at)
            and now.permits_research(d, t, t)
        )
        for d in Direction:
            if d not in directions[key]:
                issues.append(f"{d.value}_NOT_ELIGIBLE")
        if not directions[key]:
            continue
        if not expected:
            issues.append("NO_PRIOR_SESSION")
            continue
        if len(history[key]) != expected:
            issues.append("PRIOR_GAP")
            continue
        m = metrics[key] = _metrics(history[key])
        if m.volume < config.min_volume:
            issues.append("LOW_VOLUME")
        if m.turnover < config.min_turnover:
            issues.append("LOW_TURNOVER")
        if m.range_fraction < config.min_range_fraction:
            issues.append("LOW_RANGE")
        if not {"LOW_VOLUME", "LOW_TURNOVER", "LOW_RANGE"}.intersection(issues):
            passed[key] = m
    ranked = _rank(passed)
    ranks = {k: i for i, k in enumerate(ranked, 1)}
    watch = (reserved + tuple(k for k in ranked if k not in reserved))[: config.capacity]
    rows = []
    for key in universe:
        issues = reasons[key]
        snapshot = None
        if key in reserved:
            issues.append("MONITOR_ONLY")
        elif key in passed:
            if key not in watch:
                issues.append("CAPACITY")
            else:
                snapshot = build_snapshot(
                    path, key, session_id, t, config.specs, config_version=config.version
                )
                if (
                    snapshot.manifest_hash != digest
                    or snapshot.config_version != config.version
                    or tuple(f.spec for f in snapshot.features)
                    != tuple(sorted(config.specs, key=lambda s: s.key))
                    or snapshot.instrument_id != key
                    or snapshot.context.session_id != session_id
                ):
                    raise ValueError("Inconsistent snapshot source")
                if snapshot.as_of != t:
                    issues.append("STALE")
                    snapshot = None
                elif not snapshot.ready_at(t):
                    issues.extend(
                        sorted(
                            {f.reason for f in snapshot.features if f.spec.required and f.reason}
                        )
                    )
        rows.append(
            ScanRow(
                instrument_id=key,
                directions=directions[key],
                reasons=tuple(issues),
                metrics=metrics.get(key),
                rank=ranks.get(key),
                watched=key in watch,
                monitor_only=key in reserved,
                snapshot=snapshot,
            )
        )

    # Hash only the references visible at this instant and prior minutes used at open.
    def reference(record):
        return (
            record.model_dump(exclude={"provenance"})
            if record and record.available_at <= t
            else None
        )

    screen_key = logical_key(
        "screen",
        config.model_dump(exclude={"specs"}),
        sorted(config.specs, key=lambda s: s.key),
        reference(current),
        reference(prior),
        held,
        pending,
        watch,
        [
            (
                k,
                reference(instruments.get(k)),
                tuple(reference(e) for e in eligibility[k]),
                tuple(candle_key(c) for c in history[k]) if directions[k] else (),
                directions[k],
                metrics.get(k),
                ranks.get(k),
            )
            for k in universe
        ],
    )
    return ScanReport(
        screen_key=screen_key,
        config=config,
        manifest_hash=digest,
        session_id=session_id,
        prior_session_id=prior.session_id if prior else None,
        as_of=t,
        held=held,
        pending=pending,
        watchlist=watch,
        rows=tuple(rows),
    )
