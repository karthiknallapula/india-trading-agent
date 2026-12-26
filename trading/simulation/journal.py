"""Crash-safe synthetic fixture driver. No production execution adapter."""

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, localcontext

from trading.execution.contracts import AuthorizedOrder, LookupResult

from .clock import MIN, Work
from .events import (
    BLOCKS,
    Commitment,
    Fill,
    Incident,
    Order,
    Posting,
    Recovery,
    Verdict,
    recovery_only,
)
from .run import child_id, client_ref, entry_id, h, order_id, trade_id
from .stores import Stores, atomic, new_pair, stamp
from .venue_store import VenueStore, guard


def decode(row):
    return AuthorizedOrder.model_validate_json(row["body"])


class Journal:
    def __init__(
        self,
        root,
        experiment,
        manifest,
        clock,
        start,
        *,
        create=False,
        complete=True,
        hook=lambda stage: None,
        venue_factory=VenueStore,
        checkpoint=None,
    ):
        self.clock = clock
        binding = h("binding", manifest, clock, start)
        if create:
            with new_pair(root) as staging:
                self._open(
                    Stores(staging, experiment, binding, start, create=True),
                    venue_factory,
                    hook,
                    complete,
                    checkpoint,
                )
                self.close()
            self.stores = Stores(root, experiment, binding, start)
            self.db = self.stores.engine
            self.venue.db = self.stores.venue
        else:
            self._open(
                Stores(root, experiment, binding, start), venue_factory, hook, complete, checkpoint
            )

    def _open(self, stores, venue_factory, hook, complete, checkpoint):
        self.stores = stores
        self.db = self.stores.engine

        self.hook = hook
        self._reconciling = False
        try:
            self.venue = venue_factory(self.stores.venue, self.clock)
            with atomic(self.db):
                if checkpoint:
                    checkpoint(self.db)
                self.db.execute("UPDATE meta SET epoch=epoch+1")
                self.epoch, t = self.db.execute("SELECT epoch,instant FROM meta").fetchone()
                self.now = datetime.fromisoformat(t)
                for name in ("economic", "recovery"):
                    for _ in self.stores.lines(name):
                        pass
                self.timers()
            self.reconcile(complete=complete, restart=True)
        except BaseException:
            self.close()
            raise

    def close(self):
        self.stores.close()

    @contextmanager
    def write(self):
        # Publish a pending hold before any attempted work, even if that work rolls back.
        if not self._reconciling and self.db.execute("SELECT 1 FROM deferred_block").fetchone():
            with atomic(self.db):
                guard(self.db, self.epoch, self.now)
                self._publish_hold()
        with atomic(self.db):
            guard(self.db, self.epoch, self.now)
            yield

    def advance(self, at):
        with self.write():
            guard(self.db, self.epoch, at)
        self.now = at

    def timers(self):
        return sorted(
            (Work.model_validate_json(r[0]) for r in self.db.execute("SELECT body FROM timers")),
            key=lambda w: w.key,
        )

    def row(self, i):
        return self.db.execute("SELECT * FROM outbox WHERE intent=?", (i,)).fetchone()

    def audit(self, op, result, links=()):
        self.stores.append(
            self.now,
            Recovery(
                kind="RECOVERY",
                checkpoint=f"epoch-{self.epoch}",
                operation=op,
                watermark=self.now,
                result=result,
                links=links,
            ),
            h("audit", op, self.epoch),
        )

    def block(self, code, opening=True):
        sql = (
            "INSERT OR IGNORE INTO blocks VALUES(?)"
            if opening
            else "DELETE FROM blocks WHERE code=?"
        )
        if not self.db.execute(sql, (code,)).rowcount:
            return
        if code == "UNKNOWN_WRITE" and self._reconciling:
            if opening:
                self.db.execute("INSERT INTO deferred_block VALUES(?,?)", (code, stamp(self.now)))
                self.audit("HOLD", "OPEN")
                return
            pending = self.db.execute("SELECT opened FROM deferred_block").fetchone()
            if pending and recovery_only(
                reconcile_only=True,
                same_instant=pending[0] == stamp(self.now),
                cleared=True,
                affected_work=False,
            ):
                self.db.execute("DELETE FROM deferred_block")
                self.audit("HOLD", "RESOLVED")
                return
            self._publish_hold()
        self._incident(code, opening)

    def _publish_hold(self):
        if self.db.execute("DELETE FROM deferred_block").rowcount:
            self._incident("UNKNOWN_WRITE", True)

    def _incident(self, code, opening):
        scope, release = BLOCKS[code]
        n = self.db.execute("SELECT COALESCE(SUM(reserved),0) FROM outbox").fetchone()[0]
        self.stores.append(
            self.now,
            Incident(
                kind="INCIDENT",
                scope=scope,
                code=code,
                release=release,
                transition="OPEN" if opening else "RESOLVED",
                evidence=(),
                unresolved=n,
            ),
            h("block", code),
            source=(opening, self.now),
        )

    def order_event(self, o, status, **times):
        i = o.intent_id
        row = self.row(i)
        self.stores.append(
            self.now,
            Order(
                kind="INTENT" if status == "RESERVED" else "ORDER",
                side=o.side,
                quantity=o.quantity,
                limit=o.limit,
                trigger=o.trigger,
                reference=o.client_ref,
                status=status,
                cumulative=row["filled"],
                unresolved=row["reserved"],
            ),
            i,
            instrument=o.instrument_id,
            intent=i,
            source=status,
            order=order_id(i)
            if status in ("ACCEPTED", "CANCELLED", "EXPIRED", "TRIGGERED_UNFILLED")
            else None,
            **times,
        )

    def reserve_amount(self, o, n):
        return n * o.limit

    def reserve(self, o, reason, trade=None):
        n = self.row(o.intent_id)["reserved"]
        with localcontext() as ctx:
            ctx.prec = 64
            self.stores.append(
                self.now,
                Commitment(
                    kind="RESERVE" if o.purpose == "ENTRY" else "PROTECTION",
                    owner=o.reserve_id,
                    pending=n,
                    verified=0,
                    unknown=0,
                    amount=self.reserve_amount(o, n),
                    residual=0,
                    reason=reason,
                ),
                o.intent_id,
                source=(reason, trade),
                instrument=o.instrument_id,
                intent=o.intent_id,
            )

    def enqueue(self, o):
        self.db.execute(
            "INSERT INTO outbox(intent,ref,body,status,reserved) VALUES(?,?,?,'READY',?)",
            (o.intent_id, o.client_ref, o.model_dump_json(), o.quantity),
        )
        self.order_event(o, "RESERVED")
        self.reserve(o, "CLAIM")

    def authorization_source(self, signal):
        return signal, "SCRIPTED"

    def authorize(self, o):
        pass

    def admit(self, o, signal, *, timer=None):
        o = AuthorizedOrder.model_validate(o)
        if (
            o.purpose != "ENTRY"
            or not o.instrument_id.startswith("syn:")
            or o.scope != "synthetic"
            or o.owner_epoch != self.epoch
            or o.expires_at <= self.now
            or o.intent_id != entry_id(self.stores.experiment, signal)
        ):
            raise ValueError("Invalid synthetic entry")
        with self.write():
            if self.db.execute("SELECT 1 FROM blocks").fetchone():
                raise RuntimeError("Blocked")
            if not self.db.execute(
                "INSERT OR IGNORE INTO claims VALUES(?,?)", (signal, o.intent_id)
            ).rowcount:
                return False
            self.authorize(o)
            decision, reason = self.authorization_source(signal)
            self.stores.append(
                self.now,
                Verdict(
                    kind="VERDICT",
                    decision=decision,
                    state="ALLOWED",
                    policy=o.policy,
                    reason=reason,
                ),
                decision,
                instrument=o.instrument_id,
            )
            self.enqueue(o)
            if timer is not None:
                timer = Work.model_validate(timer)
                if timer.at < self.now:
                    raise ValueError("Past timer")
                self.db.execute(
                    "INSERT INTO timers VALUES(?,?,?)",
                    (o.intent_id, stamp(timer.at), timer.model_dump_json()),
                )
            self.hook("CP1")
        return True

    def finish(self, o, status):
        terminal = status in ("NOT_ACCEPTED", "CANCELLED", "EXPIRED")
        self.db.execute(
            "UPDATE outbox SET status=?,reserved=CASE WHEN ? THEN 0 ELSE reserved END "
            "WHERE intent=?",
            (status, terminal, o.intent_id),
        )
        self.order_event(o, "REJECTED" if status == "NOT_ACCEPTED" else status)
        if terminal:
            self.db.execute("DELETE FROM timers WHERE id=?", (o.intent_id,))
            self.reserve(o, status)

    def blocked(self, row):
        return self.db.execute("SELECT 1 FROM blocks").fetchone()

    def before_send(self, o):
        pass

    def dispatch(self, i, *, decline=False, revalidate=None):
        with self.write():
            row = self.row(i)
            if (
                not row
                or row["status"] != ("READY" if revalidate is None else "REVALIDATE")
                or self.blocked(row)
            ):
                raise RuntimeError("Not dispatchable")
            o = decode(row).model_copy(update={"owner_epoch": self.epoch})
            if revalidate is not None:
                self._check_child(row, revalidate)
            if self.now >= o.expires_at:
                raise ValueError("Expired")
            self.db.execute(
                "UPDATE outbox SET status='SEND_STARTED',sent_epoch=?,attempts=attempts+1 "
                "WHERE intent=?",
                (self.epoch, i),
            )
            self.before_send(o)
            self.audit("SEND_STARTED", o.purpose, (i,))
        self.hook("CP2")
        if not decline:
            self.venue.accept(o, self.now)
        self.hook("CP3")
        with self.write():
            self.finish(o, "NOT_ACCEPTED" if decline else "ACCEPTED")
        self.hook("CP4")
        if not decline:
            self.venue.acknowledge_order(self.epoch, self.now, i)

    def reconcile_cancels(self, proof):
        return set()

    def unknown_writes(self, symbols):
        self.block("UNKNOWN_WRITE", symbols is None or bool(symbols))

    def exhausted_child(self, o):
        self.finish(o, "NOT_ACCEPTED")

    def reconcile(self, *, complete=True, restart=False):
        self._reconciling = True
        try:
            self._reconcile(complete, restart)
        finally:
            self._reconciling = False

    def _reconcile(self, complete, restart):
        proof, orders, trades = self.venue.snapshot(self.epoch, self.now, complete=complete)
        with self.write():
            self.audit("RECONCILE", proof.outcome)
            if not proof.complete:
                self.unknown_writes(None)
                return
            found = {r["intent"]: r for r in orders}
            cursor = self.db.execute("SELECT cursor FROM progress").fetchone()[0]
            if (
                proof.cursor < cursor
                or any(t["seq"] != k for k, t in enumerate(trades, 1))
                or any(t["intent"] not in found for t in trades)
            ):
                self.block("SYSTEM_UNCERTAINTY")
                return
            for i, r in found.items():
                local = self.row(i)
                if (
                    not local
                    or local["ref"] != r["ref"]
                    or local["status"] in ("READY", "NOT_ACCEPTED", "REVALIDATE")
                    or decode(local).model_copy(update={"owner_epoch": local["sent_epoch"]})
                    != decode(r)
                ):
                    self.block("SYSTEM_UNCERTAINTY")
                    return
            unknown = self.reconcile_cancels(proof)
            for row in self.db.execute("SELECT * FROM outbox ORDER BY rowid").fetchall():
                i = row["intent"]
                if row["status"] != "SEND_STARTED":
                    if (
                        row["status"] not in ("READY", "NOT_ACCEPTED", "REVALIDATE")
                        and i not in found
                    ):
                        unknown.add(decode(row).instrument_id)
                    continue
                o = decode(row)
                status = (
                    "FOUND"
                    if i in found
                    else "ABSENT_FENCED"
                    if self.epoch > row["sent_epoch"]
                    else "ABSENT_UNPROVEN"
                )
                action = LookupResult(
                    status=status,
                    client_ref=o.client_ref,
                    prior_epoch=row["sent_epoch"],
                    order_id=order_id(i) if i in found else None,
                    snapshot=proof,
                ).recovery(o.purpose)
                self.audit("LOOKUP", status, (i,))
                if action == "RECONCILE":
                    self.finish(o, "ACCEPTED")
                elif action == "CLOSE_NOT_ACCEPTED":
                    self.finish(o, "NOT_ACCEPTED")
                elif action == "REVALIDATE_RESIDUAL" and row["attempts"] == 1:
                    self.db.execute("UPDATE outbox SET status='REVALIDATE' WHERE intent=?", (i,))
                elif action == "REVALIDATE_RESIDUAL":
                    # A newer owner proved the retry absent. Never send this key again.
                    self.exhausted_child(o)
                else:
                    unknown.add(o.instrument_id)
            self.before_trades()
            for t in trades:
                if not self.receipt(t):
                    return
            self.observe()
            for r in orders:
                row = self.row(r["intent"])
                if row["filled"] != r["filled"]:
                    unknown.add(decode(row).instrument_id)
                elif (
                    r["terminal_after"]
                    and r["terminal_after"] <= stamp(proof.settled_through)
                    and row["reserved"]
                ):
                    self.finish(decode(row), self.venue.terminal_status(r))
            self.db.execute("UPDATE progress SET cursor=?", (proof.cursor,))
            self.unknown_writes(unknown)
            if restart:
                self.audit("RESTORE", "DONE")

        for r in orders:
            if r["ack_pending"]:
                self.venue.acknowledge_order(self.epoch, self.now, r["intent"])

    def retry_child(self, i, validate):
        self.dispatch(i, revalidate=validate)

    def _check_child(self, row, validate):
        o = decode(row).model_copy(update={"owner_epoch": self.epoch})
        position = self.db.execute(
            "SELECT quantity FROM positions WHERE instrument=?", (o.instrument_id,)
        ).fetchone()[0]
        held = sum(
            r["reserved"]
            for r in self.db.execute("SELECT * FROM outbox")
            if decode(r).instrument_id == o.instrument_id and decode(r).purpose == "PROTECT"
        )
        if (
            o.purpose != "PROTECT"
            or self.now >= o.expires_at
            or held > abs(position)
            or (o.side == "SELL") != (position > 0)
            or validate(o, self.now) is not True
        ):
            raise ValueError("Unsafe child")

    def deliver(self):
        rows = self.venue.db.execute(
            "SELECT * FROM deliveries WHERE acknowledged=0 AND due<=? ORDER BY due,seq",
            (stamp(self.now),),
        ).fetchall()
        for t in rows:
            with self.write():
                if not self.receipt(t):
                    return
            self.hook("BEFORE_ACK")
            self.venue.acknowledge(self.epoch, self.now, t["trade"])

    def child_expiry(self, entry):
        return entry.expires_at

    def before_trades(self):
        pass

    def observe(self):
        pass

    def receipt(self, t):
        if not self.db.in_transaction:
            raise RuntimeError("Missing engine transaction")
        i, tid, n = t["intent"], t["trade"], t["qty"]
        evidence = h("execution", tid, i, n, t["price"], t["start"], t["evaluated"])
        prev = self.db.execute("SELECT evidence FROM receipts WHERE trade=?", (tid,)).fetchone()
        if prev:
            if prev[0] != evidence:
                self.block("CONFLICTING_DUPLICATE")
                return False
            self.audit("DUPLICATE", "IGNORED", (tid,))
            return True
        row = self.row(i)
        o = decode(row)
        start = datetime.fromisoformat(t["start"])
        if (
            row["status"] != "ACCEPTED"
            or n > row["reserved"]
            or tid != trade_id(order_id(i), start)
        ):
            raise ValueError("Unexpected scripted trade")
        self.db.execute("INSERT INTO receipts VALUES(?,?,?,?,?)", (tid, i, n, t["price"], evidence))
        self.db.execute(
            "UPDATE outbox SET filled=filled+?,reserved=reserved-? WHERE intent=?", (n, n, i)
        )
        if n == row["reserved"]:
            self.db.execute("UPDATE outbox SET status='FILLED' WHERE intent=?", (i,))
            self.db.execute("DELETE FROM timers WHERE id=?", (i,))
        signed = n if o.side == "BUY" else -n
        self.db.execute(
            """INSERT INTO positions VALUES(?,?) ON CONFLICT(instrument)
            DO UPDATE SET quantity=quantity+excluded.quantity""",
            (o.instrument_id, signed),
        )
        price = Decimal(t["price"])
        ids = dict(instrument=o.instrument_id, intent=i, order=order_id(i), trade=tid)
        self.stores.append(
            self.now,
            Fill(
                kind="FILL",
                quantity=signed,
                price=price,
                evidence=evidence,
                cumulative=row["filled"] + n,
            ),
            tid,
            **ids,
            effective=start + MIN,
            evaluated=datetime.fromisoformat(t["evaluated"]),
        )
        self.post_fill(ids, signed, price)
        self.reserve(o, "FILL", tid)
        if o.purpose != "ENTRY":
            return True
        child = child_id(i, tid)
        self.db.execute(
            "INSERT INTO children VALUES(?,?,?,?,?)",
            (tid, child, n, str(o.child_trigger), str(o.child_limit)),
        )
        self.enqueue(
            AuthorizedOrder(
                intent_id=child,
                client_ref=client_ref(child),
                scope=o.scope,
                session_id=o.session_id,
                instrument_id=o.instrument_id,
                owner_epoch=self.epoch,
                purpose="PROTECT",
                side="SELL" if signed > 0 else "BUY",
                order_type="STOP_LIMIT",
                quantity=n,
                limit=o.child_limit,
                trigger=o.child_trigger,
                reserve_id=child,
                policy=o.policy,
                expires_at=self.child_expiry(o),
            )
        )
        return True

    def post_fill(self, ids, signed, price):
        with localcontext() as ctx:
            ctx.prec = 64
            self.stores.append(
                self.now,
                Posting(
                    kind="POSTING",
                    lots=((ids["trade"], signed),),
                    cash=-signed * price,
                    collateral=Decimal(0),
                    restricted=Decimal(0),
                    realized=Decimal(0),
                    costs=(),
                ),
                ids["trade"],
                **ids,
            )
