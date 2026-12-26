"""Local async contract over the same guarded journal used for replay."""

from datetime import datetime
from decimal import Decimal

from trading.execution.contracts import (
    AuthorizedOrder,
    BrokerEvent,
    BrokerSnapshot,
    CancelRequest,
    Capabilities,
    LookupResult,
    SubmissionResult,
)

from .clock import MIN
from .journal import decode
from .run import cancel_id, h, order_id
from .venue_store import Fenced

LOCAL = Capabilities(
    submit=True,
    cancel=True,
    reconcile=True,
    lookup=True,
    epoch_fence=True,
    stop_limit=True,
    partial_fills=True,
    short=True,
    max_reference_length=24,
)


def require_capabilities(c):
    caps = Capabilities.model_validate(c)
    if caps.max_reference_length < 24 or not all(
        getattr(caps, f)
        for f in (
            "submit",
            "cancel",
            "reconcile",
            "lookup",
            "epoch_fence",
            "stop_limit",
            "partial_fills",
            "short",
        )
    ):
        raise ValueError("Mandatory simulated capability unavailable")


class SyntheticPort:
    """The cursor counts committed trades. Event reads never acknowledge receipts."""

    def __init__(self, journal):
        self.j = journal

    async def capabilities(self):
        return LOCAL

    def _trades(self, rows, *, snapshot):
        cumulative = {}
        for r in rows:
            o = decode(self.j.row(r["intent"]))
            i = o.intent_id
            due = datetime.fromisoformat(r["due"])
            if not snapshot and due > self.j.now:
                continue
            cumulative[i] = cumulative.get(i, 0) + r["qty"]
            yield BrokerEvent(
                order_id=order_id(i),
                client_ref=o.client_ref,
                instrument_id=o.instrument_id,
                event_id=h("delivery", r["trade"]),
                status="FILLED" if cumulative[i] == o.quantity else "PARTIAL",
                effective_at=datetime.fromisoformat(r["start"]) + MIN,
                reported_at=min(due, self.j.now),
                cumulative=cumulative[i],
                trade_id=r["trade"],
                fill_qty=r["qty"],
                fill_price=Decimal(r["price"]),
            )

    async def reconcile(self, cursor=None):
        n = 0 if cursor is None else cursor
        if type(n) is not int or n < 0:
            raise ValueError("Invalid cursor")
        s, _, rows = self.j.venue.snapshot(self.j.epoch, self.j.now)
        if n > s.cursor:
            raise ValueError("Cursor beyond snapshot")
        return BrokerSnapshot.model_validate(
            s.model_copy(update={"events": tuple(self._trades(rows, snapshot=True))[n:]})
        )

    async def lookup(self, client_ref, broker_order_id=None):
        s = await self.reconcile()
        r = self.j.db.execute("SELECT * FROM outbox WHERE ref=?", (client_ref,)).fetchone()
        prior = (r["sent_epoch"] if r else None) or self.j.epoch
        status = "ABSENT_UNPROVEN"
        oid = None
        if client_ref in s.accepted_refs:
            if r and broker_order_id in (None, order_id(r["intent"])):
                status, oid = "FOUND", order_id(r["intent"])
            else:
                status = "UNKNOWN"
        elif r and prior < self.j.epoch and broker_order_id is None:
            status = "ABSENT_FENCED"
        return LookupResult(
            status=status, client_ref=client_ref, order_id=oid, prior_epoch=prior, snapshot=s
        )

    def result(self, outcome, oid=None):
        return SubmissionResult(outcome=outcome, observed_at=self.j.now, order_id=oid)

    async def submit(self, order):
        o = AuthorizedOrder.model_validate(order)
        r = self.j.row(o.intent_id)
        if not r or r["status"] != "READY" or decode(r) != o or o.owner_epoch != self.j.epoch:
            return self.result("INVALID")
        try:
            self.j.dispatch(o.intent_id)
        except Fenced:
            return self.result("UNKNOWN_SIDE_EFFECT")
        except (ValueError, RuntimeError):
            return self.result(
                "UNKNOWN_SIDE_EFFECT"
                if self.j.row(o.intent_id)["status"] == "SEND_STARTED"
                else "INVALID"
            )
        return self.result("OK", order_id(o.intent_id))

    async def cancel(self, order):
        c = CancelRequest.model_validate(order)
        r = self.j.row(c.target_intent)
        if (
            not r
            or r["status"] != "ACCEPTED"
            or c.owner_epoch != self.j.epoch
            or c.intent_id != cancel_id(c.target_intent, 1)
        ):
            return self.result("INVALID")
        o = decode(r)
        if o.purpose != "ENTRY" or (c.scope, c.session_id, c.instrument_id) != (
            o.scope,
            o.session_id,
            o.instrument_id,
        ):
            return self.result("UNSUPPORTED")
        try:
            self.j.cancel_order(o)
        except (Fenced, RuntimeError):
            return self.result("UNKNOWN_SIDE_EFFECT")
        except ValueError:
            return self.result("INVALID")
        return self.result("OK", order_id(o.intent_id))

    async def events(self):
        rows = self.j.venue.db.execute("SELECT * FROM deliveries ORDER BY seq")
        for event in self._trades(rows, snapshot=False):
            yield event
