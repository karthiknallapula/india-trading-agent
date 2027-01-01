"""Seal the fictional session only after an independent reconciliation."""

from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

from .accounting import exact
from .events import (
    CAP_CONTROLS,
    QUALIFIERS,
    ExternalAction,
    Fill,
    Final,
    MissedExit,
    Posting,
    ResidualStress,
    UnresolvedBand,
    canonical,
    parse_line,
)
from .feed_recovery import HOLD
from .matching import short_stress
from .run import external_id, h
from .stores import stamp


@exact
def residual_stress(symbol, quantity, opening, mark, band, fraction):
    """Unbooked price loss to one adverse endpoint, on both reference bases."""
    adverse = from_mark = from_opening = None
    if mark is not None and band is not None and band.permits(mark):
        if quantity > 0:
            adverse = band.lower
            from_mark = quantity * (mark - adverse)
            from_opening = max(D(0), opening - quantity * adverse)
        else:
            adverse = max(band.upper, mark * (1 + fraction))
            from_mark = -quantity * (adverse - mark)
            from_opening = short_stress(-quantity, opening, band.upper, mark, fraction)
    return ResidualStress(
        instrument=symbol,
        quantity=quantity,
        opening_notional=opening,
        mark=mark,
        adverse_price=adverse,
        from_mark=from_mark,
        from_opening=from_opening,
    )


def external_actions(j):
    return tuple(
        ExternalAction(
            kind="RMS",
            instrument=r["instrument"],
            notice=datetime.fromisoformat(r["notice"]),
            price=D(r["price"]),
            survivor=r["survivor"],
            trade=r["trade"],
            quantity=r["quantity"],
            charge=(
                None if r["quantity"] is None else j.policy.rms_charge if r["quantity"] else D(0)
            ),
        )
        for r in j.venue.db.execute("SELECT * FROM interventions ORDER BY rowid")
    )


@exact
def verify(session, b, *, components=None):
    j = session.j
    inventory = {s: [] for s in session.symbols}
    cash = j.policy.opening
    fees = realized = posted = D(0)
    trades = {}
    interventions = {}
    rms_charges = []
    for line in j.stores.lines():
        r = parse_line(line)
        p = r.payload
        if isinstance(p, Posting):
            rms_charges.extend((r.trade, v) for name, v in p.costs if name == "RMS")
            posted += p.cash
            fees += sum(v for _, v in p.costs)
        if isinstance(p, Fill):
            if r.trade in trades or r.trade in interventions:
                raise ValueError("Duplicate economic fill")
            if r.intent is None:
                interventions[r.trade] = (
                    r.instrument,
                    p.quantity,
                    p.price,
                    r.order,
                    p.evidence,
                    stamp(r.effective_at),
                    stamp(r.evaluated_at),
                )
            else:
                trades[r.trade] = (r.intent, abs(p.quantity), p.price, p.evidence)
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
    receipts = {
        t: (i, n, D(price), evidence)
        for t, i, n, price, evidence in j.db.execute(
            "SELECT trade,intent,qty,price,evidence FROM receipts"
        )
    }
    deliveries = {
        t: (i, n, D(price), h("execution", t, i, n, price, start, evaluated))
        for t, i, n, price, start, evaluated in j.venue.db.execute(
            "SELECT trade,intent,qty,price,start,evaluated FROM deliveries"
        )
    }
    if trades != receipts or trades != deliveries:
        raise ValueError("Trade mismatch")
    external = {}
    for row in j.venue.db.execute("SELECT rowid,* FROM interventions WHERE cursor IS NOT NULL"):
        tid = external_id(j.stores.experiment, row["rowid"])
        if row["trade"] != tid:
            raise ValueError("Intervention identity mismatch")
        n = row["quantity"]
        if n:
            price = D(row["price"])
            external[tid] = (
                row["instrument"],
                n,
                price,
                h("rms", tid),
                h("rms-fill", tid, n, price),
                row["notice"],
                row["final_at"],
            )
    if external != interventions:
        raise ValueError("Intervention mismatch")
    charge = j.policy.rms_charge
    expected_charges = [] if charge is None else [(tid, charge) for tid in interventions]
    if rms_charges != expected_charges:
        raise ValueError("RMS charge mismatch")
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
            item = residual_stress(
                symbol,
                n,
                abs(sum(q * p for q, p in lots)),
                mark if fresh else None,
                j.market.band(symbol, band_at, j.now),
                session.scenario.stress_fraction,
            )
            if components is not None:
                components.append(item)
            stress = None if stress is None or item.from_mark is None else stress + item.from_mark
    if marked is not None and marked != b.equity:
        raise ValueError("Marked equity mismatch")
    return exposure, stress, len(trades) + len(interventions)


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


def run_identity(session):
    """Bind the frozen input and ordered external instructions at sealing only."""
    j = session.j
    # Include zero-quantity and pending instructions. Execution outcomes are
    # reconciled separately. A checkpoint restart is not a market action.
    actions = tuple(
        tuple(row)
        for row in j.venue.db.execute(
            "SELECT instrument,notice,price,survivor FROM interventions ORDER BY rowid"
        )
    )
    actions_digest = h("actions", actions)
    manifest = session.feed.digest
    market_digest = h("market", session.scenario.market)
    run_id = h("run", j.stores.experiment, manifest, market_digest, actions_digest)
    return dict(
        manifest=manifest, market_digest=market_digest, actions_digest=actions_digest, run_id=run_id
    )


