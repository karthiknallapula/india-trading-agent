"""One synthetic session. The caller advances virtual time in cutoff order."""

from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial

from trading.execution.contracts import AuthorizedOrder
from trading.research.identity import decimal_text

from .clock import MIN, final_close, first_bar
from .events import BLOCKS, Fill, Incident, Slot
from .journal import Journal, decode
from .matching import Band, Market, aligned, quote
from .run import external_id, h, order_id, trade_id
from .stores import atomic, stamp
from .venue_store import VenueStore, guard

DDL = """
CREATE TABLE IF NOT EXISTS working_reports(
 intent TEXT PRIMARY KEY REFERENCES orders(intent),due TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS closes(instrument TEXT,start TEXT,price TEXT,
 PRIMARY KEY(instrument,start));
CREATE TABLE IF NOT EXISTS active(intent TEXT PRIMARY KEY REFERENCES orders(intent),
 next_bar TEXT,trigger_end TEXT,trigger_due TEXT);
CREATE TABLE IF NOT EXISTS evaluations(instrument TEXT,start TEXT,cutoff TEXT,revision INTEGER,
 quality TEXT,qualified INTEGER,PRIMARY KEY(instrument,start));
CREATE TABLE IF NOT EXISTS allocations(trade TEXT PRIMARY KEY REFERENCES deliveries(trade),
 clamped INTEGER,improved INTEGER);
CREATE TABLE IF NOT EXISTS interventions(instrument TEXT PRIMARY KEY,notice TEXT,price TEXT,
 survivor TEXT,final_at TEXT,quantity INTEGER,cursor INTEGER,trade TEXT UNIQUE);
"""
PRIORITY = {"PROTECT": 0, "REDUCE": 1, "ENTRY": 2}


