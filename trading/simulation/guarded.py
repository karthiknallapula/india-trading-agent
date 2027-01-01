"""Synthetic risk gate with a durable independent protection monitor."""

from datetime import datetime, timedelta
from decimal import Decimal as D

from trading.execution.contracts import AuthorizedOrder, CancelRequest, RiskVerdict
from trading.research.identity import decimal_text as text
from trading.research.strategy import NoSignal

from .accounting import exact, exit_fees
from .batch import monitors
from .clock import MIN, first_bar
from .events import Commitment, Decision, Verdict
from .journal import decode
from .ledger import FundedReplay, Veto
from .risk import Limits, anchor, exit_price, preflight, proposal, size
from .run import cancel_id, client_ref, h, reduce_id
from .stores import stamp

SCHEMA = """
CREATE TABLE cancel_outbox(
 id TEXT PRIMARY KEY, target TEXT UNIQUE NOT NULL REFERENCES outbox(intent),
 status TEXT NOT NULL, sent_epoch INTEGER NOT NULL, attempts INTEGER NOT NULL);
CREATE TABLE working_receipts(intent TEXT PRIMARY KEY,reported TEXT NOT NULL);
CREATE TABLE safety(symbol TEXT PRIMARY KEY,episode TEXT,reason TEXT,prior TEXT,
 normal INTEGER DEFAULT 0,deadline INTEGER DEFAULT 0,active TEXT);
CREATE TABLE cover(intent TEXT PRIMARY KEY,symbol TEXT,trade TEXT,filled_at TEXT,
 status TEXT,verified_at TEXT,trigger_bar TEXT,match_bar TEXT,bars INTEGER DEFAULT 0,
 breached INTEGER DEFAULT 0);
CREATE TABLE episodes(id TEXT PRIMARY KEY,symbol TEXT,budget TEXT,net TEXT,
 overrun TEXT,closed INTEGER DEFAULT 0,price_budget TEXT DEFAULT '0',
 gross_realized TEXT DEFAULT '0',price_overrun TEXT DEFAULT '0');
CREATE TABLE writes(id INTEGER PRIMARY KEY,intent TEXT,at TEXT,kind TEXT);
CREATE TABLE decisions(seq INTEGER PRIMARY KEY,proposal TEXT,signal TEXT,
 verdict TEXT,observation TEXT);
CREATE TABLE control_log(id INTEGER PRIMARY KEY,at TEXT,symbol TEXT,reason TEXT);
"""


