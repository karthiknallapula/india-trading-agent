"""Offline cash-equity screen and capacity-bounded replay watchlist."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path

from pydantic import Field, model_validator

from trading.data.storage import FrozenFeed, load_dataset, manifest_digest
from trading.data.synthetic import LIFECYCLE
from trading.data.validation import instruments_as_of, select_as_of
from trading.domain.common import Identifier, Model, PositiveCount, Sha256, UtcTimestamp
from trading.domain.reference import Direction, InstrumentStatus, SegmentKind, SessionKind

from .identity import candle_key, logical_key, logical_key_with_rows
from .snapshot import FeatureSnapshot, FeatureSpec, build_snapshot


class ScanConfig(Model):
    capacity: PositiveCount
    specs: tuple[FeatureSpec, ...]
    min_volume: PositiveCount
    min_turnover: Decimal = Field(ge=0, allow_inf_nan=False)
    min_range_fraction: Decimal = Field(ge=0, allow_inf_nan=False)
    version: Identifier

    @property
    def config_hash(self) -> str:
        return logical_key(
            "scan-config-v1",
            self.model_dump(exclude={"specs"}),
            sorted(self.specs, key=lambda spec: spec.key),
        )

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


class TurnoverTie(Model):
    turnover: Decimal
    first_rank: PositiveCount
    members: tuple[Identifier, ...]
    selected: tuple[Identifier, ...]
    reserved: tuple[Identifier, ...]
    omitted: tuple[Identifier, ...]
    split_by_capacity: bool


def _ties(rows):
    groups = defaultdict(list)
    for row in sorted((r for r in rows if r.rank is not None), key=lambda r: r.rank):
        if row.metrics is None:
            raise ValueError("Ranked row lacks metrics")
        groups[row.metrics.turnover].append(row)
    for turnover, group in groups.items():
        if len(group) < 2:
            continue
        selected = tuple(r.instrument_id for r in group if r.watched and not r.monitor_only)
        omitted = tuple(r.instrument_id for r in group if not r.watched)
        yield TurnoverTie(
            turnover=turnover,
            first_rank=group[0].rank,
            members=tuple(r.instrument_id for r in group),
            selected=selected,
            reserved=tuple(r.instrument_id for r in group if r.monitor_only),
            omitted=omitted,
            split_by_capacity=bool(selected and omitted),
        )


class ScanReport(Model):
    config_hash: Sha256
    tie_groups: tuple[TurnoverTie, ...]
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

    @model_validator(mode="after")
    def verify_evidence(self):
        if self.config_hash != self.config.config_hash:
            raise ValueError("Scanner configuration hash mismatch")
        metrics = {r.instrument_id: r.metrics for r in self.rows if r.rank is not None}
        if any(m is None for m in metrics.values()):
            raise ValueError("Ranked row lacks metrics")
        ranked = _rank(metrics)
        ranks = {key: i for i, key in enumerate(ranked, 1)}
        reserved = self.held + tuple(sorted(set(self.pending) - set(self.held)))
        expected = (reserved + tuple(k for k in ranked if k not in reserved))[
            : self.config.capacity
        ]
        if (
            len({r.instrument_id for r in self.rows}) != len(self.rows)
            or len(reserved) > self.config.capacity
            or not set(reserved).issubset(r.instrument_id for r in self.rows)
            or self.watchlist != expected
            or any(
                r.rank != ranks.get(r.instrument_id)
                or r.watched != (r.instrument_id in expected)
                or r.monitor_only != (r.instrument_id in reserved)
                for r in self.rows
            )
        ):
            raise ValueError("Rank or watchlist mismatch")
        if self.tie_groups != tuple(_ties(self.rows)):
            raise ValueError("Turnover tie evidence mismatch")
        return self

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


class _PriorHistory:
    """Only minutes known by this session's open, including incomplete grids."""

    def __init__(self, candles, current, prior):
        self.rows = defaultdict(list)
        self.expected = 0
        self._keys: dict[str, tuple[str, ...]] = {}
        self._metrics: dict[str, Metrics] = {}
        if prior:
            self.expected = sum(
                (g.close_at - g.open_at) // timedelta(minutes=1)
                for g in prior.segments
                if g.kind == SegmentKind.CONTINUOUS
            )
            for candle in select_as_of(candles, current.open_at):
                if candle.context.session_id == prior.session_id:
                    self.rows[candle.instrument_id].append(candle)

    def metrics(self, key):
        if key not in self._metrics:
            self._metrics[key] = _metrics(self.rows[key])
        return self._metrics[key]

    def keys(self, key):
        if key not in self._keys:
            self._keys[key] = tuple(candle_key(c) for c in self.rows[key])
        return self._keys[key]


class PriorSessionCache:
    """One entry per replay driver. Never reuse across feeds or session changes."""

    def __init__(self):
        self._entry = None

    def _get(self, feed, current, prior):
        entry = self._entry
        if entry is None or entry[0] is not feed or entry[1] is not current:
            history = _PriorHistory(feed.dataset.candles, current, prior)
            self._entry = (feed, current, history)
            return history
        return entry[2]


def scan(
    path: Path | FrozenFeed,
    session_id: str,
    as_of: datetime,
    config: ScanConfig,
    *,
    held: tuple[str, ...] = (),
    pending: tuple[str, ...] = (),
    prior_cache: PriorSessionCache | None = None,
) -> ScanReport:
    """Rank from prior data known at open. Recheck eligibility at the decision."""
    if as_of.utcoffset() is None:
        raise ValueError("Expected aware time")
    t = as_of.astimezone(UTC)
    config = ScanConfig.model_validate(config)
    data, _ = load_dataset(path)
    digest = manifest_digest(path)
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
    history = (
        prior_cache._get(path, current, prior)
        if prior_cache is not None and isinstance(path, FrozenFeed)
        else _PriorHistory(data.candles, current, prior)
    )
    # Keep the original audit universe for single-record fixtures.
    instruments = (
        instruments_as_of(data.instruments, t, t)
        if data.source.generator_version == LIFECYCLE
        else {i.instrument_id: i for i in data.instruments if i.available_at <= t}
    )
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
        if inst.split_factor is not None and inst.effective_from == current.open_at:
            issues.append("SPLIT_BOUNDARY")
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
        if not history.expected:
            issues.append("NO_PRIOR_SESSION")
            continue
        if len(history.rows[key]) != history.expected:
            issues.append("PRIOR_GAP")
            continue
        m = metrics[key] = history.metrics(key)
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

    screen_key = logical_key_with_rows(
        "screen",
        config.model_dump(exclude={"specs"}),
        sorted(config.specs, key=lambda s: s.key),
        reference(current),
        reference(prior),
        held,
        pending,
        watch,
        rows=(
            (
                k,
                reference(instruments.get(k)),
                tuple(reference(e) for e in eligibility[k]),
                history.keys(k) if directions[k] else (),
                directions[k],
                metrics.get(k),
                ranks.get(k),
            )
            for k in universe
        ),
    )
    return ScanReport(
        config_hash=config.config_hash,
        tie_groups=tuple(_ties(rows)),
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
