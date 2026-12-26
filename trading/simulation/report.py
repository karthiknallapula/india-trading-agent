"""Seal the fictional session only after an independent reconciliation."""

from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

from .accounting import exact
from .events import CAP_CONTROLS, Fill, Final, MissedExit, Posting, canonical, parse_line
from .matching import short_stress
from .run import h
from .stores import stamp


@exact
def verify(session, b):
    j = session.j
    inventory = {s: [] for s in session.symbols}
    cash = j.policy.opening
    fees = realized = posted = D(0)
    trades = {}
    for line in j.stores.lines():
        r = parse_line(line)
        p = r.payload
        if isinstance(p, Posting):
            posted += p.cash
            fees += sum(v for _, v in p.costs)
        if isinstance(p, Fill):
            if r.trade in trades:
                raise ValueError("Duplicate economic fill")
            trades[r.trade] = (r.intent, abs(p.quantity), p.price)
            q = p.quantity
            cash -= q * p.price
            lots = inventory[r.instrument]
            while q and lots and lots[0][0] * q < 0:
                qty, price = lots[0]
                take = min(abs(qty), abs(q)) * (1 if qty > 0 else -1)
                realized += take * (p.price - price)
                q += take
                if take == qty:
                    lots.pop(0)
                else:
                    lots[0] = (qty - take, price)
            if q:
                lots.append((q, p.price))
    for db, table in ((j.db, "receipts"), (j.venue.db, "deliveries")):
        actual = {
            t: (i, n, D(price))
            for t, i, n, price in db.execute(f"SELECT trade,intent,qty,price FROM {table}")
        }
        if trades != actual:
            raise ValueError("Trade mismatch")
    if (
        cash - fees != b.cash
        or posted + j.policy.opening != b.cash
        or fees != b.fees + b.fixed
        or realized != b.realized
    ):
        raise ValueError("Balance mismatch")
    exposure = {}
    marked = b.cash
    stress = D(0)
    # Recovery may seal a partial run before the closing band takes effect.
    band_at = min(j.now, session.session.close_at - timedelta(microseconds=1))
    for symbol, lots in inventory.items():
        n = sum(q for q, _ in lots)
        if n != j.position(symbol) or lots != [(lot.quantity, lot.price) for lot in j.lots(symbol)]:
            raise ValueError("Inventory mismatch")
        if n:
            exposure[symbol] = n
            mark, fresh = j.mark_for(symbol)
            marked = None if marked is None or not fresh else marked + n * mark
            if stress is None:
                continue
            band = j.market.band(symbol, band_at, j.now)
            if not fresh or band is None:
                stress = None
            elif n > 0:
                # An inconsistent mark cannot establish downside to the lower band.
                stress = stress + n * (mark - band.lower) if band.permits(mark) else None
            else:
                stress += short_stress(
                    -n,
                    -sum(q * p for q, p in lots),
                    band.upper,
                    mark,
                    session.scenario.stress_fraction,
                )
    if marked is not None and marked != b.equity:
        raise ValueError("Marked equity mismatch")
    return exposure, stress, len(trades)


def verify_schedule(session):
    """Require complete venue evidence before finalizing fees or sealing the run."""
    db = session.j.venue.db
    expected = {
        (symbol, stamp(start), stamp(cutoff))
        for cutoff, start in session.cutoffs.items()
        for symbol in session.symbols
    }
    evaluations = list(db.execute("SELECT instrument,start,cutoff FROM evaluations"))
    slots = list(db.execute("SELECT instrument,start FROM slots"))
    if (
        len(evaluations) != len(expected)
        or set(map(tuple, evaluations)) != expected
        or len(slots) != len(expected)
        or set(map(tuple, slots)) != {(symbol, start) for symbol, start, _ in expected}
    ):
        raise ValueError("Venue schedule mismatch")


