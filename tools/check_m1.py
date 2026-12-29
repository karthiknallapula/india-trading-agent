"""Read-only cross-check of two trusted local Sprint 3.6 acceptance exports."""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict, deque
from contextlib import closing
from datetime import datetime, timedelta
from fractions import Fraction
from hashlib import sha256
from pathlib import Path


def check(ok, label):
    if not ok:
        raise ValueError(label)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def stamp(value):
    """Convert an event timestamp to the canonical SQLite representation."""
    return datetime.fromisoformat(value).isoformat(timespec="microseconds")


def evidence_digest(tag, *fields):
    """Hash fields already in the replay wire representation."""
    raw = json.dumps(["replay-v1", "sim-v2." + tag, ["sequence", fields]], separators=(",", ":"))
    return sha256(raw.encode("ascii")).hexdigest()


def store_binding(raw):
    """Rebuild the session, guard, ledger, exchange and journal identity chain."""
    _, spec, market, policy, limits = json.loads(raw)[2][1]
    clock = dict(spec[1])["clock"]
    session = dict(market[1])["session"]
    start = dict(session[1])["open_at"]
    binding = sha256(raw.encode("ascii")).hexdigest()
    binding = evidence_digest("guard-v2", binding, limits)
    binding = evidence_digest("account-v3", binding, policy)
    binding = evidence_digest("matched-v1", binding, market)
    return evidence_digest("binding", binding, clock, start)


def session_reference(audit, manifest, commit):
    """Pin every session parameter except the separately checked revision and input."""
    raw = audit.get("session_payload")
    check(isinstance(raw, str), "missing session payload")
    check(audit["spec"]["strategy"]["source_commit"] == commit, "strategy source")
    normalized = raw
    for value, label in ((manifest, "manifest"), (commit, "commit")):
        token = json.dumps(value)
        check(normalized.count(token) == 1, label)
        normalized = normalized.replace(token, json.dumps(label))
    spec = audit["spec"]
    projected = {**spec, "strategy": {**spec["strategy"], "source_commit": "commit"}}
    data = json.dumps([normalized, projected], sort_keys=True, separators=(",", ":"))
    return sha256(data.encode("ascii")).hexdigest()


def store_reference(db):
    """Hash deterministic logical rows, independent of SQLite page layout and row order."""
    h = sha256()
    # Pair and session metadata are checked separately. Raw research decisions
    # carry revision-specific IDs and are outside the execution audit.
    tables = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('meta','research') "
        "AND name NOT GLOB 'sqlite_*' ORDER BY name"
    )
    for (table,) in tables:
        check(table.isidentifier(), "table name")
        rows = db.execute(f'SELECT * FROM "{table}"')
        columns = [field[0] for field in rows.description]
        h.update(json.dumps([table, columns], separators=(",", ":")).encode() + b"\n")
        for line in sorted(
            json.dumps(row, default=lambda blob: {"blob": blob.hex()}, separators=(",", ":"))
            for row in rows
        ):
            h.update(line.encode() + b"\n")
    return h.hexdigest()


def parameters(audit):
    """The paired schedule ID selects a versioned synthetic rate card."""
    _, _, market, policy, _ = json.loads(audit["session_payload"])[2][1]
    policy = dict(policy[1])
    session = dict(dict(market[1])["session"][1])
    day = session["trade_date"][1]
    known = session["open_at"][1]
    schedules = [dict(x[1]) for x in policy["schedules"][1]]
    selected = [
        r["scenario"]
        for r in schedules
        if r["start"][1] <= day < r["end"][1] and r["known"][1] <= known
    ]
    check(len(selected) == 1 and selected[0] in ("A", "B", "OFF"), "fee schedule")
    rms = policy.get("rms_charge")
    return selected[0], rms[1] if rms is not None else None, Fraction(policy["opening"][1])


def verify_shock(audit, case):
    _, spec, market, _, _ = json.loads(audit["session_payload"])[2][1]
    profile = ["map", [row for row in market[1] if row[0] not in ("bands", "session")]]
    shock = audit["stress_fraction"]
    check(
        Fraction(shock) >= 0
        and evidence_digest("venue", "integration-v1", case, ["decimal", shock], profile)
        == dict(spec[1])["venue_profile"],
        "stress profile",
    )


def charge(value, buy, schedule):
    if not value or schedule == "OFF":
        return Fraction(0)
    brokerage = min(20, max(5, value / 1000))
    taxable = brokerage + value * Fraction(317 if schedule == "B" else 327, 10_000_000)
    return taxable * Fraction(118, 100) + value * Fraction(3 if buy else 25, 100000)


def order_fees(turnovers, schedule, extra=0, finalized=True):
    """Synthetic A/B schedules. Accumulate per order and round once at day end."""
    total = sum(charge(value, buy, schedule) for (_, buy), value in turnovers.items())
    total += extra
    if not finalized:
        return total
    return Fraction(int(total * 100 + Fraction(1, 2)), 100)


