"""One synthetic scope and IST session per journal. No floating-point SQL arithmetic."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Context, Inexact, localcontext
from decimal import Decimal as D

from trading.research.identity import decimal_text as text

from .accounting import (
    ZERO,
    Balance,
    Lot,
    Policy,
    allocate,
    entry_budget,
    exact,
    exit_fees,
    open_price_risk,
    open_risk,
    pledged,
)
from .clock import MIN
from .events import Mark, Posting
from .exchange import Replay
from .journal import decode
from .run import h, order_id
from .stores import stamp

SCHEMA = """
CREATE TABLE account(id INTEGER PRIMARY KEY CHECK(id=1),cash TEXT,fees TEXT,
 realized TEXT,high TEXT,finalized INTEGER);
CREATE TABLE fifo(seq INTEGER PRIMARY KEY,instrument TEXT,trade TEXT UNIQUE,
 quantity INTEGER NOT NULL,price TEXT NOT NULL);
CREATE TABLE turnover(id TEXT PRIMARY KEY,value TEXT);
CREATE TABLE charges(id TEXT PRIMARY KEY,kind TEXT,amount TEXT);
CREATE TABLE valuations(instrument TEXT PRIMARY KEY,bar_end TEXT,price TEXT,revision INTEGER);
CREATE TABLE holds(intent TEXT PRIMARY KEY,price TEXT,lot INTEGER,tick TEXT,exit_price TEXT);
CREATE TABLE mark_log(instrument TEXT,start TEXT,PRIMARY KEY(instrument,start));
"""


class Veto(ValueError):
    """An authorization would exceed the synthetic account limits."""


class FundedReplay(Replay):
    max_reductions = 0

    def exit_fee_price(self, o, band):
        return band.upper if self.max_reductions else o.child_limit

    def __init__(self, root, experiment, manifest, clock, start, market, policy, **opts):
        self.policy = Policy.model_validate(policy)
        self.fees = self.policy.select(market.session.trade_date, start)
        self.initializing = opts.get("create", False)
        super().__init__(
            root, experiment, h("account-v3", manifest, self.policy), clock, start, market, **opts
        )
        self.initializing = False

    def reconcile(self, **kwargs):
        if self.initializing:
            self.db.executescript(SCHEMA)
            with super().write():
                opening = text(self.policy.opening)
                self.db.execute("INSERT INTO account VALUES(1,?,'0','0',?,0)", (opening, opening))
                if self.policy.fixed:
                    self.charge("FIXED", self.policy.fixed)
        super().reconcile(**kwargs)
        if kwargs.get("complete", True):
            self.emit_marks()

    def state(self):
        return self.db.execute("SELECT * FROM account WHERE id=1").fetchone()

    def lots(self, symbol=None):
        return [
            Lot(r["trade"], r["quantity"], D(r["price"]))
            for r in self.db.execute("SELECT * FROM fifo ORDER BY seq")
            if symbol is None or symbol == r["instrument"]
        ]

    def prior(self, key):
        row = self.db.execute("SELECT value FROM turnover WHERE id=?", (key,)).fetchone()
        return D(row[0]) if row else ZERO

    def update(self, cash, fees, realized=ZERO):
        r = self.state()
        if r["finalized"]:
            raise RuntimeError("Closed accounting session")
        self.db.execute(
            "UPDATE account SET cash=?,fees=?,realized=?",
            (
                text(D(r["cash"]) + cash),
                text(D(r["fees"]) + fees),
                text(D(r["realized"]) + realized),
            ),
        )

    @exact
    def charge(self, kind, value):
        cause = h("session-charge", self.stores.experiment, kind)
        self.db.execute("INSERT INTO charges VALUES(?,?,?)", (cause, kind, text(value)))
        self.update(-value, value if kind == "ROUNDING" else ZERO)
        self.stores.append(
            self.now,
            Posting(
                kind="POSTING",
                lots=(),
                cash=-value,
                collateral=ZERO,
                restricted=ZERO,
                costs=((kind, value),),
                realized=ZERO,
            ),
            cause,
        )

    @exact
    def post_fill(self, ids, signed, price):
        symbol, tid, key = ids["instrument"], ids["trade"], ids["order"]
        value = abs(signed) * price
        prior = self.prior(key)
        costs = self.fees.delta("BUY" if signed > 0 else "SELL", value, prior)
        if ids.get("intent") is None and self.policy.rms_charge is not None:
            costs += (("RMS", self.policy.rms_charge),)
        lots, p = allocate(self.lots(symbol), tid, signed, price, costs)
        self.db.execute("DELETE FROM fifo WHERE instrument=?", (symbol,))
        self.db.executemany(
            "INSERT INTO fifo(instrument,trade,quantity,price) VALUES(?,?,?,?)",
            [(symbol, lot.trade, lot.quantity, text(lot.price)) for lot in lots],
        )
        self.db.execute("INSERT OR REPLACE INTO turnover VALUES(?,?)", (key, text(prior + value)))
        self.update(p.cash, sum(v for _, v in costs), p.realized)
        self.stores.append(self.now, p, tid, **ids)
        self.verify()
        return p

    def remaining_children(self, o):
        # Exchange.due requires a full minute before the cancellation fence.
        # One fill per order per bar, including delayed or unreported fills.
        window = self.market.entry_ttl_us + self.clock.cancel_us
        used = self.db.execute(
            "SELECT count(*) FROM receipts WHERE intent=?", (o.intent_id,)
        ).fetchone()[0]
        return max(1, window // 60_000_000 - used)

    def projected_loss(self, o, n, band):
        return entry_budget(
            o,
            n,
            band,
            self.fees,
            self.policy,
            self.prior(order_id(o.intent_id)),
            max_orders=self.remaining_children(o) + self.max_reductions,
            exit_price=self.exit_fee_price(o, band),
        )

    @exact
    def entry_funding(self, o, n, price, lot, exit_price):
        value = price * n
        entry = self.fees.cost(o.side, value, self.prior(order_id(o.intent_id)))
        exits = exit_fees(
            "SELL" if o.side == "BUY" else "BUY",
            n,
            lot,
            self.fees,
            self.remaining_children(o) + self.max_reductions,
            exit_price,
        )
        return value + entry + exits

    @exact
    def reserve_amount(self, o, n):
        if not n:
            return ZERO
        if o.purpose == "ENTRY":
            price, lot, exit_price = self.db.execute(
                "SELECT price,lot,exit_price FROM holds WHERE intent=?", (o.intent_id,)
            ).fetchone()
            return self.entry_funding(o, n, D(price), lot, D(exit_price))
        value = o.limit * n
        cost = self.fees.cost(o.side, value, self.prior(order_id(o.intent_id)))
        if o.side == "SELL":
            return cost
        # Use proceeds and collateral only for the matching FIFO cover.
        funding = ZERO
        skip = 0
        for row in self.db.execute("SELECT * FROM outbox WHERE reserved>0 ORDER BY rowid"):
            other = decode(row)
            if other.intent_id == o.intent_id:
                break
            if (
                other.instrument_id == o.instrument_id
                and other.side == "BUY"
                and other.purpose != "ENTRY"
            ):
                skip += row["reserved"]
        for lot in self.lots(o.instrument_id):
            if lot.quantity >= 0:
                continue
            size = -lot.quantity
            taken = min(size, skip)
            skip -= taken
            shares = min(n, size - taken)
            funding += 2 * shares * lot.price
            n -= shares
        return max(ZERO, value + cost - funding)

    def band(self, symbol):
        return self.market.band(symbol, self.now, self.now)

    def mark_for(self, symbol):
        r = self.db.execute("SELECT * FROM valuations WHERE instrument=?", (symbol,)).fetchone()
        if r is None:
            return None, False
        age = self.now - datetime.fromisoformat(r["bar_end"])
        return D(r["price"]), timedelta(0) <= age <= timedelta(seconds=120)

    def verified_limit(self, lot):
        return None

    def open_exit_costs(self, quantity, children, band, pending_entry):
        """Only add the portion not already reserved for an unfilled entry."""
        side = "SELL" if quantity > 0 else "BUY"
        orders = children + self.max_reductions
        shares = abs(quantity)
        reserved = ZERO
        if pending_entry:
            order, remaining = pending_entry
            possible = self.remaining_children(order)
            reserved = exit_fees(
                side, remaining, band.lot, self.fees, possible + self.max_reductions, band.upper
            )
            shares += remaining
            orders += possible
        return exit_fees(side, shares, band.lot, self.fees, orders, band.upper) - reserved

    @exact
    def balance(self):
        r = self.state()
        cash, fees, realized, high = map(D, (r["cash"], r["fees"], r["realized"], r["high"]))
        pending = gross = stress = market_value = unrealized = ZERO
        exit_reserves = {}
        pending_entries = {}
        fresh = known = bounded = True
        shorts = pledged(self.lots())
        for row in self.db.execute("SELECT * FROM outbox WHERE reserved>0"):
            o, n = decode(row), row["reserved"]
            reserve = self.reserve_amount(o, n)
            pending += reserve
            if o.purpose != "ENTRY":
                exit_reserves[o.instrument_id] = exit_reserves.get(o.instrument_id, ZERO) + reserve
            if o.purpose == "ENTRY":
                gross += o.limit * n
                b = self.band(o.instrument_id)
                if b is None or n % b.lot:
                    bounded = False
                else:
                    pending_entries[o.instrument_id] = (o, n)
                    stress += self.projected_loss(o, n, b)
        for row in self.db.execute("SELECT * FROM positions WHERE quantity!=0"):
            symbol = row["instrument"]
            mark, current = self.mark_for(symbol)
            fresh = fresh and current
            if mark is None:
                known = False
                continue
            b = self.band(symbol)
            lots = self.lots(symbol)
            if self.max_reductions and b is not None:
                # One shared replacement allowance per symbol, even during
                # cancellation. Keep actual exit commitments if they are larger.
                quantity = row["quantity"]
                if quantity % b.lot:
                    bounded = False
                else:
                    costs = self.open_exit_costs(
                        quantity, len(lots), b, pending_entries.get(symbol)
                    )
                    stress += costs
                    if not r["finalized"]:
                        pending += max(ZERO, costs - exit_reserves.get(symbol, ZERO))
            for lot in lots:
                gross += abs(lot.quantity) * mark
                market_value += lot.quantity * mark
                unrealized += lot.quantity * (mark - lot.price)
                if b is None:
                    bounded = False
                elif self.max_reductions:
                    stress += open_price_risk(lot, mark, b, self.policy, self.verified_limit(lot))
                else:
                    # Never infer working protection from an ACK. Until the monitor
                    # supplies verification the adverse endpoint remains in force.
                    child = self.db.execute(
                        """SELECT o.intent FROM children c JOIN outbox o
                        ON o.intent=c.intent WHERE c.trade=? AND o.reserved>=?""",
                        (lot.trade, abs(lot.quantity)),
                    ).fetchone()
                    prior = self.prior(order_id(child[0])) if child else ZERO
                    stress += open_risk(
                        lot, mark, b, self.fees, self.policy, self.verified_limit(lot), prior
                    )
        equity = cash + market_value if known else None
        if known:
            high = max(high, equity)
        return Balance(
            cash,
            shorts,
            shorts,
            pending,
            cash - 2 * shorts - pending,
            realized,
            unrealized if known else None,
            fees,
            self.policy.fixed,
            equity,
            high,
            max(ZERO, self.policy.opening - equity) if known else None,
            high - equity if known else None,
            gross if known else None,
            fresh,
            stress if fresh and bounded else None,
            bool(r["finalized"]),
        )

    @exact
    def verify(self):
        a = self.balance()
        inventory = ZERO
        for row in self.db.execute("SELECT * FROM positions"):
            lots = self.lots(row["instrument"])
            if sum(x.quantity for x in lots) != row["quantity"]:
                raise ArithmeticError("FIFO does not reconcile to positions")
            inventory += sum(x.price * x.quantity for x in lots)
        net = a.realized - a.fees - a.fixed
        if a.cash + inventory != self.policy.opening + net:
            raise ArithmeticError("Cash reconciliation failed")
        if a.equity is not None and a.equity - self.policy.opening != net + a.unrealized:
            raise ArithmeticError("Equity reconciliation failed")
        self.db.execute("UPDATE account SET high=?", (text(a.high_water),))
        return a

    @contextmanager
    def write(self):
        with super().write(), localcontext(Context(prec=80)) as ctx:
            ctx.traps[Inexact] = True
            yield
            a = self.verify()
            if a.free < 0:
                self.block("FUNDING_DEFICIT")
            if a.daily_loss is not None and a.daily_loss >= self.policy.daily_cap:
                self.block("LOSS_CAP")
            if a.drawdown is not None and a.drawdown >= self.policy.drawdown_cap:
                self.block("DRAWDOWN_CAP")
            self.block("STALE_MARK", not a.fresh)

    def advance(self, at):
        super().advance(at)
        # Persist any mark staleness transition at the new virtual instant.
        with self.write():
            pass

    def blocked(self, row):
        if decode(row).purpose == "ENTRY":
            a = self.balance()
            return super().blocked(row) or a.free < 0 or not a.permits(self.policy, ZERO)
        return self.db.execute("""SELECT 1 FROM blocks WHERE code NOT IN
            ('STALE_MARK','FUNDING_DEFICIT','LOSS_CAP','DRAWDOWN_CAP')""").fetchone()

    def authorize(self, o):
        b = self.band(o.instrument_id)
        if b is None:
            raise Veto("Unknown upper bound")
        price = o.limit if o.side == "BUY" else b.upper
        self.db.execute(
            "INSERT INTO holds VALUES(?,?,?,?,?)",
            (o.intent_id, text(price), b.lot, text(b.tick), text(self.exit_fee_price(o, b))),
        )
        a = self.balance()
        if self.reserve_amount(o, o.quantity) > a.free:
            raise Veto("Insufficient buying power")
        if not a.permits(self.policy, self.projected_loss(o, o.quantity, b)):
            raise Veto("Projected loss exceeds budget or risk unknown")

    def mark(self, symbol, candles):
        """Value at the latest visible usable minute. Never rematch a corrected bar."""
        rows = tuple(candles)
        with self.write():
            if self.state()["finalized"]:
                raise RuntimeError("Closed accounting session")
            for start in sorted(
                {c.start_at for c in self.market.visible_minutes(symbol, self.now, rows)},
                reverse=True,
            ):
                _, bar, quality, _ = self.market.evidence(symbol, start, self.now, rows)
                if quality == "VALID":
                    self.save_mark(symbol, bar.end_at, bar.revision, bar.close)
                    break
            a = self.verify()
            price, fresh = self.mark_for(symbol)
            self.stores.append(
                self.now,
                Mark(
                    kind="MARK", price=price, fresh=fresh, equity=a.equity, high_water=a.high_water
                ),
                h("valuation", symbol, self.now),
                instrument=symbol,
                phase=5,
            )
            return a

    def save_mark(self, symbol, end, revision, price):
        self.db.execute(
            """INSERT INTO valuations VALUES(?,?,?,?)
            ON CONFLICT(instrument) DO UPDATE SET bar_end=excluded.bar_end,
            price=excluded.price,revision=excluded.revision WHERE
            excluded.bar_end>bar_end OR
            (excluded.bar_end=bar_end AND excluded.revision>revision)""",
            (symbol, stamp(end), text(price), revision),
        )

    def before_trades(self):
        super().before_trades()
        for r in self.venue.db.execute("""SELECT * FROM closes JOIN evaluations
            USING(instrument,start) ORDER BY start,instrument"""):
            self.save_mark(
                r["instrument"],
                datetime.fromisoformat(r["start"]) + MIN,
                r["revision"],
                D(r["price"]),
            )

        self.verify()

    def emit_marks(self):
        with self.write():
            for r in self.venue.db.execute("SELECT * FROM evaluations ORDER BY cutoff,instrument"):
                symbol = r["instrument"]
                if self.db.execute(
                    "INSERT OR IGNORE INTO mark_log VALUES(?,?)", (symbol, r["start"])
                ).rowcount:
                    a = self.verify()
                    price, fresh = self.mark_for(symbol)
                    self.stores.append(
                        self.now,
                        Mark(
                            kind="MARK",
                            price=price,
                            fresh=fresh,
                            equity=a.equity,
                            high_water=a.high_water,
                        ),
                        h("slot", symbol, r["start"]),
                        instrument=symbol,
                        phase=5,
                    )

    def settle(self, *args, **kwargs):
        result = super().settle(*args, **kwargs)
        self.emit_marks()
        return result

    def finalize_fees(self):
        with self.write():
            r = self.state()
            if r["finalized"]:
                return False
            if (
                self.now < self.venue.close
                or self.db.execute("SELECT 1 FROM outbox WHERE reserved>0").fetchone()
                or self.venue.db.execute("SELECT 1 FROM deliveries WHERE acknowledged=0").fetchone()
                or self.venue.db.execute(
                    "SELECT 1 FROM interventions WHERE cursor IS NULL"
                ).fetchone()
            ):
                raise RuntimeError("Session has not drained")
            raw = D(r["fees"])
            with localcontext() as ctx:
                ctx.traps[Inexact] = False
                rounded = raw.quantize(D("0.01"), rounding=ROUND_HALF_UP)
            self.charge("ROUNDING", rounded - raw)
            self.db.execute("UPDATE account SET finalized=1")
        return True