class Exchange(VenueStore):
    def __init__(self, db, clock, *, market, working_delay_us=0):
        super().__init__(db, clock)
        self.market = market
        self.working_delay_us = working_delay_us
        self.session = market.session
        self.close = final_close(self.session)
        self.db.executescript(DDL)

    def working_reports(self, at):
        """Replay only published stop confirmations. Receivers deduplicate by intent."""
        return self.db.execute(
            "SELECT intent,due FROM working_reports WHERE due<=? ORDER BY due,intent",
            (stamp(at),),
        )

    def record_fill(self, *args, **kwargs):
        raise RuntimeError("Use settle for matched orders")

    def before_accept(self, o, at):
        b = self.market.band(o.instrument_id, at, at)
        if (
            o.session_id != self.session.session_id
            or o.scope != "synthetic"
            or self.session.available_at > at
            or not self.clock.accepts(self.session, at, o.purpose)
            or not b
            or not b.trading
            or o.quantity % b.lot
            or any(
                p is not None and not b.permits(p)
                for p in (o.limit, o.trigger, o.child_limit, o.child_trigger)
            )
            or self.db.execute(
                "SELECT 1 FROM interventions WHERE instrument=?", (o.instrument_id,)
            ).fetchone()
        ):
            raise ValueError("Ineligible synthetic order")

    def on_accept(self, o, at):
        working = self.clock.lifecycle(at).working
        if o.purpose == "PROTECT":
            due = working + timedelta(microseconds=self.working_delay_us)
            self.db.execute("INSERT INTO working_reports VALUES(?,?)", (o.intent_id, stamp(due)))
        lower = max(working, dict(self.market.first_starts).get(o.intent_id, working))
        start = first_bar(self.session, lower)
        self.db.execute(
            "INSERT INTO active(intent,next_bar) VALUES(?,?)",
            (o.intent_id, stamp(start) if start else None),
        )
        end = self.close
        if o.purpose == "ENTRY":
            request = min(
                working + timedelta(microseconds=self.market.entry_ttl_us),
                self.clock.deadlines(self.session)[0],
            )
            end = min(end, self.clock.cancel_effective(request))
        self._fence(o.intent_id, end)

    def _fence(self, i, end):
        r = self.db.execute("SELECT cancel_at,working FROM orders WHERE intent=?", (i,)).fetchone()
        if r["cancel_at"]:
            end = min(end, datetime.fromisoformat(r["cancel_at"]))
        start = self.db.execute("SELECT next_bar FROM active WHERE intent=?", (i,)).fetchone()[0]
        last = end
        if start:
            s = datetime.fromisoformat(start)
            while s and s + MIN <= end:
                last = max(last, self.clock.cutoff(s + MIN))
                s = first_bar(self.session, s + MIN)
        self.db.execute(
            "UPDATE orders SET cancel_at=?,terminal_after=? WHERE intent=?",
            (stamp(end), stamp(last), i),
        )

    def cancel(self, request, at):
        from trading.execution.contracts import CancelRequest

        c = CancelRequest.model_validate(request)
        with atomic(self.db):
            guard(self.db, c.owner_epoch, at)
            r = self.db.execute(
                "SELECT * FROM orders WHERE intent=?", (c.target_intent,)
            ).fetchone()
            if not r or r["sealed"]:
                raise ValueError("No working target")
            o = decode(r)
            if (o.scope, o.instrument_id, o.session_id) != (c.scope, c.instrument_id, c.session_id):
                raise ValueError("Wrong target")
            self.db.execute(
                "INSERT INTO cancels VALUES(?,?,?)", (c.intent_id, c.target_intent, stamp(at))
            )
            self._fence(c.target_intent, self.clock.cancel_effective(at))

    def outstanding(self, instrument=None):
        rows = self.db.execute("""SELECT orders.*,next_bar,trigger_end,trigger_due
            FROM orders JOIN active USING(intent) WHERE sealed=0""")
        for r in rows:
            o = decode(r)
            if (instrument is None or o.instrument_id == instrument) and r["filled"] < o.quantity:
                yield r, o

    def due(self, instrument=None):
        for r, o in self.outstanding(instrument):
            if r["next_bar"]:
                s = datetime.fromisoformat(r["next_bar"])
                if stamp(s + MIN) <= r["cancel_at"]:
                    yield s, r, o

    def terminal_status(self, row):
        return "EXPIRED" if row["cancel_at"] == stamp(self.close) else "CANCELLED"

    def before_snapshot(self, at):
        # A restart at k may precede settlement. Keep that cutoff provisional.
        self.finalize(at)
        pending = [self.clock.cutoff(s + MIN) for s, _, _ in self.due()]
        return min(at, min(pending) - timedelta(microseconds=1)) if pending else at

    def settle(self, epoch, now, instrument, start, candles, *, delay_us=0):
        end = start + MIN
        if not instrument.startswith("syn:") or now != self.clock.cutoff(end):
            raise ValueError("Wrong publication cutoff")
        self.clock.lifecycle(now, delay_us)
        band, bar, quality, budget = self.market.evidence(instrument, start, now, candles)
        with atomic(self.db):
            guard(self.db, epoch, now)
            if any(s < start for s, _, _ in self.due()):
                raise ValueError("Unsettled earlier bar")
            self.db.execute("INSERT INTO slots VALUES(?,?,?,0)", (instrument, stamp(start), budget))
            rows = [(r, o) for s, r, o in self.due(instrument) if s == start]
            rows.sort(
                key=lambda x: (PRIORITY[x[1].purpose], x[0]["working"], order_id(x[1].intent_id))
            )
            if band is None:
                for _, order in list(self.outstanding(instrument)):
                    if order.purpose == "ENTRY":
                        self._fence(order.intent_id, self.clock.cancel_effective(now))
            following = first_bar(self.session, end)
            used = 0
            qualified = False
            for r, o in rows:
                i = o.intent_id
                self.db.execute(
                    "UPDATE active SET next_bar=? WHERE intent=?",
                    (stamp(following) if following else None, i),
                )
                if o.purpose in ("PROTECT", "REDUCE") and quality not in (
                    "VALID",
                    "ZERO_VOLUME",
                    "HALTED",
                ):
                    qualified = True
                if quality != "VALID" or not aligned(o.limit, band.tick):
                    continue
                if o.trigger is not None and not r["trigger_end"]:
                    if aligned(o.trigger, band.tick) and (
                        bar.low <= o.trigger if o.side == "SELL" else bar.high >= o.trigger
                    ):
                        self.db.execute(
                            "UPDATE active SET trigger_end=?,trigger_due=? WHERE intent=?",
                            (stamp(end), stamp(now + timedelta(microseconds=delay_us)), i),
                        )
                    continue
                price, clamped = quote(o.side, o.limit, bar, band, self.market.offset_ticks)
                n = min(budget - used, o.quantity - r["filled"])
                n -= n % band.lot
                if not n or price is None:
                    continue
                tid = trade_id(order_id(i), start)
                self.db.execute("UPDATE orders SET filled=filled+? WHERE intent=?", (n, i))
                self.db.execute(
                    """INSERT INTO deliveries(trade,intent,qty,price,start,evaluated,due)
                    VALUES(?,?,?,?,?,?,?)""",
                    (
                        tid,
                        i,
                        n,
                        decimal_text(price),
                        stamp(start),
                        stamp(now),
                        stamp(now + timedelta(microseconds=delay_us)),
                    ),
                )
                self.db.execute(
                    "INSERT INTO allocations VALUES(?,?,?)", (tid, clamped, price != o.limit)
                )
                used += n
            self.db.execute(
                "UPDATE slots SET used=? WHERE instrument=? AND start=?",
                (used, instrument, stamp(start)),
            )
            self.db.execute(
                "INSERT INTO evaluations VALUES(?,?,?,?,?,?)",
                (
                    instrument,
                    stamp(start),
                    stamp(now),
                    bar.revision if bar else None,
                    quality,
                    qualified,
                ),
            )
            if quality == "VALID":
                self.db.execute(
                    "INSERT INTO closes VALUES(?,?,?)",
                    (instrument, stamp(start), decimal_text(bar.close)),
                )
            self.finalize(now)
        return quality, used

    def intervene(self, epoch, now, instrument, price, *, survivor=None, verification=None):
        b = self.market.band(instrument, now, now)
        if b is None and verification is not None:
            b = Band.model_validate(verification)
            if (
                b.instrument != instrument
                or b.session != self.session.session_id
                or b.published > now
                or not b.effective <= now < b.until
            ):
                raise ValueError("Invalid independent verification")
        if not isinstance(price, Decimal) or not b or not b.permits(price):
            raise ValueError("Unverified intervention price")
        with atomic(self.db):
            guard(self.db, epoch, now)
            orders = list(self.outstanding(instrument))
            if survivor is not None and not any(
                o.intent_id == survivor
                and o.purpose == "PROTECT"
                and r["working"] <= stamp(now) < r["cancel_at"]
                for r, o in orders
            ):
                raise ValueError("Expected a working child")
            for _, o in orders:
                if o.intent_id != survivor:
                    self._fence(o.intent_id, now)
            fence = max(
                [now]
                + [self.clock.cutoff(s + MIN) for s, _, _ in self.due(instrument) if s + MIN <= now]
            )
            self.db.execute(
                """INSERT INTO interventions(instrument,notice,price,survivor,final_at)
                VALUES(?,?,?,?,?)""",
                (instrument, stamp(now), decimal_text(price), survivor, stamp(fence)),
            )
            self.finalize(now)

    def finalize(self, now):
        for v in self.db.execute(
            "SELECT rowid,* FROM interventions WHERE cursor IS NULL"
        ).fetchall():
            symbol = v["instrument"]
            if v["final_at"] > stamp(now) or any(
                stamp(s + MIN) <= v["notice"] for s, _, _ in self.due(symbol)
            ):
                continue
            pos = 0
            for r in self.db.execute("SELECT * FROM orders"):
                o = decode(r)
                if o.instrument_id == symbol:
                    pos += r["filled"] * (1 if o.side == "BUY" else -1)
            exp = self.db.execute("SELECT experiment FROM meta").fetchone()[0]
            self.db.execute(
                """UPDATE interventions SET quantity=?,trade=?,
                cursor=(SELECT count(*) FROM deliveries) WHERE instrument=?""",
                (-pos, external_id(exp, v["rowid"]), symbol),
            )


