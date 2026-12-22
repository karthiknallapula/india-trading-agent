"""Durability side of the synthetic venue. Trade evidence is scripted in Step 3.2."""

from datetime import timedelta

from pydantic import TypeAdapter

from trading.domain.common import Price
from trading.execution.contracts import AuthorizedOrder, BrokerSnapshot, CancelRequest
from trading.research.identity import decimal_text

from .clock import MIN
from .run import order_id, trade_id
from .stores import atomic, stamp


class Fenced(RuntimeError):
    """A stale writer must not advance either store."""


def guard(db, epoch, at):
    row = db.execute("SELECT epoch,instant FROM meta").fetchone()
    if epoch != row["epoch"]:
        raise Fenced("Stale owner")
    if stamp(at) < row["instant"]:
        raise ValueError("Clock rollback")
    db.execute("UPDATE meta SET instant=?", (stamp(at),))


class VenueStore:
    def __init__(self, db, clock):
        self.db = db
        self.clock = clock

    def terminal_status(self, row):
        return "CANCELLED"

    def before_snapshot(self, at):
        return at

    def snapshot(self, epoch, at, *, complete=True):
        with atomic(self.db):
            old = self.db.execute("SELECT epoch FROM meta").fetchone()[0]
            if epoch < old:
                raise Fenced("Stale registration")
            self.db.execute("UPDATE meta SET epoch=?", (epoch,))
            guard(self.db, epoch, at)
            through = self.before_snapshot(at) if complete else at
            if complete:
                self.db.execute(
                    "UPDATE orders SET sealed=1 WHERE terminal_after<=?", (stamp(through),)
                )
            orders = self.db.execute("SELECT * FROM orders ORDER BY rowid").fetchall()
            trades = self.db.execute("SELECT * FROM deliveries ORDER BY seq").fetchall()
            proof = BrokerSnapshot(
                outcome="OK" if complete else "UNAVAILABLE",
                complete=complete,
                registered_epoch=epoch,
                fenced_at=at,
                accepted_refs=tuple(o["ref"] for o in orders),
                observed_at=at,
                settled_through=through,
                cursor=len(trades),
                events=(),
            )
            return proof, orders, trades

    def accept(self, order, at):
        o = AuthorizedOrder.model_validate(order)
        if at >= o.expires_at:
            raise ValueError("Expired")
        with atomic(self.db):
            guard(self.db, o.owner_epoch, at)
            self.before_accept(o, at)
            self.db.execute(
                "INSERT INTO orders(intent,ref,body,accepted,working) VALUES(?,?,?,?,?)",
                (
                    o.intent_id,
                    o.client_ref,
                    o.model_dump_json(),
                    stamp(at),
                    stamp(self.clock.lifecycle(at).working),
                ),
            )

            self.on_accept(o, at)

    def before_accept(self, o, at):
        pass

    def on_accept(self, o, at):
        pass

    def acknowledge_order(self, epoch, at, intent):
        with atomic(self.db):
            guard(self.db, epoch, at)
            self.db.execute("UPDATE orders SET ack_pending=0 WHERE intent=?", (intent,))

    def cancel(self, request, at, *, last_end):
        """last_end is the last full eligible bar from the calendar, or None."""
        c = CancelRequest.model_validate(request)
        with atomic(self.db):
            guard(self.db, c.owner_epoch, at)
            row = self.db.execute(
                "SELECT * FROM orders WHERE intent=?", (c.target_intent,)
            ).fetchone()
            if not row:
                raise ValueError("Missing target")
            o = AuthorizedOrder.model_validate_json(row["body"])
            if (o.scope, o.instrument_id, o.session_id) != (c.scope, c.instrument_id, c.session_id):
                raise ValueError("Wrong scope")
            effective = self.clock.cancel_effective(at)
            if last_end is not None and (
                last_end > effective or stamp(last_end - MIN) < row["working"]
            ):
                raise ValueError("Invalid last eligible bar")
            final = max(effective, self.clock.cutoff(last_end)) if last_end else effective
            self.db.execute(
                "INSERT INTO cancels VALUES(?,?,?)", (c.intent_id, c.target_intent, stamp(at))
            )
            self.db.execute(
                "UPDATE orders SET cancel_at=?,terminal_after=? WHERE intent=?",
                (stamp(effective), stamp(final), c.target_intent),
            )

    def record_fill(self, epoch, intent, start, qty, price, budget, *, delay_us=0):
        """Persist one scripted allocation per order/bar, without a matching algorithm."""
        if any(type(n) is not int or n < 1 for n in (qty, budget)):
            raise ValueError("Invalid allocation")
        price = TypeAdapter(Price).validate_python(price, strict=True)
        if type(delay_us) is not int or not 0 <= delay_us <= self.clock.max_delivery_us:
            raise ValueError("Invalid delay")
        end = start + MIN
        at = self.clock.cutoff(end)
        tid = trade_id(order_id(intent), start)
        with atomic(self.db):
            guard(self.db, epoch, at)
            row = self.db.execute("SELECT * FROM orders WHERE intent=?", (intent,)).fetchone()
            if not row:
                raise ValueError("Unaccepted order")
            o = AuthorizedOrder.model_validate_json(row["body"])
            if (
                row["sealed"]
                or end > o.expires_at
                or o.purpose != "ENTRY"
                or stamp(start) < row["working"]
                or (row["cancel_at"] and stamp(end) > row["cancel_at"])
                or (row["terminal_after"] and stamp(at) > row["terminal_after"])
                or row["filled"] + qty > o.quantity
                or (price > o.limit if o.side == "BUY" else price < o.limit)
            ):
                raise ValueError("Impossible allocation")
            self.db.execute(
                "INSERT OR IGNORE INTO slots VALUES(?,?,?,0)",
                (o.instrument_id, stamp(start), budget),
            )
            if not self.db.execute(
                "UPDATE slots SET used=used+? WHERE instrument=? AND start=? AND budget=?",
                (qty, o.instrument_id, stamp(start), budget),
            ).rowcount:
                raise ValueError("Budget mismatch")
            self.db.execute("UPDATE orders SET filled=filled+? WHERE intent=?", (qty, intent))
            self.db.execute(
                """INSERT INTO deliveries(trade,intent,qty,price,start,evaluated,due)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    tid,
                    intent,
                    qty,
                    decimal_text(price),
                    stamp(start),
                    stamp(at),
                    stamp(at + timedelta(microseconds=delay_us)),
                ),
            )
        return tid

    def acknowledge(self, epoch, at, trade):
        with atomic(self.db):
            guard(self.db, epoch, at)
            self.db.execute(
                "UPDATE deliveries SET acknowledged=1 WHERE trade=? AND due<=?", (trade, stamp(at))
            )