def session_bars(session):
    """Portable projection of the frozen input, independent of venue evaluations."""
    return canonical(
        [
            dict(
                instrument=c.instrument_id,
                start=c.start_at,
                end=c.end_at,
                available=c.available_at,
                revision=c.revision,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
                complete=c.is_complete,
                quality=c.quality_flags,
            )
            for c in sorted(
                session.candles, key=lambda c: (c.start_at, c.instrument_id, c.revision)
            )
        ]
    )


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
    fee_safe = {*CAP_CONTROLS, "SCANNER_FAILURE", HOLD}
    if not issues and blocks <= fee_safe:
        j.finalize_fees()
        # The final fee adjustment can itself cross a cap or cause a deficit.
        blocks = read_blocks()
    if blocks - fee_safe:
        issues.append("blocked")
    controls = tuple(code for code in CAP_CONTROLS if code in blocks)
    if HOLD in blocks:
        issues.append(HOLD)
    if "SCANNER_FAILURE" in blocks:
        issues.append("SCANNER_FAILURE")
    b = j.balance()
    components = []
    exposure, stress, count = verify(session, b, components=components)
    if not b.fresh or b.equity is None:
        issues.append("unpriced")
    incidents = [
        r[0]
        for r in j.db.execute("SELECT DISTINCT kind FROM observed WHERE kind!='SLOT' ORDER BY kind")
    ]
    actions = external_actions(j)
    unresolved_bands = []
    missed = []
    for row in j.venue.db.execute(
        "SELECT instrument,start,quality FROM evaluations "
        "WHERE qualified=1 ORDER BY start,instrument"
    ):
        fields = dict(
            instrument=row["instrument"],
            start=datetime.fromisoformat(row["start"]),
            quality=row["quality"],
        )
        if row["quality"] == "UNRESOLVED_BAND":
            unresolved_bands.append(UnresolvedBand(**fields))
        else:
            missed.append(MissedExit(**fields))
    flags = set()
    if unresolved_bands:
        flags.add("QUALIFIED_UNRESOLVED_BAND")
    if actions:
        flags.add("QUALIFIED_RMS")
    if missed:
        flags.add("QUALIFIED_EXIT_DATA")
    qualifiers = tuple(q for q in QUALIFIERS if q in flags)
    result = qualifiers[-1] if qualifiers else "COMPLETE"
    if issues or exposure:
        result = "INCOMPLETE_CRITICAL"
    identity = run_identity(session)
    valuation = "CURRENT_MARK" if b.fresh else "LAST_VALID_CLOSE"
    if b.equity is None:
        valuation = "NONE"
    fees = "FINAL" if b.finalized else "PROVISIONAL"
    report = dict(
        **identity,
        bars_digest=sha256(session_bars(session)).hexdigest(),
        case=session.scenario.case,
        result=result,
        open=exposure,
        stress=stress,
        trades=count,
        valuation_basis=valuation,
        fee_status=fees,
        balance=dict(asdict(b), stress_basis="LIVE_ORDER_RISK_WITH_FEES"),
        stress_basis="MARK_TO_ADVERSE_PRICE",
        stress_components=[item.model_dump() for item in components],
        qualifiers=list(qualifiers),
        external_actions=[action.model_dump() for action in actions],
        issues=issues,
        incidents=incidents,
        episodes=[dict(r) for r in j.db.execute("SELECT * FROM episodes ORDER BY id")],
        slots=j.venue.db.execute("SELECT count(*) FROM evaluations").fetchone()[0],
    )
    if session.scenario.interruption is not None:
        report["feed_events"] = [
            dict(at=at, reason=reason)
            for at, reason in j.db.execute(
                "SELECT at,reason FROM control_log WHERE symbol='RUN' "
                "AND reason GLOB 'FEED_*' ORDER BY id"
            )
        ]
    if interrupted:
        report["interrupted_at"] = attempted
        report["completed_through"] = stamp(session.done) if session.done else None
        report["reserved"] = dict(
            j.db.execute("SELECT intent,reserved FROM outbox WHERE reserved>0 ORDER BY intent")
        )
    if controls:
        report["controls"] = list(controls)
    if unresolved_bands:
        report["unresolved_bands"] = [slot.model_dump() for slot in unresolved_bands]
    if missed:
        report["missed_exits"] = [slot.model_dump() for slot in missed]
    encoded = canonical(report)
    evidence = (sha256(encoded).hexdigest(),)
    with j.write():
        j.stores.append(
            j.now,
            Final(
                kind="FINAL",
                **identity,
                result=result,
                valuation_basis=valuation,
                fee_status=fees,
                qualifiers=qualifiers,
                external_actions=actions,
                stress_basis=report["stress_basis"],
                stress_components=tuple(components),
                controls=controls,
                unresolved_bands=tuple(unresolved_bands),
                missed_exits=tuple(missed),
                unresolved=sum(map(abs, exposure.values())),
                evidence=evidence,
                stress=stress,
            ),
            h("final", identity["run_id"], evidence),
            phase=5,
        )
        j.db.execute("UPDATE driver SET busy=0,final=1,report=?", (encoded,))
    return report