def check_identity(pinned, audit, report, event):
    """Derive the expected action plan independently of the supplied script label."""
    market = json.loads(audit["session_payload"])[2][1][2]
    actions = []
    if plan := pinned.get("intervention"):
        session = dict(market[1])["session"]
        opened = datetime.fromisoformat(dict(session[1])["open_at"][1])
        notice = (opened + timedelta(seconds=plan["seconds"])).isoformat(timespec="microseconds")
        actions.append((plan["instrument"], notice, plan["price"], None))

    encoded = ["sequence", [["sequence", row] for row in actions]]
    actions_digest = evidence_digest("actions", encoded)
    market_digest = evidence_digest("market", market)
    experiment = audit["experiment"]
    manifest = audit["manifest"]
    run_id = evidence_digest("run", experiment, manifest, market_digest, actions_digest)
    final = event["payload"]
    for key, value in (
        ("manifest", manifest),
        ("market_digest", market_digest),
        ("actions_digest", actions_digest),
        ("run_id", run_id),
    ):
        check(report.get(key) == final.get(key) == value, f"sealed {key}")
    evidence = [audit["hashes"]["report.json"]]
    cause = evidence_digest("final", run_id, ["sequence", evidence])
    source = evidence_digest("source", cause, "FINAL", None, None, None, None, None)
    check(
        event["kind"] == final["kind"] == "FINAL"
        and final["evidence"] == evidence
        and event["cause"] == cause
        and event["source_key"] == source
        and event["occurrence"] == 0
        and event["id"] == evidence_digest("event", experiment, "FINAL", cause, source, 0),
        "final identity",
    )
    return actions


def check_stress(audit, report, final, marks, inventory, sealed):
    """Reprice the acceptance book with fractions and the last in-session band."""
    for key in ("stress", "stress_basis", "stress_components"):
        check(report[key] == final[key], "sealed stress")
    check(report["stress_basis"] == "MARK_TO_ADVERSE_PRICE", "stress basis")
    balance = report["balance"]
    check(balance["stress_basis"] == "LIVE_ORDER_RISK_WITH_FEES", "balance basis")
    # Paired fixtures drain with no pending orders. A stale or unbounded
    # residual cannot contribute a numeric live-order estimate.
    if not report["open"]:
        check(balance["stress"] == "0", "flat live stress")
    elif not balance.get("fresh", True):
        check(balance["stress"] is None, "stale live stress")
    market = dict(json.loads(audit["session_payload"])[2][1][2][1])
    close = dict(market["session"][1])["close_at"][1]
    bands = [dict(b[1]) for b in market["bands"][1]]
    if any(not active_band(bands, s, sealed) for s in report["open"]):
        check(balance["stress"] is None, "unbounded live stress")
    elif report["open"] and balance["fresh"]:
        # No approved paired script seals with bounded residual risk.
        raise ValueError("unsupported bounded live stress")
    components = report["stress_components"]
    check(len(components) == len(report["open"]), "stress count")
    check({c["instrument"]: c["quantity"] for c in components} == report["open"], "stress book")
    total = Fraction(0)
    unknown = False
    for item in components:
        symbol, n = item["instrument"], item["quantity"]
        active = [
            b
            for b in bands
            if b["instrument"] == symbol
            and b["effective"][1] < close <= b["until"][1]
            and b["published"][1] <= close
        ]
        check(len(active) <= 1, "ambiguous closing band")
        mark = marks.get(symbol)
        opening = abs(inventory[symbol])
        check(Fraction(item["opening_notional"]) == opening, "stress opening")
        check(
            item["mark"] is None
            if mark is None
            else item["mark"] is not None and Fraction(item["mark"]) == mark,
            "stress mark",
        )
        if not active or mark is None:
            check(
                all(item[k] is None for k in ("adverse_price", "from_mark", "from_opening")),
                "unknown stress",
            )
            unknown = True
            continue
        band = active[0]
        low, high = Fraction(band["lower"][1]), Fraction(band["upper"][1])
        check(low <= mark <= high and mark % Fraction(band["tick"][1]) == 0, "invalid mark")
        adverse = low if n > 0 else max(high, mark * (1 + Fraction(audit["stress_fraction"])))
        current = n * (mark - adverse)
        original = max(0, (opening if n > 0 else -opening) - n * adverse)
        check(
            all(item[k] is not None for k in ("adverse_price", "from_opening", "from_mark"))
            and Fraction(item["adverse_price"]) == adverse
            and Fraction(item["from_opening"]) == original
            and Fraction(item["from_mark"]) == current,
            "residual stress",
        )
        total += current
    check(
        report["stress"] is None
        if unknown
        else report["stress"] is not None and Fraction(report["stress"]) == total,
        "stress total",
    )


def check_qualifiers(db, report, final, external, rms):
    slots = {"unresolved_bands": [], "missed_exits": []}
    for symbol, start, quality in db.execute(
        "SELECT instrument,start,quality FROM evaluations "
        "WHERE qualified=1 ORDER BY start,instrument"
    ):
        name = "unresolved_bands" if quality == "UNRESOLVED_BAND" else "missed_exits"
        slots[name].append(
            dict(
                schema_version=1,
                instrument=symbol,
                start=start.replace("+00:00", "Z"),
                quality=quality,
            )
        )
    for key, rows in slots.items():
        check(report.get(key, []) == final.get(key, []) == rows, f"sealed {key}")
    actions = [
        dict(
            schema_version=1,
            kind="RMS",
            instrument=symbol,
            trade=trade,
            quantity=q,
            price=str(price),
            notice=notice.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            survivor=None,
            charge=rms,
        )
        for trade, (symbol, q, price, notice, _) in external.items()
    ]
    check(report["external_actions"] == final["external_actions"] == actions, "external actions")
    qualities = {r[0] for r in db.execute("SELECT quality FROM evaluations WHERE qualified=1")}
    flags = []
    if actions:
        flags.append("QUALIFIED_RMS")
    if "UNRESOLVED_BAND" in qualities:
        flags.append("QUALIFIED_UNRESOLVED_BAND")
    if qualities - {"UNRESOLVED_BAND"}:
        flags.append("QUALIFIED_EXIT_DATA")
    check(report["qualifiers"] == final["qualifiers"] == flags, "qualifiers")
    result = "INCOMPLETE_CRITICAL" if report["open"] else flags[-1] if flags else "COMPLETE"
    check(report["result"] == result, "qualification result")