class Replay(Journal):
    """Journal plus a matched venue. Use one pair per frozen market profile."""

    def __init__(
        self, root, experiment, manifest, clock, start, market, *, working_delay_us=0, **opts
    ):
        self.market = Market.model_validate(market)
        super().__init__(
            root,
            experiment,
            h("matched-v1", manifest, self.market),
            clock,
            start,
            venue_factory=partial(Exchange, market=self.market, working_delay_us=working_delay_us),
            **opts,
        )

    def reconcile(self, **kwargs):
        self.db.execute("""CREATE TABLE IF NOT EXISTS observed(
            id TEXT PRIMARY KEY, instrument TEXT,kind TEXT)""")
        super().reconcile(**kwargs)

    def once(self, key, symbol, kind):
        return self.db.execute(
            "INSERT OR IGNORE INTO observed VALUES(?,?,?)", (key, symbol, kind)
        ).rowcount

    def incident(self, symbol, code, opening=True):
        key = h("instrument-block", symbol, code)
        changed = (
            self.once(key, symbol, code)
            if opening
            else self.db.execute("DELETE FROM observed WHERE id=?", (key,)).rowcount
        )
        if changed:
            self.stores.append(
                self.now,
                Incident(
                    kind="INCIDENT",
                    code=code,
                    scope="INSTRUMENT",
                    release=BLOCKS[code][1],
                    transition="OPEN" if opening else "RESOLVED",
                    evidence=(),
                    unresolved=0,
                ),
                key,
                source=(opening, self.now),
                instrument=symbol,
            )

    def check(self, o):
        self.venue.before_accept(o, self.now)
        if self.db.execute(
            """SELECT 1 FROM observed WHERE instrument=? AND kind IN
           ('RMS_ACTION','UNKNOWN_BAND','TRIGGERED_UNFILLED')""",
            (o.instrument_id,),
        ).fetchone():
            if o.purpose == "ENTRY":
                raise ValueError("Instrument blocked")

    def admit(self, o, signal, *, timer=None):
        self.check(o)
        return super().admit(o, signal, timer=timer)

    def dispatch(self, i, **kwargs):
        row = self.row(i)
        if row:
            self.check(decode(row))
        super().dispatch(i, **kwargs)

    def reduce(self, o):
        """Scripted authorized residual, without overlapping working protection."""
        o = AuthorizedOrder.model_validate(o)
        self.check(o)
        with self.write():
            pos = self.position(o.instrument_id)
            held = sum(
                r["reserved"]
                for r in self.db.execute("SELECT * FROM outbox")
                if decode(r).instrument_id == o.instrument_id and decode(r).purpose != "ENTRY"
            )
            if (
                o.owner_epoch != self.epoch
                or o.purpose != "REDUCE"
                or o.expires_at <= self.now
                or (o.side == "SELL") != (pos > 0)
                or o.quantity + held > abs(pos)
            ):
                raise ValueError("Unauthorized residual")
            self.enqueue(o)

    def advance(self, at):
        if any(self.venue.clock.cutoff(s + MIN) < at for s, _, _ in self.venue.due()):
            raise ValueError("Skipped settlement cutoff")
        super().advance(at)

    def position(self, symbol):
        row = self.db.execute(
            "SELECT quantity FROM positions WHERE instrument=?", (symbol,)
        ).fetchone()
        return row[0] if row else 0

    def settle(self, instrument, start, candles, *, delay_us=0):
        result = self.venue.settle(
            self.epoch, self.now, instrument, start, candles, delay_us=delay_us
        )
        if self.venue.db.execute(
            "SELECT 1 FROM interventions WHERE instrument=?", (instrument,)
        ).fetchone():
            self.reconcile()
        self.deliver()
        return result

    def intervene(self, instrument, price, *, survivor=None, verification=None):
        self.venue.intervene(
            self.epoch, self.now, instrument, price, survivor=survivor, verification=verification
        )
        self.reconcile()

    def deliver(self):
        with self.write():
            self.before_trades()
            self.observe()
        super().deliver()

    def child_expiry(self, entry):
        return self.venue.close

    def before_trades(self):
        db = self.venue.db
        for r in db.execute("""SELECT * FROM evaluations JOIN slots USING(instrument,start)
            ORDER BY cutoff,instrument"""):
            symbol = r["instrument"]
            key = h("slot", symbol, r["start"])
            if not self.once(key, symbol, "SLOT"):
                continue
            self.stores.append(
                self.now,
                Slot(
                    kind="SLOT",
                    start=datetime.fromisoformat(r["start"]),
                    cutoff=datetime.fromisoformat(r["cutoff"]),
                    quality=r["quality"],
                    revision=r["revision"],
                    used=r["used"],
                ),
                key,
                instrument=symbol,
            )
            self.incident(symbol, "UNKNOWN_BAND", r["quality"] == "UNRESOLVED_BAND")
            if r["qualified"]:
                reason = (
                    "QUALIFIED_UNRESOLVED_BAND"
                    if r["quality"] == "UNRESOLVED_BAND"
                    else "QUALIFIED_EXIT_DATA"
                )
                self.once(h("qualified", symbol, reason), symbol, reason)
        for r in db.execute(
            """SELECT * FROM active JOIN orders USING(intent)
            WHERE trigger_due<=? ORDER BY trigger_due,intent""",
            (stamp(self.now),),
        ):
            o = decode(r)
            if self.once(h("trigger", o.intent_id), o.instrument_id, "TRIGGER"):
                end = datetime.fromisoformat(r["trigger_end"])
                self.order_event(
                    o, "TRIGGERED_UNFILLED", effective=end, evaluated=self.venue.clock.cutoff(end)
                )
                self.incident(o.instrument_id, "TRIGGERED_UNFILLED")

    def observe(self):
        for r in self.venue.db.execute("SELECT * FROM interventions ORDER BY rowid"):
            self.incident(r["instrument"], "RMS_ACTION")
            for pending in self.db.execute("SELECT * FROM outbox WHERE status='READY'").fetchall():
                if decode(pending).instrument_id == r["instrument"]:
                    self.finish(decode(pending), "NOT_ACCEPTED")
        self.external()

    def external(self, before=None):
        rows = self.venue.db.execute(
            "SELECT * FROM interventions WHERE cursor IS NOT NULL ORDER BY rowid"
        )
        for r in rows:
            if before is not None and r["cursor"] >= before:
                continue
            symbol, tid, n = r["instrument"], r["trade"], r["quantity"]
            if not n or not self.once(tid, symbol, "EXTERNAL"):
                continue
            price = Decimal(r["price"])
            self.db.execute(
                """INSERT INTO positions VALUES(?,?) ON CONFLICT(instrument)
                DO UPDATE SET quantity=quantity+excluded.quantity""",
                (symbol, n),
            )
            ids = dict(instrument=symbol, trade=tid, order=h("rms", tid))
            self.stores.append(
                self.now,
                Fill(
                    kind="FILL",
                    quantity=n,
                    price=price,
                    evidence=h("rms-fill", tid, n, price),
                    cumulative=abs(n),
                ),
                tid,
                **ids,
                effective=datetime.fromisoformat(r["notice"]),
                evaluated=datetime.fromisoformat(r["final_at"]),
            )
            self.post_fill(ids, n, price)

    def receipt(self, t):
        self.external(t["seq"])
        o = decode(self.row(t["intent"]))
        before = self.position(o.instrument_id)
        ok = super().receipt(t)
        after = self.position(o.instrument_id)
        if ok and o.purpose != "ENTRY" and after != before and (before == 0 or before * after < 0):
            self.once(h("sign-flip", o.instrument_id), o.instrument_id, "SIGN_FLIP")
            self.block("SIGN_FLIP")
        return ok
