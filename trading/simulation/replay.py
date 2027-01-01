"""Deterministic, single-session integration driver for fictional NSE cash fixtures."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from trading.data.storage import FrozenFeed
from trading.data.synthetic import SESSION
from trading.data.validation import select_as_of
from trading.domain.reference import Direction, SegmentKind
from trading.research.scanner import PriorSessionCache, ScanConfig, scan
from trading.research.snapshot import FeatureSpec, build_snapshot
from trading.research.strategy import (
    NoSignal,
    StrategyRegistry,
    StrategyState,
    StrategyVersion,
    rsi_fixture,
)

from .accounting import Policy, Schedule
from .batch import Batch, EntryCheck
from .clock import MIN, Clock
from .events import Decision
from .feed_recovery import HOLD, FeedInterruption
from .guarded import GuardedReplay
from .matching import Band, Market
from .port import LOCAL, require_capabilities
from .risk import Limits, proposal
from .run import RunSpec, h
from .stores import stamp

US = timedelta(microseconds=1)


@dataclass(frozen=True)
class Scenario:
    run: RunSpec
    limits: Limits
    market: Market
    policy: Policy
    case: str
    stress_fraction: D = D("0.10")

    interruption: FeedInterruption | None = None

    def with_interruption(self, plan: FeedInterruption):
        updated = replace(self, interruption=plan)
        return replace(
            updated, run=self.run.model_copy(update={"risk_profile": updated.profiles()[0]})
        )

    def profiles(self):
        risk = h(
            "risk",
            self.limits,
            self.policy.model_dump(exclude={"schedules", "fixed", "rms_charge"}),
        )
        if self.interruption is not None:
            risk = h("research-feed-v1", risk, self.interruption)
        return (
            risk,
            self.policy.fee_profile(),
            h(
                "venue",
                "integration-v1",
                self.case,
                self.stress_fraction,
                self.market.model_dump(exclude={"bands", "session"}),
            ),
        )

    def validate(self, feed):
        r = RunSpec.model_validate(self.run)
        if self.interruption is not None:
            FeedInterruption.model_validate(self.interruption.model_dump()).validate_session(
                self.market.session, r.clock
            )
        Market.model_validate(self.market)
        Limits.model_validate(self.limits)
        Policy.model_validate(self.policy)
        if (
            feed.dataset.source.generator_version != SESSION
            or self.profiles() != (r.risk_profile, r.fee_profile, r.venue_profile)
            or r.initial_cash != self.policy.opening
            or r.ttl_us != self.market.entry_ttl_us
            or r.reconcile_timeout_us != self.limits.reconcile_us
            or r.screen.capacity != self.limits.scan_capacity
            or self.market.session not in feed.dataset.sessions
            or feed.dataset.source.seed != r.seed
            or self.stress_fraction < 0
            or r.strategy.name != "paired-rsi"
            or r.strategy.version != "v1"
            or r.strategy.features != (RSI,)
            or self.case not in ("base", "lock", "outage")
        ):
            raise ValueError("Scenario profile mismatch")


RSI = FeatureSpec(minutes=1, name="rsi", period=2)
ATR = FeatureSpec(minutes=1, name="atr", period=3, required=False)


def paired(feed, commit, *, case="base", fees="A", rms_charge=None):
    if feed.dataset.source.generator_version != SESSION:
        raise ValueError("Expected paired session fixture")
    return _paired_session(
        feed.dataset.sessions[-1],
        feed.dataset.source.seed,
        commit,
        case=case,
        fees=fees,
        rms_charge=rms_charge,
    )


def _paired_session(session, seed, commit, *, case="base", fees="A", rms_charge=None):
    day = session.trade_date
    start = session.open_at
    bands = []
    for symbol, close in (("syn:ALPHA", 100), ("syn:BETA", 150)):
        band = Band(
            instrument=symbol,
            session=session.session_id,
            source="paired",
            revision=0,
            published=start,
            effective=start,
            until=session.close_at + MIN,
            previous=D(close),
            lower=D(close - 10),
            upper=D(close + 10),
            tick=D("0.05"),
            lot=1,
            trading=True,
            buy_locked=False,
            sell_locked=False,
        )
        if symbol == "syn:ALPHA" and case != "base":
            change = start + 10 * MIN
            restore = change + (MIN if case == "outage" else timedelta())
            bands.extend(
                (
                    band.model_copy(update={"until": change}),
                    band.model_copy(
                        update={
                            "published": restore,
                            "effective": restore,
                            "buy_locked": case == "lock",
                        }
                    ),
                )
            )
        else:
            bands.append(band)
    m = Market(session=session, bands=tuple(bands), participation=D("0.1"), entry_ttl_us=180000000)
    policy = Policy(
        opening=D(10000),
        rms_charge=rms_charge,
        schedules=(Schedule(start=day, end=day + timedelta(days=1), known=start, scenario=fees),),
        daily_cap=D(500),
        drawdown_cap=D(500),
    )
    limits = Limits(
        version="paired-v1",
        per_trade=D(60),
        gross=D(2000),
        quantity=4,
        positions=2,
        children=8,
        writes_per_second=12,
        scan_capacity=2,
        reconcile_us=1000000,
    )
    strategy = StrategyVersion(
        name="paired-rsi", version="v1", source_commit=commit, features=(RSI,), ttl_seconds=10
    )
    screen = ScanConfig(
        version="screen-v1",
        min_volume=1,
        min_turnover=D(0),
        min_range_fraction=D(0),
        capacity=2,
        specs=(RSI, ATR),
    )
    settings = dict(
        scope="synthetic:m1",
        strategy=strategy,
        screen=screen,
        clock=Clock(),
        initial_cash=policy.opening,
        seed=seed,
        calendar_policy="paired-calendar-v1",
        reference_policy="paired-reference-v1",
        algorithm="indicators-v1",
        ttl_us=m.entry_ttl_us,
        reconcile_timeout_us=limits.reconcile_us,
    )
    risk = h("risk", limits, policy.model_dump(exclude={"schedules", "fixed", "rms_charge"}))
    charges = policy.fee_profile()
    venue = h(
        "venue", "integration-v1", case, D("0.10"), m.model_dump(exclude={"bands", "session"})
    )
    return Scenario(
        RunSpec(**settings, risk_profile=risk, fee_profile=charges, venue_profile=venue),
        limits,
        m,
        policy,
        case,
    )


class Session:
    """One writer. Resume only from a completed pass with a matching frozen input."""

    def __init__(
        self,
        root: Path,
        feed: FrozenFeed,
        scenario: Scenario,
        *,
        resume=False,
        capabilities=LOCAL,
        hook=lambda stage: None,
        _recover=False,
    ):
        require_capabilities(capabilities)
        scenario.validate(feed)
        self.root, self.feed, self.scenario = root, feed, scenario
        self._prior_cache = PriorSessionCache()
        self.spec = scenario.run
        self.session = scenario.market.session
        self.clock = self.spec.clock
        self.clock.validate_activation_window(self.session, self.spec.strategy.ttl_seconds)
        self.end = self.session.close_at + US * (
            self.clock.allowance_us + self.clock.max_delivery_us + self.spec.reconcile_timeout_us
        )
        self.registry = StrategyRegistry()
        self.registry.register(self.spec.strategy, rsi_fixture)
        self.symbols = sorted(i.instrument_id for i in feed.dataset.instruments)
        self.candles = tuple(
            c for c in feed.dataset.candles if c.context.session_id == self.session.session_id
        )
        self.decisions = set(self.clock.schedule(self.session))
        self.cutoffs = {}
        for g in self.session.segments:
            if g.kind != SegmentKind.CONTINUOUS:
                continue
            t = g.open_at
            while t + MIN <= g.close_at:
                self.cutoffs[self.clock.cutoff(t + MIN)] = t
                t += MIN
        self.calendar = (
            set(self.cutoffs)
            | self.decisions
            | set(self.clock.deadlines(self.session))
            | {self.session.open_at, self.session.close_at, self.end}
        )
        self.calendar.update(
            t
            for b in scenario.market.bands
            for t in (b.published, b.effective, b.until)
            if self.session.open_at <= t <= self.end
        )
        if scenario.interruption is not None:
            self.calendar.update(scenario.interruption.times())
        binding = h(
            "session", feed.digest, self.spec, scenario.market, scenario.policy, scenario.limits
        )

        def checkpoint(db):
            # Executed in the engine writer transaction, before changing ownership.
            if not resume:
                db.execute("""CREATE TABLE driver(id INTEGER PRIMARY KEY,done TEXT,
                    busy INTEGER NOT NULL,final INTEGER NOT NULL,attempted TEXT,report BLOB)""")
                db.execute("INSERT INTO driver VALUES(1,NULL,0,0,NULL,NULL)")
                db.execute("CREATE TABLE activations(due TEXT,body TEXT)")
                db.execute(
                    "CREATE TABLE research(at TEXT,symbol TEXT,original TEXT,projected TEXT)"
                )
            row = db.execute("SELECT * FROM driver WHERE id=1").fetchone()
            if not row or row["final"] or row["busy"] != int(_recover):
                raise ValueError("Not a resumable checkpoint")
            self.done = datetime.fromisoformat(row["done"]) if row["done"] else None

        self.j = GuardedReplay(
            root,
            self.spec.experiment,
            binding,
            self.clock,
            self.session.open_at,
            scenario.market,
            scenario.policy,
            scenario.limits,
            create=not resume,
            hook=hook,
            checkpoint=checkpoint,
        )

    @classmethod
    def recover(cls, root, feed, scenario):
        """Reconcile a partial pass once. Never run strategy or resume trading."""
        from .report import finalize

        session = cls(root, feed, scenario, resume=True, _recover=True)
        try:
            return finalize(session, interrupted=True)
        finally:
            session.close()

    def close(self):
        self.j.close()

    def next_at(self):
        times = set(self.calendar)
        j = self.j
        # Schedule the timeout independently of delivery, even if the report is lost.
        pending = {
            row[0]
            for row in j.db.execute(
                """SELECT intent FROM cover LEFT JOIN working_receipts USING(intent)
                WHERE reported IS NULL AND status='PENDING'"""
            )
        }
        for r in j.venue.db.execute(
            "SELECT intent,working,cancel_at,terminal_after FROM orders WHERE sealed=0"
        ):
            times.update(datetime.fromisoformat(t) for t in r[1:] if t)
            if r["intent"] in pending:
                working = datetime.fromisoformat(r["working"])
                times.add(working + US * (j.clock.max_delivery_us + 1))
        for db, sql in (
            (j.db, "SELECT due FROM activations"),
            (j.venue.db, "SELECT due FROM working_reports"),
            (j.venue.db, "SELECT due FROM deliveries WHERE acknowledged=0"),
            (j.venue.db, "SELECT trigger_due FROM active WHERE trigger_due IS NOT NULL"),
        ):
            times.update(datetime.fromisoformat(r[0]) for r in db.execute(sql))
        return min(
            (t for t in times if t <= self.end and (self.done is None or t > self.done)),
            default=None,
        )

    def state(self, symbol):
        pos = self.j.position(symbol)
        return StrategyState(
            instrument_id=symbol,
            position=Direction.LONG if pos > 0 else Direction.SHORT if pos < 0 else None,
            state_version=h("position", symbol, pos),
        )

    def block_activations(self, reason, *, all_pending=False):
        """Record each veto and remove its queue entry in the caller's transaction."""
        j = self.j
        rows = j.db.execute(
            "SELECT rowid,body FROM activations WHERE ? OR due<=? ORDER BY due,rowid",
            (all_pending, stamp(j.now)),
        ).fetchall()
        for rowid, body in rows:
            check = EntryCheck.model_validate_json(body)
            keys, p = proposal(self.spec, check.candidate, j.limits.version)
            j.record(p, keys, check.original.snapshot_id, reason)
            j.db.execute("DELETE FROM activations WHERE rowid=?", (rowid,))

    def view(self):
        j = self.j
        held = tuple(s for s in self.symbols if j.position(s))
        pending = tuple(sorted({o.instrument_id for _, o in j.orders(purpose="ENTRY")}))
        try:
            report = scan(
                self.feed,
                self.session.session_id,
                j.now,
                self.spec.screen,
                held=held,
                pending=pending,
                prior_cache=self._prior_cache,
            )
            snapshots = {
                s: build_snapshot(
                    self.feed,
                    s,
                    self.session.session_id,
                    j.now,
                    self.spec.screen.specs,
                    config_version=self.spec.screen.version,
                )
                for s in held
            }
        except Exception as exc:
            # Only the read-only research calls above are recoverable here.
            # Never retry queued decisions after losing the authorization view.
            with j.write():
                j.block("SCANNER_FAILURE")
                j.log("RUN", "SCANNER_FAILURE." + type(exc).__name__)
                self.block_activations("SCANNER_FAILURE", all_pending=True)
            j.monitor()
            return None
        allowed = {row.instrument_id: row.directions for row in report.rows}
        revoked = {
            order.instrument_id
            for _, order in j.orders(purpose="ENTRY")
            if (Direction.LONG if order.side == "BUY" else Direction.SHORT)
            not in allowed.get(order.instrument_id, ())
        }
        if revoked:
            j.monitor(revoked=revoked)
        return report, snapshots

    def decide(self):
        j = self.j
        view = self.view()
        if view is None:
            return
        report, held = view
        for row in sorted(report.rows, key=lambda r: r.instrument_id):
            symbol = row.instrument_id
            state = self.state(symbol)
            snap = held.get(symbol, row.snapshot)
            (result,) = self.registry.evaluate(report, state, j.now, held_snapshot=held.get(symbol))
            key = (
                snap.snapshot_key if snap and symbol not in report.pending and row.watched else None
            )
            keys = self.spec.project(
                result,
                state=state,
                screen_key=report.screen_key,
                session_id=report.session_id,
                snapshot_key=key,
            )
            with j.write():
                j.db.execute(
                    "INSERT INTO research VALUES(?,?,?,?)",
                    (stamp(j.now), symbol, result.model_dump_json(), keys.decision),
                )
                if isinstance(result, NoSignal):
                    j.stores.append(
                        j.now,
                        Decision(
                            kind="DECISION",
                            decision=keys.decision,
                            signal=None,
                            evidence=(key,) if key else (),
                            action=result.reason,
                        ),
                        keys.decision,
                        instrument=symbol,
                        phase=4,
                    )
                else:
                    due = j.now + US * self.clock.latency_us
                    e = EntryCheck(candidate=result, original=snap, state=state, state_as_of=j.now)
                    j.db.execute(
                        "INSERT INTO activations VALUES(?,?)", (stamp(due), e.model_dump_json())
                    )

    def activate(self):
        j = self.j
        due = j.db.execute(
            "SELECT body FROM activations WHERE due=? ORDER BY rowid", (stamp(j.now),)
        ).fetchall()
        if not due:
            return
        view = self.view()
        if view is None:
            return
        report, held = view
        checks = []
        bars = {}
        for (body,) in due:
            check = EntryCheck.model_validate_json(body)
            symbol = check.candidate.instrument_id
            checks.append(
                check.model_copy(update={"state": self.state(symbol), "state_as_of": j.now})
            )
            rows = select_as_of(self.candles, check.candidate.created_at, symbol)
            if rows:
                bars[symbol] = rows[-1]
        j.activate_batch(
            self.spec,
            Batch(report=report, strategy=self.spec.strategy, at=j.now, entries=tuple(checks)),
            bars,
            held,
        )
        with j.write():
            j.db.execute("DELETE FROM activations WHERE due=?", (stamp(j.now),))

    def step(self, at):
        if at is None or at != self.next_at():
            raise ValueError("Out of sequence pass")
        j = self.j
        with j.write():
            if not j.db.execute(
                "UPDATE driver SET busy=1,attempted=? "
                "WHERE id=1 AND busy=0 AND final=0 AND done IS ?",
                (stamp(at), stamp(self.done) if self.done else None),
            ).rowcount:
                raise ValueError("Not a resumable checkpoint")
        j.advance(at)
        interruption = self.scenario.interruption
        if interruption and at == interruption.disconnected_at:
            with j.write():
                j.block(HOLD)
                j.log("RUN", "FEED_DISCONNECTED")
                self.block_activations(HOLD, all_pending=True)
        if interruption and at == interruption.reconnected_at:
            with j.write():
                j.log("RUN", "FEED_RECONNECTED")
        if at in self.cutoffs:
            start = self.cutoffs[at]
            # Settle the entire minute before any strategy or child can observe it.
            for symbol in self.symbols:
                j.venue.settle(j.epoch, at, symbol, start, self.candles)
                j.hook("VENUE_COMMIT")
            j.deliver()
            j.emit_marks()
        plan = j.monitor()
        if interruption and at == interruption.resume_at:
            outcome = interruption.recovery_check(self)
            with j.write():
                j.log("RUN", outcome)
                if outcome == "FEED_RESUMED":
                    j.block(HOLD, False)
        if plan.reason:
            with j.write():
                self.block_activations(plan.reason)
        elif not j.db.execute(
            "SELECT 1 FROM blocks WHERE code IN ('SCANNER_FAILURE', ?)", (HOLD,)
        ).fetchone():
            if at in self.decisions:
                self.decide()
            self.activate()
        with j.write():
            j.db.execute("UPDATE driver SET busy=0,attempted=NULL,done=?", (stamp(at),))
        self.done = at

    def play(self, until=None):
        if until is not None and until >= self.end:
            raise ValueError("Truncation must precede drain")
        while (t := self.next_at()) is not None:
            if until is not None and t > until:
                break
            self.step(t)
        if until is None:
            from .report import finalize

            return finalize(self)
        return None