def check_execution(event, order, filled, band, row, offset):
    """Reconstruct a strategy fill from its accepted order and the pinned market."""
    check(
        order is not None
        and order["intent"] == event["intent"]
        and order["instrument"] == event["instrument"],
        "fill without matching order",
    )
    terms, fill = order["payload"], event["payload"]
    quantity = fill["quantity"]
    check(type(quantity) is int and quantity and quantity % band["lot"] == 0, "fill quantity")
    buy = quantity > 0
    check(terms["side"] == ("BUY" if buy else "SELL"), "fill side")
    check(band["trading"] is True, "fill while trading disabled")
    check(band["buy_locked" if buy else "sell_locked"] is False, "fill on locked side")
    key = event["order"]
    filled[key] += abs(quantity)
    check(
        type(fill["cumulative"]) is int
        and type(terms["quantity"]) is int
        and filled[key] == fill["cumulative"] <= terms["quantity"],
        "fill cumulative",
    )
    limit, price = Fraction(terms["limit"]), Fraction(fill["price"])
    low, high, opening = (Fraction(row[k]) for k in ("low", "high", "open"))
    delta = Fraction(band["tick"][1]) * offset
    if buy:
        check(price <= limit, "fill above limit")
        check(low < limit, "buy limit only touched")
        expected = min(high, limit, opening + delta)
    else:
        check(price >= limit, "fill below limit")
        check(high > limit, "sell limit only touched")
        expected = max(low, limit, opening - delta)
    check(price == expected, "execution price")


def terminal_times(events):
    """Index the earliest terminal report, including rejections without venue IDs."""
    stops = {}
    for event in events:
        if event["kind"] != "ORDER" or event["payload"]["status"] not in (
            "CANCELLED",
            "EXPIRED",
            "REJECTED",
        ):
            continue
        at = datetime.fromisoformat(event["at"])
        for field in ("order", "intent"):
            if event[field] is not None:
                key = field, event[field]
                stops[key] = min(at, stops.get(key, at))
    return stops


def check_eligibility(event, order, start, stops, valid, delay):
    # Starts are already on the session grid. A mid-minute acceptance
    # cannot use that minute's open. Delivery can lag evaluation.
    working = datetime.fromisoformat(order["at"]) + delay
    check(start >= working, "fill before working")
    evaluated = datetime.fromisoformat(event["evaluated_at"])
    for field in ("order", "intent"):
        terminal = stops.get((field, event[field]))
        check(terminal is None or evaluated <= terminal, "fill after terminal order")
    terms = order["payload"]
    if terms["trigger"] is None:
        return
    trigger = Fraction(terms["trigger"])
    buy = terms["side"] == "BUY"
    for t, bar, tick in valid:
        if working <= t < start and not trigger % tick:
            reached = Fraction(bar["high"]) >= trigger if buy else Fraction(bar["low"]) <= trigger
            if reached:
                return
    raise ValueError("fill before trigger")


def check_seal(audit, event):
    """Derive the end of the drain from the pinned session and clock."""
    payload = json.loads(audit["session_payload"])[2][1]
    spec, market = dict(payload[1][1]), dict(payload[2][1])
    clock = dict(spec["clock"][1])
    close = datetime.fromisoformat(dict(market["session"][1])["close_at"][1])
    drain = clock["allowance_us"] + clock["max_delivery_us"] + spec["reconcile_timeout_us"]
    sealed = close + timedelta(microseconds=drain)
    check(event["kind"] == "FINAL" and datetime.fromisoformat(event["at"]) == sealed, "seal time")
    return sealed


def required_slot(order, working, cancel, valid, bands):
    """First crossed minute, assuming the paired fixture has ample capacity."""
    p = order["payload"]
    buy = p["side"] == "BUY"
    limit = Fraction(p["limit"])
    trigger = None if p["trigger"] is None else Fraction(p["trigger"])
    for start, bar, tick in sorted(valid, key=lambda item: item[0]):
        if start < working or start + timedelta(minutes=1) > cancel or limit % tick:
            continue
        high, low = Fraction(bar["high"]), Fraction(bar["low"])
        if trigger is not None:
            reached = high >= trigger if buy else low <= trigger
            if not trigger % tick and reached:
                trigger = None
            continue
        band = active_band(bands, order["instrument"], start)
        locked = band["buy_locked" if buy else "sell_locked"]
        crossed = low < limit if buy else high > limit
        if crossed and not locked:
            return start
    return None


def check_required_fills(folder, orders, valid, bands, delay, budgets, actual):
    """Use the venue fence, not the later journal notification, as the cutoff."""
    uri = (folder / "venue.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        windows = {
            intent: (datetime.fromisoformat(working), datetime.fromisoformat(cancel))
            for intent, working, cancel in db.execute("SELECT intent,working,cancel_at FROM orders")
        }
    check(
        len(orders) == len(windows) and {o["intent"] for o in orders.values()} == windows.keys(),
        "venue order coverage",
    )
    for intent, start in actual:
        working, cancel = windows[intent]
        check(working <= start and start + timedelta(minutes=1) <= cancel, "venue fill window")
    expected = {}
    demand = Counter()
    for order in orders.values():
        intent, symbol = order["intent"], order["instrument"]
        working, cancel = windows[intent]
        check(working == datetime.fromisoformat(order["at"]) + delay, "venue working time")
        start = required_slot(order, working, cancel, valid[symbol], bands)
        if start is None:
            continue
        qty = order["payload"]["quantity"]
        expected[intent, start] = qty
        demand[symbol, start] += qty
        # No approved case needs priority allocation or a partial fill.
        check(demand[symbol, start] <= budgets[symbol, start], "unsupported binding budget")
    check(actual == expected, "missed fill or incorrect fill quantity")