def finalize(session, *, interrupted=False):
    j = session.j
    busy, sealed, attempted = j.db.execute("SELECT busy,final,attempted FROM driver").fetchone()
    if sealed or busy != int(interrupted) or (not interrupted and session.done != session.end):
        raise ValueError("Expected unsealed drain boundary")
    if not interrupted:
        verify_schedule(session)
    j.deliver()
    j.reconcile()
    issues = ["interrupted_pass"] if interrupted else []
    for db, name, query in (
        (j.db, "pending", "SELECT 1 FROM activations"),
        (
            j.db,
            "reservation",
            "SELECT 1 FROM outbox WHERE reserved>0 "
            "OR status IN ('READY','SEND_STARTED','ACCEPTED')",
        ),
        (j.venue.db, "open_order", "SELECT 1 FROM orders WHERE sealed=0 OR ack_pending=1"),
        (j.venue.db, "unreported", "SELECT 1 FROM deliveries WHERE acknowledged=0"),
        (j.venue.db, "intervention", "SELECT 1 FROM interventions WHERE cursor IS NULL"),
    ):
        if db.execute(query).fetchone():
            issues.append(name)

    # Caps halt entries for the session, but do not prevent reconciliation.
    def read_blocks():
        return {r[0] for r in j.db.execute("SELECT code FROM blocks")}

    blocks = read_blocks()
    fee_safe = {*CAP_CONTROLS, "SCANNER_FAILURE"}
    if not issues and blocks <= fee_safe:
        j.finalize_fees()
        # The final fee adjustment can itself cross a cap or cause a deficit.
        blocks = read_blocks()
    if blocks - fee_safe:
        issues.append("blocked")
    controls = tuple(code for code in CAP_CONTROLS if code in blocks)
    if "SCANNER_FAILURE" in blocks:
        issues.append("SCANNER_FAILURE")
    b = j.balance()
    exposure, stress, count = verify(session, b)
    if not b.fresh or b.equity is None:
        issues.append("unpriced")
    incidents = [
        r[0]
        for r in j.db.execute("SELECT DISTINCT kind FROM observed WHERE kind!='SLOT' ORDER BY kind")
    ]
    result = "COMPLETE"
    if "QUALIFIED_UNRESOLVED_BAND" in incidents:
        result = "QUALIFIED_UNRESOLVED_BAND"
    missed = tuple(
        MissedExit(
            instrument=r["instrument"],
            start=datetime.fromisoformat(r["start"]),
            quality=r["quality"],
        )
        for r in j.venue.db.execute(
            """SELECT instrument,start,quality FROM evaluations
            WHERE qualified=1 AND quality!='UNRESOLVED_BAND' ORDER BY start,instrument"""
        )
    )
    if missed:
        result = "QUALIFIED_EXIT_DATA"
    if issues or exposure:
        result = "INCOMPLETE_CRITICAL"
    report = dict(
        case=session.scenario.case,
        result=result,
        open=exposure,
        stress=stress,
        trades=count,
        balance=asdict(b),
        issues=issues,
        incidents=incidents,
        episodes=[dict(r) for r in j.db.execute("SELECT * FROM episodes ORDER BY id")],
        slots=j.venue.db.execute("SELECT count(*) FROM evaluations").fetchone()[0],
    )
    if interrupted:
        report["interrupted_at"] = attempted
        report["completed_through"] = stamp(session.done) if session.done else None
        report["reserved"] = dict(
            j.db.execute("SELECT intent,reserved FROM outbox WHERE reserved>0 ORDER BY intent")
        )
    if controls:
        report["controls"] = list(controls)
    if missed:
        report["missed_exits"] = [slot.model_dump() for slot in missed]
    encoded = canonical(report)
    with j.write():
        j.stores.append(
            j.now,
            Final(
                kind="FINAL",
                result=result,
                controls=controls,
                missed_exits=missed,
                unresolved=sum(map(abs, exposure.values())),
                evidence=(sha256(encoded).hexdigest(),),
                stress=stress,
            ),
            h("final", j.stores.experiment),
            phase=5,
        )
        j.db.execute("UPDATE driver SET busy=0,final=1,report=?", (encoded,))
    return report