class GuardedReplay(FundedReplay):
    attempts_per_group = 3
    max_reductions = 2 * attempts_per_group  # normal and deadline

    def __init__(self, root, experiment, manifest, clock, start, market, policy, limits, **opts):
        self.limits = Limits.model_validate(limits)
        self.clock = clock
        self.pending_decision = None
        super().__init__(
            root,
            experiment,
            h("guard-v2", manifest, self.limits),
            clock,
            start,
            market,
            policy,
            working_delay_us=self.limits.working_delay_us,
            **opts,
        )

    def reconcile(self, **opts):
        if self.initializing:
            self.db.executescript(SCHEMA)
        super().reconcile(**opts)
        if not opts.get("complete", True):
            return
        for row in self.db.execute(
            "SELECT target FROM cancel_outbox WHERE status='RETRY' ORDER BY id"
        ).fetchall():
            o = decode(self.row(row[0]))
            if not self.exit_blocked(o.instrument_id):
                self.cancel_order(o)

    def reconcile_cancels(self, proof):
        unknown = set()
        for row in self.db.execute(
            "SELECT * FROM cancel_outbox WHERE status!='TERMINAL' ORDER BY id"
        ).fetchall():
            key, target = row["id"], row["target"]
            found = self.venue.db.execute(
                "SELECT id FROM cancels WHERE target=?", (target,)
            ).fetchone()
            if found and found[0] == key:
                status = "ACCEPTED"
            elif (
                found or row["status"] == "ACCEPTED" or row["sent_epoch"] >= proof.registered_epoch
            ):
                unknown.add(decode(self.row(target)).instrument_id)
                continue
            else:
                # Only a complete snapshot from a newer owner proves absence.
                status = "RETRY"
            if status != row["status"]:
                self.db.execute("UPDATE cancel_outbox SET status=? WHERE id=?", (status, key))
                self.audit("CANCEL_LOOKUP", status, (key,))
        return unknown

    def orders(self, symbol=None, purpose=None):
        for r in self.db.execute("SELECT * FROM outbox WHERE reserved>0 ORDER BY rowid").fetchall():
            o = decode(r)
            if (symbol is None or symbol == o.instrument_id) and (
                purpose is None or purpose == o.purpose
            ):
                yield r, o

    def plan(self):
        return monitors(
            self.limits.scan_capacity,
            (o.instrument_id for _, o in self.orders()),
            (r[0] for r in self.db.execute("SELECT instrument FROM positions WHERE quantity!=0")),
        )

    def scan(self, scanner):
        """Always run the monitor first, even when screening is disabled or fails."""
        plan = self.monitor()
        if plan.reason:
            return None
        return scanner(plan.instruments)

    def state_for(self, symbol):
        return self.db.execute("SELECT * FROM safety WHERE symbol=?", (symbol,)).fetchone()

    def halted(self, symbol):
        return bool(
            self.db.execute("SELECT 1 FROM blocks").fetchone()
            or self.db.execute(
                """SELECT 1 FROM observed WHERE instrument=? AND kind IN
            ('COVERAGE_FAILURE','FILL_THROUGH_STOP','EXIT_BUDGET_EXHAUSTED','RMS_ACTION',
            'TRIGGERED_UNFILLED','UNKNOWN_BAND','EXIT_PREFLIGHT_FAILED')""",
                (symbol,),
            ).fetchone()
            or self.db.execute("SELECT 1 FROM observed WHERE kind='COVERAGE_FAILURE'").fetchone()
        )

    def capacity(self, count=1):
        used = self.db.execute(
            "SELECT count(*) FROM writes WHERE at>?", (stamp(self.now - timedelta(seconds=1)),)
        ).fetchone()[0]
        return used + count <= self.limits.writes_per_second

    def _check_child(self, row, validate):
        if decode(row).purpose != "REDUCE":
            return super()._check_child(row, validate)
        o = decode(row)
        if row["attempts"] != 1 or not validate(o, self.now):
            raise Veto("UNSAFE_RETRY")

    def before_send(self, o):
        if not self.capacity():
            raise Veto("RATE_LIMIT")
        if o.purpose == "ENTRY" and self.halted(o.instrument_id):
            raise Veto("HALTED")
        if o.purpose != "ENTRY":
            pos = self.position(o.instrument_id)
            held = sum(
                r["reserved"] for r, item in self.orders(o.instrument_id) if item.purpose != "ENTRY"
            )
            if held > abs(pos) or (pos > 0) != (o.side == "SELL"):
                raise Veto("UNSAFE_RESIDUAL")
        if o.purpose == "REDUCE":
            s = self.state_for(o.instrument_id)
            if not s or s["active"] != o.intent_id:
                raise Veto("UNOWNED_REDUCTION")
            group = "deadline" if s["reason"] == "DEADLINE" else "normal"
            if s[group] >= self.attempts_per_group:
                raise Veto("EXIT_BUDGET_EXHAUSTED")
            self.db.execute(
                f"UPDATE safety SET {group}={group}+1,prior=? WHERE symbol=?",
                (text(o.limit), o.instrument_id),
            )
        self.db.execute(
            "INSERT INTO writes(intent,at,kind) VALUES(?,?,?)",
            (o.intent_id, stamp(self.now), o.purpose),
        )

    def authorization_source(self, signal):
        if self.pending_decision:
            return self.pending_decision[1].decision, "AUTHORIZED"
        return super().authorization_source(signal)

    def unknown_writes(self, symbols):
        # Replace the scope atomically with the run block on each snapshot.
        self.db.execute("DELETE FROM observed WHERE kind='UNKNOWN_WRITE'")
        for symbol in sorted(symbols or ()):
            self.once(h("unknown-write", symbol), symbol, "UNKNOWN_WRITE")
        super().unknown_writes(symbols)

    def exhausted_child(self, o):
        super().exhausted_child(o)
        if o.purpose == "PROTECT":
            self.incident(o.instrument_id, "COVERAGE_FAILURE")
            self._request_exit(o.instrument_id, "PROTECT")

    def exit_blocked(self, symbol):
        # A missing scope (including an incomplete snapshot) fails closed.
        return self.db.execute(
            """SELECT 1 FROM blocks b WHERE b.code NOT IN
            ('STALE_MARK','FUNDING_DEFICIT','LOSS_CAP','DRAWDOWN_CAP',
             'CAPACITY_EXCEEDED','SCANNER_FAILURE','FEED_INTERRUPTION')
            AND (b.code NOT IN ('UNKNOWN_WRITE','SIGN_FLIP')
                 OR NOT EXISTS (SELECT 1 FROM observed WHERE kind=b.code)
                 OR EXISTS (SELECT 1 FROM observed WHERE kind=b.code AND instrument=?))""",
            (symbol,),
        ).fetchone()

    def blocked(self, row):
        o = decode(row)
        if o.purpose == "ENTRY":
            return super().blocked(row)
        return self.exit_blocked(o.instrument_id)

    def authorize(self, o):
        plan = self.plan()
        if self.halted(o.instrument_id):
            raise Veto("HALTED")
        if o.instrument_id in plan.instruments:
            raise Veto("ALREADY_EXPOSED")
        if len(plan.instruments) >= min(plan.capacity, self.limits.positions):
            raise Veto("POSITION_CAP")
        b = self.band(o.instrument_id)
        if not b:
            raise Veto("UNKNOWN_BAND")
        if (
            o.quantity > self.limits.quantity
            or self.projected_loss(o, o.quantity, b) > self.limits.per_trade
        ):
            raise Veto("TRADE_CAP")
        a = self.balance()
        if a.gross is None or a.gross + o.quantity * o.limit > self.limits.gross:
            raise Veto("GROSS_CAP")
        pending = sum(1 for _, child in self.orders(purpose="PROTECT"))
        if pending >= self.limits.children or not self.capacity(
            1 + sum(r["status"] == "READY" for r, _ in self.orders(purpose="PROTECT"))
        ):
            raise Veto("NO_CAPACITY")
        super().authorize(o)
        if self.pending_decision:
            self.record(*self.pending_decision, "AUTHORIZED", o)

    def record(self, p, keys, obs, reason, order=None):
        verdict = RiskVerdict(
            proposal_id=p.proposal_id,
            at=self.now,
            watermark=self.now,
            state_version="guard-v1",
            policy=p.policy,
            allowed=order is not None,
            reason=reason,
            quantity=order.quantity if order else 0,
            reserve=self.reserve_amount(order, order.quantity) if order else D(0),
        )
        self.db.execute(
            """INSERT INTO decisions(proposal,signal,verdict,observation)
            VALUES(?,?,?,?)""",
            (p.model_dump_json(), keys.signal, verdict.model_dump_json(), obs),
        )
        self.stores.append(
            self.now,
            Decision(
                kind="DECISION",
                decision=keys.decision,
                signal=keys.signal,
                evidence=(p.snapshot_key,),
                action=p.action,
            ),
            keys.decision,
            instrument=p.instrument_id,
            phase=4,
        )
        if not order:
            self.stores.append(
                self.now,
                Verdict(
                    kind="VERDICT",
                    decision=keys.decision,
                    state="BLOCKED",
                    policy=p.policy,
                    reason=reason,
                ),
                keys.decision,
                instrument=p.instrument_id,
                source=reason,
                phase=5,
            )
        return verdict

    def activate_batch(self, run, batch, bars, held=None):
        from .batch import Batch

        batch = Batch.model_validate(batch)
        if batch.at != self.now or batch.strategy != run.strategy:
            raise ValueError("Stale batch")
        ranks = {r.instrument_id: r.rank for r in batch.report.rows if r.rank}
        ids = [e.candidate.instrument_id for e in batch.entries]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate candidate")
        self.monitor()
        results = []
        for e in sorted(
            batch.entries,
            key=lambda e: (
                e.candidate.action.startswith("ENTER"),
                ranks.get(e.candidate.instrument_id, len(ranks) + 1),
                e.candidate.instrument_id,
            ),
        ):
            symbol = e.candidate.instrument_id
            results.append(
                self.activate(
                    run, e, batch.report, bars.get(symbol), held_snapshot=(held or {}).get(symbol)
                )
            )
        return tuple(results)

    def activate(self, run, check, report, bar, *, held_snapshot=None):
        """Activate a previously screened candidate against one frozen report."""
        if isinstance(check, NoSignal):
            with self.write():
                self.stores.append(
                    self.now,
                    Decision(
                        kind="DECISION",
                        decision=check.decision_key,
                        signal=None,
                        evidence=(),
                        action=check.reason,
                    ),
                    check.decision_key,
                    instrument=check.instrument_id,
                    phase=4,
                )
            return None
        c = check.candidate
        if isinstance(c, NoSignal):
            return None
        if (
            run.experiment != self.stores.experiment
            or run.clock != self.clock
            or run.screen != report.config
            or run.initial_cash != self.policy.opening
        ):
            raise ValueError("Wrong run")
        keys, p = proposal(run, c, self.limits.version)
        ctx = (p, keys, check.original.snapshot_id)
        result = self.clock.authorize(
            c,
            check.original,
            at=self.now,
            state_as_of=check.state_as_of,
            state=check.state,
            strategy=run.strategy,
            report=report,
            held_snapshot=held_snapshot,
        )
        try:
            if not result.allowed:
                raise Veto(result.reason)
            if p.action.startswith("CLOSE"):
                pos = self.position(p.instrument_id)
                if not pos or (pos > 0) != (p.action == "CLOSE_LONG"):
                    raise Veto("STATE_CHANGED")
                with self.write():
                    self.stores.append(
                        self.now,
                        Decision(
                            kind="DECISION",
                            decision=keys.decision,
                            signal=keys.signal,
                            evidence=(p.snapshot_key,),
                            action=p.action,
                        ),
                        keys.decision,
                        instrument=p.instrument_id,
                        phase=4,
                    )
                self.request_exit(p.instrument_id, "STRATEGY")
                self.monitor()
                return "EXIT_REQUESTED"
            if self.halted(p.instrument_id):
                raise Veto("HALTED")
            if not self.clock.accepts(self.market.session, self.now, "ENTRY"):
                raise Veto("ENTRY_CUTOFF")
            if self.db.execute("SELECT 1 FROM claims WHERE signal=?", (keys.signal,)).fetchone():
                raise Veto("DUPLICATE_ENTRY")
            close, atr = anchor(self.market, check.original, bar, self.limits.atr_period)
            o = size(self, p, keys.signal, close, atr)
            self.pending_decision = ctx
            try:
                if not self.admit(o, keys.signal):
                    raise Veto("DUPLICATE_ENTRY")
            finally:
                self.pending_decision = None
        except Veto as err:
            reason = str(err).replace(" ", "_").upper()
            with self.write():
                return self.record(*ctx, reason)
        self.dispatch(o.intent_id)
        return RiskVerdict.model_validate_json(
            self.db.execute("SELECT verdict FROM decisions ORDER BY seq DESC LIMIT 1").fetchone()[0]
        )

    @exact
    def post_fill(self, ids, signed, price):
        p = super().post_fill(ids, signed, price)
        symbol = ids["instrument"]
        pos = self.position(symbol)
        if pos == signed:
            episode = ids["trade"]
            self.db.execute(
                """INSERT INTO safety(symbol,episode) VALUES(?,?)
                ON CONFLICT(symbol) DO UPDATE SET episode=excluded.episode,normal=0,
                reason=NULL,prior=NULL,active=NULL""",
                (symbol, episode),
            )
            self.db.execute(
                "INSERT INTO episodes(id,symbol,budget,net,overrun,closed) "
                "VALUES(?,?,'0','0','0',0)",
                (episode, symbol),
            )
        state = self.state_for(symbol)
        if not state:
            return p
        r = self.db.execute("SELECT * FROM episodes WHERE id=?", (state["episode"],)).fetchone()
        budget = D(r["budget"])
        price_budget = D(r["price_budget"])
        gross = D(r["gross_realized"]) + p.realized
        if ids.get("intent"):
            o = decode(self.row(ids["intent"]))
            if o.purpose == "ENTRY":
                hold = self.db.execute(
                    "SELECT * FROM holds WHERE intent=?", (o.intent_id,)
                ).fetchone()
                gap = D(hold["tick"]) * self.policy.gap_ticks * self.policy.horizon
                price_risk = abs(signed) * (abs(o.limit - o.child_limit) + gap)
                price_budget += price_risk
                budget += price_risk
                # The receipt is durable in this transaction. Count only this
                # episode's entry fills and share the two REDUCE pools across them.
                quantity, fills = self.db.execute(
                    """SELECT sum(qty), count(*) FROM receipts WHERE intent=?
                    AND rowid >= (SELECT rowid FROM receipts WHERE trade=?)""",
                    (o.intent_id, state["episode"]),
                ).fetchone()

                def allowance(n, children):
                    return exit_fees(
                        "SELL" if signed > 0 else "BUY",
                        n,
                        hold["lot"],
                        self.fees,
                        children + self.max_reductions,
                        D(hold["exit_price"]),
                    )

                budget += sum(v for _, v in p.costs)
                budget += allowance(quantity, fills) - allowance(quantity - abs(signed), fills - 1)
        net = D(r["net"]) + p.realized - sum(v for _, v in p.costs)
        self.db.execute(
            """UPDATE episodes SET budget=?,net=?,overrun=?,closed=?,
            price_budget=?,gross_realized=?,price_overrun=? WHERE id=?""",
            (
                text(budget),
                text(net),
                text(max(D(0), -net - budget)),
                int(not pos),
                text(price_budget),
                text(gross),
                text(max(D(0), -gross - price_budget)),
                state["episode"],
            ),
        )
        return p

    def receipt(self, t):
        seen = self.db.execute("SELECT 1 FROM receipts WHERE trade=?", (t["trade"],)).fetchone()
        ok = super().receipt(t)
        if ok and not seen:
            o = decode(self.row(t["intent"]))
            if o.purpose == "ENTRY":
                price = D(t["price"])
                if price <= o.child_trigger if o.side == "BUY" else price >= o.child_trigger:
                    self.incident(o.instrument_id, "FILL_THROUGH_STOP")
                child = self.db.execute(
                    "SELECT intent FROM children WHERE trade=?", (t["trade"],)
                ).fetchone()[0]
                self.db.execute(
                    """INSERT INTO cover(intent,symbol,trade,filled_at,status)
                    VALUES(?,?,?,?,'PENDING')""",
                    (
                        child,
                        o.instrument_id,
                        t["trade"],
                        stamp(datetime.fromisoformat(t["start"]) + MIN),
                    ),
                )
        return ok

    def observe(self):
        super().observe()
        self.receive_working()

    def receive_working(self):
        for report in self.venue.working_reports(self.now):
            self.db.execute(
                "INSERT OR IGNORE INTO working_receipts VALUES(?,?)",
                (report["intent"], report["due"]),
            )

    def verified_limit(self, lot):
        r = self.db.execute(
            """SELECT o.* FROM outbox o JOIN cover c ON c.intent=o.intent
            WHERE c.trade=? AND c.status='VERIFIED' AND c.breached=0
            AND o.status='ACCEPTED' AND o.reserved>=?""",
            (lot.trade, abs(lot.quantity)),
        ).fetchone()
        if not r:
            return None
        stop = decode(r)
        mark, fresh = self.mark_for(stop.instrument_id)
        if not fresh or (mark <= stop.trigger if lot.quantity > 0 else mark >= stop.trigger):
            return None
        return stop.limit

    def request_exit(self, symbol, reason):
        with self.write():
            self._request_exit(symbol, reason)

    def _request_exit(self, symbol, reason):
        if reason not in ("DEADLINE", "PROTECT", "STRATEGY"):
            raise ValueError("Unknown exit")
        s = self.state_for(symbol)
        if not s or not self.position(symbol):
            return
        if s["reason"] == "DEADLINE" or (s["reason"] == "PROTECT" and reason == "STRATEGY"):
            return
        self.db.execute("UPDATE safety SET reason=? WHERE symbol=?", (reason, symbol))

    def log(self, symbol, reason):
        self.db.execute(
            "INSERT INTO control_log(at,symbol,reason) VALUES(?,?,?)",
            (stamp(self.now), symbol, reason),
        )

    def cancelled(self, i):
        return self.venue.db.execute("SELECT 1 FROM cancels WHERE target=?", (i,)).fetchone()

    def cancel_order(self, o, *, monitoring=False):
        i = o.intent_id
        key = cancel_id(i, 1)
        pending = self.db.execute("SELECT status FROM cancel_outbox WHERE id=?", (key,)).fetchone()
        if pending and pending[0] == "SEND_STARTED":
            self.reconcile()
            if not monitoring and not self.cancelled(i):
                raise RuntimeError("Unconfirmed cancellation")
            return
        if pending and pending[0] != "RETRY":
            return
        if self.cancelled(i):
            return
        c = CancelRequest(
            intent_id=key,
            client_ref=client_ref(key),
            scope=o.scope,
            session_id=o.session_id,
            instrument_id=o.instrument_id,
            owner_epoch=self.epoch,
            target_intent=i,
            reason="MONITOR",
        )
        with self.write():
            if pending:
                if self.row(i)["status"] != "ACCEPTED":
                    self.db.execute("UPDATE cancel_outbox SET status='TERMINAL' WHERE id=?", (key,))
                    return
                self.db.execute(
                    """UPDATE cancel_outbox SET sent_epoch=?, attempts=attempts+1,
                    status='SEND_STARTED' WHERE id=?""",
                    (self.epoch, key),
                )
            else:
                if not self.capacity():
                    raise Veto("RATE_LIMIT")
                self.db.execute(
                    "INSERT INTO cancel_outbox VALUES(?,?,'SEND_STARTED',?,1)", (key, i, self.epoch)
                )
                self.db.execute(
                    "INSERT INTO writes(intent,at,kind) VALUES(?,?,'CANCEL')",
                    (key, stamp(self.now)),
                )
                self.order_event(o, "CANCEL_REQUESTED")
            self.audit("SEND_STARTED", "CANCEL", (key,))
        self.hook("CANCEL_COMMIT")
        self.venue.cancel(c, self.now)
        self.hook("CANCEL_ACCEPTED")
        with self.write():
            self.db.execute("UPDATE cancel_outbox SET status='ACCEPTED' WHERE id=?", (key,))

    def coverage(self, symbol):
        totals = dict(PENDING=0, VERIFIED=0, TRIGGERED=0, UNKNOWN=0)
        for r in self.db.execute(
            """SELECT c.status,o.reserved FROM cover c JOIN outbox o
            ON c.intent=o.intent WHERE symbol=? AND o.reserved>0""",
            (symbol,),
        ):
            totals[r["status"]] += r["reserved"]
        return totals

    def update_cover(self, r, o):
        i = o.intent_id
        c = self.db.execute("SELECT * FROM cover WHERE intent=?", (i,)).fetchone()
        v = self.venue.db.execute("SELECT * FROM orders WHERE intent=?", (i,)).fetchone()
        status = "PENDING"
        verified = c["verified_at"]
        start = match = None
        overdue = False
        if r["status"] in ("SEND_STARTED", "REVALIDATE"):
            status = "UNKNOWN"
        elif v:
            working = datetime.fromisoformat(v["working"])
            lower = max(working, dict(self.market.first_starts).get(i, working))
            start = first_bar(self.market.session, lower)
            match = first_bar(self.market.session, start + MIN) if start else None
            deadline = working + timedelta(microseconds=self.clock.max_delivery_us)
            receipt = self.db.execute(
                "SELECT reported FROM working_receipts WHERE intent=?", (i,)
            ).fetchone()
            overdue = self.now > deadline and (not receipt or receipt[0] > stamp(deadline))
            if receipt:
                if overdue or receipt[0] < v["working"]:
                    status = "UNKNOWN"
                else:
                    verified = receipt[0]
                    status = "VERIFIED"
            if self.db.execute("SELECT 1 FROM observed WHERE id=?", (h("trigger", i),)).fetchone():
                status = "TRIGGERED"
        filled = datetime.fromisoformat(c["filled_at"])
        # A working stop still needs a full trigger bar and a separate match bar.
        # Count continuous minutes only, excluding session breaks.
        end = datetime.fromisoformat(verified) if verified else self.now
        if match:
            end = max(end, match + MIN)
        bars = sum(
            max(0, (min(end, g.close_at) - max(filled, g.open_at)) // MIN)
            for g in self.market.session.segments
            if g.kind == "CONTINUOUS"
        )
        breached = bars > self.policy.horizon or (v is not None and match is None)
        with self.write():
            self.db.execute(
                """UPDATE cover SET status=?,verified_at=?,trigger_bar=?,match_bar=?,
                bars=?,breached=? WHERE intent=?""",
                (
                    status,
                    verified,
                    stamp(start) if start else None,
                    stamp(match) if match else None,
                    bars,
                    int(breached),
                    i,
                ),
            )
            if c["status"] != status:
                n = r["reserved"]
                self.stores.append(
                    self.now,
                    Commitment(
                        kind="PROTECTION",
                        owner=o.reserve_id,
                        pending=n if status == "PENDING" else 0,
                        verified=n if status == "VERIFIED" else 0,
                        unknown=n if status == "UNKNOWN" else 0,
                        residual=n if status == "TRIGGERED" else 0,
                        amount=self.reserve_amount(o, n),
                        reason=status,
                    ),
                    i,
                    instrument=o.instrument_id,
                    intent=i,
                    source=(status, self.now),
                    phase=3,
                )
            if overdue or status == "UNKNOWN" or breached:
                self.incident(o.instrument_id, "COVERAGE_FAILURE")
        return status

    def protect(self, symbol):
        for r, o in self.orders(symbol, "PROTECT"):
            if r["status"] in ("READY", "REVALIDATE"):
                b = self.band(symbol)
                invalid = b and (not b.permits(o.limit) or not b.permits(o.trigger))
                if invalid or self.now >= o.expires_at:
                    with self.write():
                        self.finish(o, "NOT_ACCEPTED")
                        self.incident(symbol, "COVERAGE_FAILURE")
                    self.request_exit(symbol, "PROTECT")
                    continue
                if (
                    not b
                    or not b.trading
                    or not self.capacity()
                    or sum(
                        1
                        for row, _ in self.orders(purpose="PROTECT")
                        if row["status"] != "READY" and row["intent"] != o.intent_id
                    )
                    >= self.limits.children
                    or self.blocked(r)
                ):
                    with self.write():
                        self.incident(symbol, "COVERAGE_FAILURE")
                elif r["status"] == "REVALIDATE":
                    self.retry_child(
                        o.intent_id, lambda child, at: child.quantity <= abs(self.position(symbol))
                    )
                else:
                    self.dispatch(o.intent_id)
                r = self.row(o.intent_id)
                if not r["reserved"]:
                    with self.write():
                        self.incident(symbol, "COVERAGE_FAILURE")
                    self.request_exit(symbol, "PROTECT")
                    continue
                if self.clock.order_us == 0:
                    # A just-dispatched stop can publish in this same monitor pass.
                    with self.write():
                        self.receive_working()
            status = self.update_cover(r, o)
            if status == "TRIGGERED":
                trigger = self.venue.db.execute(
                    "SELECT trigger_end FROM active WHERE intent=?", (o.intent_id,)
                ).fetchone()[0]
                if self.settled_after(symbol, trigger):
                    self.request_exit(symbol, "PROTECT")

    def settled_after(self, symbol, lower):
        return self.venue.db.execute(
            "SELECT 1 FROM evaluations WHERE instrument=? AND start>=?", (symbol, lower)
        ).fetchone()

    def fail(self, symbol, reason):
        with self.write():
            if reason == "EXIT_BUDGET_EXHAUSTED":
                self.incident(symbol, reason)
            self.incident(symbol, "EXIT_PREFLIGHT_FAILED")
            self.log(symbol, reason)

    def exit(self, symbol):
        s = self.state_for(symbol)
        pos = self.position(symbol)
        if not s or not pos or not s["reason"]:
            return
        reason = s["reason"]
        group = "deadline" if reason == "DEADLINE" else "normal"
        live = list(self.orders(symbol))
        if any(
            (
                r["status"] == "SEND_STARTED"
                or (r["status"] == "REVALIDATE" and o.purpose != "REDUCE")
            )
            or self.cancelled(o.intent_id)
            or o.purpose == "ENTRY"
            for r, o in live
        ):
            return
        if self.exit_blocked(symbol):
            return
        # READY protection has no venue exposure. Keep it available if preflight
        # fails, but never count it as a cancellation or a working price anchor.
        unsent = {
            o.intent_id: o for r, o in live if o.purpose == "PROTECT" and r["status"] == "READY"
        }
        live = [(r, o) for r, o in live if o.intent_id not in unsent]
        if len(live) == 1 and live[0][1].purpose == "REDUCE":
            row, old = live[0]
            if row["status"] in ("READY", "REVALIDATE"):
                try:
                    preflight(self.clock, self.market.session, self.now, self.limits, cancel=False)
                    b = self.band(symbol)
                    anchor_price = exit_price(
                        b, old.side, *self.mark_for(symbol), None, self.limits, reason
                    )
                    if (
                        self.now >= old.expires_at
                        or not b.permits(old.limit)
                        or old.quantity != abs(pos)
                        or old.quantity % b.lot
                        or (pos > 0) != (old.side == "SELL")
                        or (old.limit > anchor_price if pos > 0 else old.limit < anchor_price)
                    ):
                        raise Veto("STALE_RESIDUAL")
                    if not self.capacity():
                        raise Veto("RATE_LIMIT")
                    retry = (
                        (lambda o, t: o.intent_id == s["active"])
                        if row["status"] == "REVALIDATE"
                        else None
                    )
                    self.dispatch(old.intent_id, revalidate=retry)
                except Veto as err:
                    self.fail(symbol, str(err))
                return
            working = self.venue.db.execute(
                "SELECT working FROM orders WHERE intent=?", (old.intent_id,)
            ).fetchone()[0]
            if not self.settled_after(symbol, working):
                return
        side = "SELL" if pos > 0 else "BUY"
        prior = D(s["prior"]) if s["prior"] else None
        limits = [o.limit for _, o in live]
        if limits:
            prior = min(limits) if pos > 0 else max(limits)
        try:
            if s[group] >= self.attempts_per_group:
                raise Veto("EXIT_BUDGET_EXHAUSTED")
            if not self.capacity(len(live) + 1):
                raise Veto("RATE_LIMIT")
            if any(r["status"] != "ACCEPTED" or o.side != side for r, o in live):
                raise Veto("UNCONFIRMED")
            preflight(self.clock, self.market.session, self.now, self.limits, cancel=bool(live))
            b = self.band(symbol)
            price = exit_price(b, side, *self.mark_for(symbol), prior, self.limits, reason)
            if abs(pos) % b.lot:
                raise Veto("INVALID_LOT")
        except Veto as err:
            self.fail(symbol, str(err))
            if not live:
                with self.write():
                    self.incident(symbol, "COVERAGE_FAILURE")
            return
        with self.write():
            for child in unsent.values():
                self.finish(child, "NOT_ACCEPTED")
            self.incident(symbol, "EXIT_PREFLIGHT_FAILED", False)
            if prior is not None:
                self.db.execute("UPDATE safety SET prior=? WHERE symbol=?", (text(prior), symbol))
        if live:
            for _, o in live:
                self.cancel_order(o, monitoring=True)
            return
        i = reduce_id(self.stores.experiment, symbol, s["episode"], reason, s[group] + 1)
        o = AuthorizedOrder(
            intent_id=i,
            client_ref=client_ref(i),
            scope="synthetic",
            session_id=self.market.session.session_id,
            instrument_id=symbol,
            owner_epoch=self.epoch,
            purpose="REDUCE",
            side=side,
            order_type="LIMIT",
            quantity=abs(pos),
            limit=price,
            reserve_id=i,
            policy=self.limits.version,
            expires_at=self.clock.deadlines(self.market.session)[2],
        )
        with self.write():
            self.db.execute("UPDATE safety SET active=? WHERE symbol=?", (i, symbol))
            self.enqueue(o)
        self.dispatch(i)

    def monitor(self, *, revoked=()):
        self.deliver()
        if any(
            self.cancelled(o.intent_id) or (v and v[0] <= stamp(self.now))
            for _, o in self.orders()
            if (
                v := self.venue.db.execute(
                    "SELECT terminal_after FROM orders WHERE intent=?", (o.intent_id,)
                ).fetchone()
            )
        ):
            self.reconcile()
        plan = self.plan()
        with self.write():
            self.block("CAPACITY_EXCEEDED", bool(plan.reason))
            if plan.reason:
                self.log(",".join(plan.instruments), plan.reason)
        entry_cut, flat, _ = self.clock.deadlines(self.market.session)
        for symbol in plan.instruments:
            if self.db.execute(
                "SELECT 1 FROM observed WHERE instrument=? AND kind='RMS_ACTION'", (symbol,)
            ).fetchone():
                continue
            if self.position(symbol):
                self.protect(symbol)
                state = self.state_for(symbol)
                if not state["reason"] and not any(
                    o.purpose != "ENTRY" for _, o in self.orders(symbol)
                ):
                    with self.write():
                        self.incident(symbol, "COVERAGE_FAILURE")
                    self.request_exit(symbol, "PROTECT")
            if self.now >= flat:
                self.request_exit(symbol, "DEADLINE")
            state = self.state_for(symbol)
            cancel_entries = (
                self.band(symbol) is None
                or self.now >= entry_cut
                or self.halted(symbol)
                or (state and state["reason"] and self.position(symbol))
            )
            for r, o in self.orders(symbol, "ENTRY"):
                # Remember withdrawal per intent so a rate-limited cancellation
                # is retried even between scans, without blocking later entries.
                key = h("eligibility-revoked", o.intent_id)
                if symbol in revoked:
                    with self.write():
                        if self.once(key, symbol, "ENTRY_ELIGIBILITY_REVOKED"):
                            self.log(symbol, "ENTRY_ELIGIBILITY_REVOKED")
                if (
                    not cancel_entries
                    and not self.db.execute("SELECT 1 FROM observed WHERE id=?", (key,)).fetchone()
                ):
                    continue
                if r["status"] == "ACCEPTED" and self.capacity():
                    self.cancel_order(o, monitoring=True)
                elif r["status"] == "READY":
                    with self.write():
                        self.finish(o, "NOT_ACCEPTED")
            self.exit(symbol)
        return plan

    def settle(self, *args, **kwargs):
        result = super().settle(*args, **kwargs)
        self.monitor()
        return result