def check_bars(folder, audit, report, events, *, missing_slots=(), actions=()):
    """Rebuild the paired one-minute grid from the pinned session, not venue slots."""
    path = folder / "bars.json"
    check(
        path.is_file()
        and digest(path) == audit["hashes"].get("bars.json") == report.get("bars_digest"),
        "sealed bars",
    )
    market = dict(json.loads(audit["session_payload"])[2][1][2][1])
    session = dict(market["session"][1])
    start = datetime.fromisoformat(session["open_at"][1])
    bands = [dict(b[1]) for b in market["bands"][1]]
    symbols = {b["instrument"] for b in bands}
    minute = timedelta(minutes=1)
    expected = set()
    for segment in session["segments"][1]:
        segment = dict(segment[1])
        if segment["kind"] == "CONTINUOUS":
            opened = datetime.fromisoformat(segment["open_at"][1])
            closed = datetime.fromisoformat(segment["close_at"][1])
            expected.update(
                (s, opened + i * minute)
                for s in symbols
                for i in range((closed - opened) // minute)
            )
    check(expected, "empty session grid")
    bars = {}
    tick_sizes = {b["instrument"]: Fraction(b["tick"][1]) for b in bands}
    for row in json.loads(path.read_bytes()):
        key = row["instrument"], datetime.fromisoformat(row["start"])
        check(
            key in expected
            and key not in bars
            and row["complete"]
            and not row["quality"]
            and row["volume"] > 0
            and datetime.fromisoformat(row["end"]) == key[1] + minute,
            "bar grid",
        )
        lo, op, cl, hi = (Fraction(row[k]) for k in ("low", "open", "close", "high"))
        check(0 < lo <= min(op, cl) <= max(op, cl) <= hi, "bar range")
        check(all(v % tick_sizes[key[0]] == 0 for v in (lo, op, cl, hi)), "off-tick bar")
        bars[key] = row
    missing = {(symbol, start + offset * minute) for symbol, offset in missing_slots}
    check(missing <= expected, "missing slots outside schedule")
    check(bars.keys() == expected - missing, "bar coverage")
    spec = dict(json.loads(audit["session_payload"])[2][1][1][1])
    clock = dict(spec["clock"][1])
    lag = timedelta(microseconds=clock["lag_us"])
    delay = timedelta(microseconds=clock["order_us"])
    last = {}

    slots = set()
    marked = set()
    qualified = set()
    orders = {}
    intents = {}
    filled = Counter()
    stops = terminal_times(events)
    valid = defaultdict(list)
    used = {}
    executed = Counter()
    check(market["first_starts"] == ["sequence", []], "unsupported first_starts")
    actual = {}
    budgets = {}
    participation = Fraction(market["participation"][1])
    offset = market["offset_ticks"]
    check(type(offset) is int and offset >= 0, "execution offset")
    for e in events:
        p = e["payload"]
        s = e["instrument"]
        if e["kind"] == "INTENT":
            check(e["intent"] not in intents, "duplicate intent")
            intents[e["intent"]] = e
        elif e["kind"] == "ORDER" and p["status"] == "ACCEPTED":
            check(e["order"] and e["order"] not in orders, "duplicate accepted order")
            orders[e["order"]] = e
        elif e["kind"] == "SLOT":
            t = datetime.fromisoformat(p["start"])
            key = s, t
            check(key in expected and key not in slots, "slot key")
            slots.add(key)
            row = bars.get(key)
            cutoff = t + minute + lag
            check(
                datetime.fromisoformat(p["cutoff"]) == cutoff
                and p["revision"] == (row["revision"] if row else None)
                and (not row or row["available"] == p["cutoff"]),
                "slot bar",
            )
            band = active_band(bands, s, t)
            quality = "UNRESOLVED_BAND" if not band else "MISSING" if not row else "VALID"
            check(p["quality"] == quality, "slot quality")
            used[key] = p["used"]
            check(type(used[key]) is int and used[key] >= 0, "slot usage")
            if quality != "VALID":
                check(used[key] == 0, "invalid slot usage")
                qualified.add((s, stamp(p["start"])))
            else:
                lot = band["lot"]
                budget = (row["volume"] * participation // lot) * lot
                budgets[key] = budget
                check(used[key] <= budget, "slot budget")
                if band["trading"]:
                    valid[s].append((t, row, Fraction(band["tick"][1])))
                last[s] = (t + minute, Fraction(row["close"]))
        elif e["kind"] == "MARK":
            at = datetime.fromisoformat(e["at"])
            key = s, at - minute - lag
            end, price = last.get(s, (None, None))
            fresh = end is not None and timedelta() <= at - end <= timedelta(seconds=120)
            check(
                key in slots
                and key not in marked
                and p["fresh"] is fresh
                and (
                    p["price"] is None
                    if price is None
                    else p["price"] is not None and Fraction(p["price"]) == price
                ),
                "mark differs from close",
            )
            marked.add(key)
        elif e["kind"] == "FILL":
            price = Fraction(p["price"])
            if e["intent"] is None:
                check(
                    any(
                        s == symbol and price == Fraction(value) for symbol, _, value, _ in actions
                    ),
                    "RMS price",
                )
                continue
            t = datetime.fromisoformat(e["effective_at"]) - minute
            check((s, t) in bars, "fill slot")
            row = bars[s, t]
            check(Fraction(row["low"]) <= price <= Fraction(row["high"]), "fill outside bar")
            band = active_band(bands, s, t)
            check(
                band
                and Fraction(band["lower"][1]) <= price <= Fraction(band["upper"][1])
                and not price % Fraction(band["tick"][1]),
                "fill band or tick",
            )
            check_execution(e, orders.get(e["order"]), filled, band, row, offset)
            check(e["evaluated_at"] == row["available"], "fill evaluation")
            check_eligibility(e, orders[e["order"]], t, stops, valid[s], delay)
            check((e["intent"], t) not in actual, "duplicate slot fill")
            actual[e["intent"], t] = abs(p["quantity"])
            executed[s, t] += abs(p["quantity"])
    for order in orders.values():
        intent = intents.get(order["intent"])
        check(
            intent is not None
            and intent["instrument"] == order["instrument"]
            and datetime.fromisoformat(intent["at"]) <= datetime.fromisoformat(order["at"])
            and all(
                intent["payload"][k] == order["payload"][k]
                for k in ("trigger", "limit", "quantity", "side", "reference")
            ),
            "accepted order differs from intent",
        )
    check(all(executed[key] == n for key, n in used.items()), "slot usage")
    check(slots == marked == expected, "mark or slot coverage")
    check_required_fills(folder, orders, valid, bands, delay, budgets, actual)
    return qualified, bars


def active_band(bands, symbol, t):
    active = [
        b
        for b in bands
        if b["instrument"] == symbol
        and datetime.fromisoformat(b["effective"][1]) <= t < datetime.fromisoformat(b["until"][1])
        and datetime.fromisoformat(b["published"][1]) <= t
    ]
    check(len(active) <= 1, "ambiguous band")
    return active[0] if active else None


def fifo_fill(lots, trade, q, price):
    """Apply one signed fill. Return exact realized P&L and signed lot changes."""
    realized = Fraction(0)
    changes = []
    while lots and lots[0][1] * q < 0:
        old, n, cost = lots[0]
        used = min(abs(n), abs(q)) * (1 if n > 0 else -1)
        realized += used * (price - cost)
        changes.append([old, -used])
        q += used
        if used == n:
            lots.popleft()
        else:
            lots[0] = (old, n - used, cost)
    if q:
        lots.append((trade, q, price))
        changes.append([trade, q])
    return realized, changes


def check_protection(fill, intents, accepted, tick, stop_ticks, cushion):
    parent = fill["intent"]
    child = evidence_digest("child", parent, fill["trade"])
    check(parent in intents and child in intents and child in accepted, "missing protective order")
    check(fill["seq"] < intents[child]["seq"] < accepted[child]["seq"], "protective sequence")
    direction = 1 if fill["payload"]["quantity"] < 0 else -1
    limit = Fraction(intents[parent]["payload"]["limit"]) + direction * stop_ticks * tick
    trigger = limit - direction * cushion * tick
    for event in (intents[child], accepted[child]):
        terms = event["payload"]
        check(
            event["instrument"] == fill["instrument"]
            and terms["side"] == ("BUY" if direction == 1 else "SELL")
            and type(terms["quantity"]) is int
            and terms["quantity"] == abs(fill["payload"]["quantity"])
            and terms["trigger"] is not None
            and Fraction(terms["trigger"]) == trigger
            and Fraction(terms["limit"]) == limit,
            "protective terms",
        )


def check_venue_stops(db, events):
    """The order event has no purpose or type. Verify both against the venue."""
    stops = {
        e["intent"]: e
        for e in events
        if e["kind"] == "ORDER"
        and e["payload"]["status"] == "ACCEPTED"
        and e["payload"]["trigger"] is not None
    }
    for intent, body in db.execute("SELECT intent,body FROM orders"):
        order = json.loads(body)
        if intent not in stops:
            check(
                order["purpose"] != "PROTECT"
                and order["order_type"] == "LIMIT"
                and order["trigger"] is None,
                "unexpected venue stop",
            )
            continue
        event = stops.pop(intent)
        terms = event["payload"]
        check(
            order["intent_id"] == intent
            and order["instrument_id"] == event["instrument"]
            and order["purpose"] == "PROTECT"
            and order["order_type"] == "STOP_LIMIT"
            and order["quantity"] == terms["quantity"]
            and order["side"] == terms["side"]
            and Fraction(order["limit"]) == Fraction(terms["limit"])
            and Fraction(order["trigger"]) == Fraction(terms["trigger"]),
            "venue protective terms",
        )
    check(not stops, "missing venue stop")


def check_book(events, report, db, audit, bars):
    """Paired scripts have one episode per symbol and at most four one-share lots."""
    schedule, rms, _ = parameters(audit)
    books = defaultdict(deque)
    postings = {}
    gross = Counter()
    costs = Counter()
    entry_costs = Counter()
    entries = Counter()
    entry_fills = defaultdict(list)
    intents = {e["intent"]: e for e in events if e["kind"] == "INTENT"}
    accepted = {
        e["intent"]: e
        for e in events
        if e["kind"] == "ORDER" and e["payload"]["status"] == "ACCEPTED"
    }
    first = {}
    turnover = Counter()
    for e in events:
        p = e["payload"]
        s = e["instrument"]
        trade = e["trade"]
        if e["kind"] == "POSTING" and trade:
            check(trade in postings, "unmatched posting")
            realized, changes, fee = postings.pop(trade)
            check(changes == p["lots"] and realized == Fraction(p["realized"]), "FIFO posting")
            check(fee == sum(Fraction(v) for _, v in p["costs"]), "order charges")
        if e["kind"] != "FILL":
            continue
        q = p["quantity"]
        price = Fraction(p["price"])
        order = e["order"], q > 0
        before = turnover[order]
        turnover[order] += abs(q) * price
        fee = charge(turnover[order], q > 0, schedule) - charge(before, q > 0, schedule)
        if e["intent"] is None and rms is not None:
            fee += Fraction(rms)
        costs[s] += fee
        if not books[s] or books[s][0][1] * q > 0:
            check(books[s] or s not in first, "multiple paired episodes")
            first.setdefault(s, trade)
            entry_fills[s].append(e)
            entries[s] += q
            entry_costs[s] += fee
        realized, changes = fifo_fill(books[s], trade, q, price)
        gross[s] += realized
        postings[trade] = realized, changes, fee
    check(
        not postings and sum(gross.values()) == Fraction(report["balance"]["realized"]),
        "FIFO realized",
    )
    stored = defaultdict(list)
    for s, trade, q, price in db.execute(
        "SELECT instrument,trade,quantity,price FROM fifo ORDER BY seq"
    ):
        stored[s].append((trade, q, Fraction(price)))
    check(stored == {s: list(lots) for s, lots in books.items() if lots}, "FIFO inventory")
    _, _, market, policy, limits = json.loads(audit["session_payload"])[2][1]
    limits = dict(limits[1])
    bands = [dict(b[1]) for b in dict(market[1])["bands"][1]]
    policy = dict(policy[1])
    episodes = {r["symbol"]: r for r in report["episodes"]}
    check(first.keys() == {b["instrument"] for b in bands}, "missing paired entry")
    check(
        len(episodes) == len(report["episodes"]) and episodes.keys() == first.keys(),
        "episode coverage",
    )
    for s, r in episodes.items():
        n = abs(entries[s])
        band = next(b for b in bands if b["instrument"] == s)
        tick = Fraction(band["tick"][1])
        check(0 < n <= 4 and band["lot"] == 1, "paired sizing")
        # Both paired signals use the first complete ATR window. Compute true
        # ranges from input candles, independently of the order and hold rows.
        window = limits["atr_period"]
        rows = [bars[key] for key in sorted(bars) if key[0] == s][:window]
        previous = Fraction(band["previous"][1])
        ranges = []
        for i, row in enumerate(rows):
            high, low = Fraction(row["high"]), Fraction(row["low"])
            ranges.append(max(high, previous) - min(low, previous) if i else high - low)
            previous = Fraction(row["close"])
        distance = sum(ranges) * Fraction(limits["multiplier"][1]) / window
        stop_ticks = -(-distance // tick) + limits["cushion_ticks"]
        for fill in entry_fills[s]:
            check_protection(fill, intents, accepted, tick, stop_ticks, limits["cushion_ticks"])
        # Six REDUCE attempts alone exceed the lot count, so charge each lot separately.
        risk = n * tick * (stop_ticks + policy["gap_ticks"] * policy["horizon"])
        allowance = n * charge(Fraction(band["upper"][1]), entries[s] < 0, schedule)
        budget = risk + entry_costs[s] + allowance
        net = gross[s] - costs[s]
        check(r["id"] == first[s] and r["closed"] == int(not books[s]), "episode state")
        check(
            Fraction(r["price_budget"]) == risk and Fraction(r["budget"]) == budget,
            "episode budget",
        )
        check(
            Fraction(r["net"]) == net
            and Fraction(r["gross_realized"]) == gross[s]
            and Fraction(r["overrun"]) == max(0, -net - budget)
            and Fraction(r["price_overrun"]) == max(0, -gross[s] - risk),
            "episode result",
        )


ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/golden"


def audit_case(folder, expected, manifest, commit, references=GOLDEN):
    try:
        return _audit_case(folder, expected, manifest, commit, references)
    except (
        KeyError,
        IndexError,
        TypeError,
        ArithmeticError,
        AttributeError,
        OSError,
        sqlite3.Error,
    ) as exc:
        raise ValueError(f"invalid case {folder.name}: {exc}") from exc


def _audit_case(folder, expected, manifest, commit, references):
    pins = json.loads((references / "stores.json").read_bytes())
    check(folder.name in pins, "unpinned case")
    pinned = pins[folder.name]
    audit = json.loads((folder / "audit.json").read_bytes())
    check(audit["commit"] == commit and not audit["source"]["dirty"], "source")
    check(audit["manifest"] == manifest, "manifest")
    check(session_reference(audit, manifest, commit) == pinned["session"], "session parameters")
    expected_binding = store_binding(audit["session_payload"])
    files = ("economic.jsonl", "report.json", "recovery.jsonl")
    for file in files:
        check(digest(folder / file) == audit["hashes"][file], file)
    log = (folder / "economic.jsonl").read_bytes()
    events = [json.loads(line) for line in log.splitlines()]
    report_bytes = (folder / "report.json").read_bytes()
    report = json.loads(report_bytes)
    market = pinned.get("market", "base")
    check(audit["script"] == folder.name and report["case"] == market, "scenario")
    verify_shock(audit, market)
    schedule, rms, opening = parameters(audit)
    actions = check_identity(pinned, audit, report, events[-1])
    check([audit["hashes"][k] for k in files[: len(expected)]] == expected, "goldens")
    check(len({e["id"] for e in events}) == len(events), "duplicate event")
    check(all(e["experiment"] == audit["experiment"] for e in events), "experiment")
    qualified, bars = check_bars(
        folder, audit, report, events, missing_slots=pinned.get("missing", ()), actions=actions
    )
    slots = {}
    evaluations = {}
    positions = Counter()
    marks = {}
    fill_times = {}
    trades = {}
    external = {}
    turnovers = Counter()
    flows = Counter()
    cash = posted = opening
    fees = Fraction(0)
    for e in events:
        p = e["payload"]
        symbol = e["instrument"]
        if e["kind"] == "SLOT":
            key = (symbol, stamp(p["start"]))
            check(key not in slots, "duplicate slot")
            slots[key] = p["used"]
            evaluations[key] = (stamp(p["cutoff"]), p["revision"], p["quality"])
        elif e["kind"] == "FILL":
            q = p["quantity"]
            price = Fraction(p["price"])
            turnovers[e["order"], q > 0] += abs(q) * price
            positions[symbol] += q
            cash -= q * price
            flows[symbol] -= q * price
            trade = e["trade"]
            check(trade not in trades and trade not in external, "duplicate trade")
            if e["intent"] is None:
                check(type(q) is int and q != 0 and positions[symbol] == 0, "RMS quantity")
                evidence = evidence_digest("rms-fill", trade, q, ["decimal", p["price"]])
                check(evidence == p["evidence"], "RMS evidence")
                external[trade] = (
                    symbol,
                    q,
                    price,
                    datetime.fromisoformat(e["effective_at"]),
                    datetime.fromisoformat(e["evaluated_at"]),
                )
            else:
                start = datetime.fromisoformat(e["effective_at"]) - timedelta(minutes=1)
                fill_times[trade] = (
                    start.isoformat(timespec="microseconds"),
                    stamp(e["evaluated_at"]),
                )
                trades[trade] = (e["intent"], abs(q), price, p["evidence"])
        elif e["kind"] == "POSTING":
            posted += Fraction(p["cash"])
            fees += sum(Fraction(v) for _, v in p["costs"])

    check(Counter(v[0] for v in external.values()) == Counter(a[0] for a in actions), "RMS count")
    exposure = {s: q for s, q in positions.items() if q}
    balance = report["balance"]
    check(
        exposure == report["open"] and len(trades) + len(external) == report["trades"],
        "exposure or fills",
    )
    if not exposure:
        check(sum(flows.values()) == Fraction(balance["realized"]), "realized")
        if folder.name == "movement":
            check(dict(flows) == {"syn:ALPHA": -4, "syn:BETA": 8}, "signed P&L")
    check(cash - fees == posted == Fraction(balance["cash"]), "cash")
    check(fees == Fraction(balance["fees"]) + Fraction(balance["fixed"]), "costs")
    final = events[-1]["payload"]
    sealed = check_seal(audit, events[-1])
    valuations = {}
    for (symbol, start), row in bars.items():
        end = datetime.fromisoformat(row["end"])
        if evaluations[symbol, start.isoformat(timespec="microseconds")][2] == "VALID" and (
            symbol not in valuations or end > valuations[symbol][0]
        ):
            valuations[symbol] = end, Fraction(row["close"])
    for symbol, (end, price) in valuations.items():
        if timedelta() <= sealed - end <= timedelta(seconds=120):
            marks[symbol] = price
    fresh = all(s in marks for s in exposure)
    check(
        balance["fresh"] is fresh
        and report["issues"] == ([] if fresh else ["blocked", "unpriced"]),
        "valuation status",
    )

    check(
        fees
        == order_fees(
            turnovers, schedule, len(external) * Fraction(rms or 0), balance["finalized"]
        ),
        "scheduled fees",
    )
    if all(s in valuations for s in exposure):
        equity = posted + sum(q * valuations[s][1] for s, q in exposure.items())
        check(balance["equity"] is not None and equity == Fraction(balance["equity"]), "equity")
    else:
        check(balance["equity"] is None, "unknown equity")
    basis = "CURRENT_MARK" if fresh else "LAST_VALID_CLOSE"
    if balance["equity"] is None:
        basis = "NONE"
    check(report["valuation_basis"] == final["valuation_basis"] == basis, "valuation basis")
    status = "FINAL" if balance["finalized"] else "PROVISIONAL"
    check(report["fee_status"] == final["fee_status"] == status, "fee status")
    check(final["result"] == report["result"], "final result")
    check(len(slots) == report["slots"], "schedule")
    identities = set()
    for store in ("engine", "venue"):
        uri = (folder / (store + ".sqlite")).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity")
            check(not db.execute("PRAGMA foreign_key_check").fetchall(), "foreign keys")
            metadata = db.execute("SELECT role,pair,experiment,manifest FROM meta").fetchall()
            check(
                len(metadata) == 1 and db.execute("PRAGMA user_version").fetchone() == (2,),
                "schema",
            )
            role, pair, experiment, binding = metadata[0]
            check(role == store and experiment == audit["experiment"], "store identity")
            check(binding == expected_binding, "session binding")
            identities.add((pair, binding))
            if store == "engine":
                blocks = {row[0] for row in db.execute("SELECT code FROM blocks")}
                check(blocks == (set() if fresh else {"STALE_MARK"}), "valuation blocks")
                check(balance["finalized"] is (not blocks), "fee finalization")
                receipts = {
                    t: (i, q, Fraction(v), evidence)
                    for t, i, q, v, evidence in db.execute(
                        "SELECT trade,intent,qty,price,evidence FROM receipts"
                    )
                }
                check(receipts == trades, "receipts")
                check(
                    db.execute("SELECT busy,final,report FROM driver").fetchall()
                    == [(0, 1, report_bytes)],
                    "sealed report",
                )
                check(not db.execute("SELECT 1 FROM activations").fetchone(), "activations")
                check(not db.execute("SELECT 1 FROM outbox WHERE reserved>0").fetchone(), "pending")
                check(
                    dict(db.execute("SELECT * FROM positions WHERE quantity!=0")) == exposure,
                    "positions",
                )
                inventory = Counter()
                for symbol, quantity, price in db.execute(
                    "SELECT instrument,quantity,price FROM fifo"
                ):
                    inventory[symbol] += quantity * Fraction(price)
                check_stress(audit, report, final, marks, inventory, sealed)
                episodes = db.execute("SELECT * FROM episodes ORDER BY id")
                columns = [field[0] for field in episodes.description]
                check(
                    [dict(zip(columns, row, strict=True)) for row in episodes]
                    == report["episodes"],
                    "episodes",
                )
                check_book(events, report, db, audit, bars)
                for stream in ("economic", "recovery"):
                    lines = db.execute(
                        "SELECT line FROM streams WHERE stream=? ORDER BY seq", (stream,)
                    )
                    check(
                        b"".join(row[0] for row in lines)
                        == (folder / (stream + ".jsonl")).read_bytes(),
                        stream,
                    )
            else:
                deliveries = {
                    t: (i, q, Fraction(v), evidence_digest("execution", t, i, q, v, start, at))
                    for t, i, q, v, start, at in db.execute(
                        "SELECT trade,intent,qty,price,start,evaluated FROM deliveries"
                    )
                }
                check(deliveries == trades, "deliveries")
                check(
                    {
                        t: (start, at)
                        for t, start, at in db.execute(
                            "SELECT trade,start,evaluated FROM deliveries"
                        )
                    }
                    == fill_times,
                    "delivery slots",
                )
                recorded = db.execute(
                    "SELECT instrument,notice,price,survivor FROM interventions ORDER BY rowid"
                ).fetchall()
                check(recorded == actions, "scripted actions")
                interventions = {
                    t: (
                        symbol,
                        q,
                        Fraction(v),
                        datetime.fromisoformat(start),
                        datetime.fromisoformat(at),
                    )
                    for t, symbol, q, v, start, at in db.execute(
                        "SELECT trade,instrument,quantity,price,notice,final_at FROM interventions "
                        "WHERE cursor IS NOT NULL AND quantity!=0"
                    )
                }
                check(interventions == external, "interventions")
                check(
                    not db.execute("SELECT 1 FROM interventions WHERE cursor IS NULL").fetchone(),
                    "pending intervention",
                )
                actual_slots = {
                    (symbol, start): used
                    for symbol, start, used in db.execute("SELECT instrument,start,used FROM slots")
                }
                actual_evaluations = {
                    (symbol, start): (
                        end,
                        rev,
                        quality,
                    )
                    for symbol, start, end, rev, quality in db.execute(
                        "SELECT instrument,start,cutoff,revision,quality FROM evaluations"
                    )
                }
                check(actual_slots == slots, "venue slots")
                check(actual_evaluations == evaluations, "venue evaluations")
                check(
                    not db.execute(
                        "SELECT 1 FROM orders WHERE sealed=0 OR ack_pending=1"
                    ).fetchone(),
                    "open orders",
                )
                check(
                    not db.execute("SELECT 1 FROM deliveries WHERE acknowledged=0").fetchone(),
                    "delivery",
                )
                check(
                    not db.execute("SELECT 1 FROM slots WHERE used>budget OR used<0").fetchone(),
                    "liquidity",
                )
            check(store_reference(db) == pinned[store], f"{store} execution rows")
            if store == "venue":
                check(
                    set(db.execute("SELECT instrument,start FROM evaluations WHERE qualified=1"))
                    == qualified,
                    "qualified slots",
                )
                check_venue_stops(db, events)
                check_qualifiers(db, report, final, external, rms)
    check(len(identities) == 1, "store pair")
    return audit, report, pair


def manifest_digest(root, name="input"):
    files = list((root / name).rglob("manifest.json"))
    check(len(files) == 1, "expected one manifest")
    path = files[0]
    for artifact in json.loads(path.read_bytes())["artifacts"]:
        check(digest(path.parent / artifact["relative_path"]) == artifact["sha256"], "input digest")
    return digest(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs=2, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument(
        "--references",
        type=Path,
        default=GOLDEN,
        help="Reviewer-controlled directory containing all three reference files",
    )
    args = parser.parse_args()
    try:
        verify_exports(args)
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        OSError,
        AttributeError,
        ArithmeticError,
    ) as exc:
        parser.error(f"invalid acceptance evidence: {exc}")


def verify_exports(args):
    golden = args.references.resolve()
    files = ("replay.sha256", "acceptance.sha256", "stores.json")
    if any((golden / name).resolve().is_relative_to(ROOT) for name in files):
        print("WARNING: checkout references provide regression checks only")
    hashes = {name: digest(golden / name) for name in files}
    print("References SHA256", sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest())
    manifests = {}
    for name in ("input", "movement-input", "exit-input"):
        first, second = [manifest_digest(root, name) for root in args.roots]
        check(first == second, "manifest reproducibility")
        manifests[name] = first
    rows = (golden / "replay.sha256").read_text().splitlines()
    check(sorted(row.split()[0] for row in rows) == ["base", "lock", "outage"], "case coverage")
    extra = (golden / "acceptance.sha256").read_text().splitlines()
    check(
        sorted(row.split()[0] for row in extra)
        == [
            "delay",
            "exit-data",
            "fee-b",
            "missing-band",
            "movement",
            "restart",
            "rms",
            "rms-charge",
        ],
        "supplemental coverage",
    )
    run_ids = {}
    for row in rows + extra:
        case, *expected = row.split()
        check(len(expected) == (3 if row in extra else 2), "golden fields")
        manifest = manifests[
            {"movement": "movement-input", "exit-data": "exit-input"}.get(case, "input")
        ]
        (a, r, first_pair), (b, other, second_pair) = [
            audit_case(root / case, expected, manifest, args.commit, golden) for root in args.roots
        ]
        check(a["instance"] != b["instance"] and a["source"] == b["source"], "run provenance")
        check(first_pair != second_pair, "reused store pair")
        check(r == other, "report mismatch")
        run_ids[case] = r["run_id"]
        print(
            case, r["result"], r["trades"], r["balance"]["fees"], r["balance"]["equity"], r["open"]
        )
    check(run_ids["base"] == run_ids["restart"], "restart identity")
    check(len(set(run_ids.values())) == len(run_ids) - 1, "unexpected run identity collision")


if __name__ == "__main__":
    main()
