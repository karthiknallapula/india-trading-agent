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


def charge(value, buy, schedule_b):
    if not value:
        return Fraction(0)
    brokerage = min(20, max(5, value / 1000))
    taxable = brokerage + value * Fraction(317 if schedule_b else 327, 10_000_000)
    return taxable * Fraction(118, 100) + value * Fraction(3 if buy else 25, 100000)


def order_fees(turnovers, schedule_b):
    """Synthetic A/B schedules. Accumulate per order and round once at day end."""
    total = sum(charge(value, buy, schedule_b) for (_, buy), value in turnovers.items())
    return Fraction(int(total * 100 + Fraction(1, 2)), 100)


def check_identity(case, audit, report, event):
    """Derive the expected action plan independently of the supplied script label."""
    market = json.loads(audit["session_payload"])[2][1][2]
    actions = []
    if case == "rms":
        session = dict(market[1])["session"]
        opened = datetime.fromisoformat(dict(session[1])["open_at"][1])
        notice = (opened + timedelta(seconds=362)).isoformat(timespec="microseconds")
        actions.append(("syn:ALPHA", notice, "101", None))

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


def check_stress(audit, report, final, marks, inventory):
    """Reprice the acceptance book with fractions and the last in-session band."""
    for key in ("stress", "stress_basis", "stress_components"):
        check(report[key] == final[key], "sealed stress")
    check(report["stress_basis"] == "MARK_TO_ADVERSE_PRICE", "stress basis")
    balance = report["balance"]
    check(balance["stress_basis"] == "LIVE_ORDER_RISK_WITH_FEES", "balance basis")
    # All acceptance scripts drain after the live bands expire.
    check(balance["stress"] == (None if report["open"] else "0"), "live stress")
    market = dict(json.loads(audit["session_payload"])[2][1][2][1])
    close = dict(market["session"][1])["close_at"][1]
    bands = [dict(b[1]) for b in market["bands"][1]]
    components = report["stress_components"]
    check(len(components) == len(report["open"]), "stress count")
    check({c["instrument"]: c["quantity"] for c in components} == report["open"], "stress book")
    total = Fraction(0)
    for item in components:
        symbol, n = item["instrument"], item["quantity"]
        active = [
            b
            for b in bands
            if b["instrument"] == symbol
            and b["effective"][1] < close <= b["until"][1]
            and b["published"][1] <= close
        ]
        check(len(active) == 1, "expected a unique closing band")
        band = active[0]
        mark = marks[symbol]
        low, high = Fraction(band["lower"][1]), Fraction(band["upper"][1])
        check(low <= mark <= high and mark % Fraction(band["tick"][1]) == 0, "invalid mark")
        # The fixed acceptance venue profile uses a ten percent short shock.
        adverse = low if n > 0 else max(high, mark * Fraction(11, 10))
        opening = abs(inventory[symbol])
        current = n * (mark - adverse)
        original = max(0, (opening if n > 0 else -opening) - n * adverse)
        check(
            Fraction(item["mark"]) == mark
            and Fraction(item["adverse_price"]) == adverse
            and Fraction(item["opening_notional"]) == opening
            and Fraction(item["from_opening"]) == original
            and Fraction(item["from_mark"]) == current,
            "residual stress",
        )
        total += current
    check(Fraction(report["stress"]) == total, "stress total")


def check_qualifiers(db, report, final, external):
    """Acceptance fixtures use an unknown extra charge for RMS square-offs."""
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
            charge=None,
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


def check_bars(folder, audit, report, events):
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
    close = datetime.fromisoformat(session["close_at"][1])
    bands = [dict(b[1]) for b in market["bands"][1]]
    symbols = {b["instrument"] for b in bands}
    minute = timedelta(minutes=1)
    expected = {(s, start + i * minute) for s in symbols for i in range((close - start) // minute)}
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
    check(bars.keys() == expected, "bar coverage")
    slots = set()
    marked = set()
    qualified = set()
    for e in events:
        p = e["payload"]
        s = e["instrument"]
        if e["kind"] == "SLOT":
            t = datetime.fromisoformat(p["start"])
            key = s, t
            check(key in bars and key not in slots, "slot key")
            slots.add(key)
            row = bars[key]
            check(p["revision"] == row["revision"] and p["cutoff"] == row["available"], "slot bar")
            band = active_band(bands, s, t)
            if not band:
                qualified.add((s, stamp(p["start"])))
            check(p["quality"] == ("VALID" if band else "UNRESOLVED_BAND"), "slot quality")
        elif e["kind"] == "MARK":
            t = datetime.fromisoformat(e["at"]) - minute - timedelta(seconds=2)
            key = s, t
            check(
                key in slots
                and key not in marked
                and p["fresh"]
                and Fraction(p["price"]) == Fraction(bars[key]["close"]),
                "mark differs from close",
            )
            marked.add(key)
        elif e["kind"] == "FILL":
            price = Fraction(p["price"])
            if e["intent"] is None:
                check(folder.name == "rms" and s == "syn:ALPHA" and price == 101, "RMS price")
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
            check(e["evaluated_at"] == row["available"], "fill evaluation")
    check(slots == marked == expected, "mark or slot coverage")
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


def check_book(events, report, db, audit, schedule_b, bars):
    """Paired scripts have one episode per symbol and at most four one-share lots."""
    books = defaultdict(deque)
    postings = {}
    gross = Counter()
    costs = Counter()
    entry_costs = Counter()
    entries = Counter()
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
        fee = charge(turnover[order], q > 0, schedule_b) - charge(before, q > 0, schedule_b)
        costs[s] += fee
        if not books[s] or books[s][0][1] * q > 0:
            check(books[s] or s not in first, "multiple paired episodes")
            first.setdefault(s, trade)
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
        # Six REDUCE attempts alone exceed the lot count, so charge each lot separately.
        risk = n * tick * (stop_ticks + policy["gap_ticks"] * policy["horizon"])
        allowance = n * charge(Fraction(band["upper"][1]), entries[s] < 0, schedule_b)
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
    audit = json.loads((folder / "audit.json").read_bytes())
    check(audit["commit"] == commit and not audit["source"]["dirty"], "source")
    check(audit["manifest"] == manifest, "manifest")
    reference = references / "stores.json"
    pinned = json.loads(reference.read_bytes())[folder.name]
    check(session_reference(audit, manifest, commit) == pinned["session"], "session parameters")
    expected_binding = store_binding(audit["session_payload"])
    files = ("economic.jsonl", "report.json", "recovery.jsonl")
    for file in files:
        check(digest(folder / file) == audit["hashes"][file], file)
    log = (folder / "economic.jsonl").read_bytes()
    events = [json.loads(line) for line in log.splitlines()]
    report_bytes = (folder / "report.json").read_bytes()
    report = json.loads(report_bytes)
    market = folder.name if folder.name in ("lock", "outage") else "base"
    check(
        audit["script"] == folder.name and report["case"] == market and not report["issues"],
        "scenario",
    )
    actions = check_identity(folder.name, audit, report, events[-1])
    check([audit["hashes"][k] for k in files[: len(expected)]] == expected, "goldens")
    check(len({e["id"] for e in events}) == len(events), "duplicate event")
    check(all(e["experiment"] == audit["experiment"] for e in events), "experiment")
    qualified, bars = check_bars(folder, audit, report, events)
    slots = {}
    evaluations = {}
    positions = Counter()
    marks = {}
    fill_times = {}
    trades = {}
    external = {}
    turnovers = Counter()
    flows = Counter()
    cash = posted = Fraction(10000)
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
        elif e["kind"] == "MARK" and p["fresh"]:
            marks[symbol] = Fraction(p["price"])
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
    check(fees == order_fees(turnovers, folder.name == "fee-b"), "scheduled fees")
    equity = posted + sum(q * marks[s] for s, q in exposure.items())
    check(equity == Fraction(balance["equity"]), "equity")
    final = events[-1]["payload"]
    check(final["result"] == report["result"], "final result")
    check(len(slots) == report["slots"] == 48, "schedule")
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
                check_stress(audit, report, final, marks, inventory)
                episodes = db.execute("SELECT * FROM episodes ORDER BY id")
                columns = [field[0] for field in episodes.description]
                check(
                    [dict(zip(columns, row, strict=True)) for row in episodes]
                    == report["episodes"],
                    "episodes",
                )
                check_book(events, report, db, audit, folder.name == "fee-b", bars)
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
                check_qualifiers(db, report, final, external)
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
    golden = args.references.resolve()
    files = ("replay.sha256", "acceptance.sha256", "stores.json")
    if any((golden / name).resolve().is_relative_to(ROOT) for name in files):
        print("WARNING: checkout references provide regression checks only")
    hashes = {name: digest(golden / name) for name in files}
    print("References SHA256", sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest())
    manifests = {}
    for name in ("input", "movement-input"):
        first, second = [manifest_digest(root, name) for root in args.roots]
        check(first == second, "manifest reproducibility")
        manifests[name] = first
    rows = (golden / "replay.sha256").read_text().splitlines()
    check(sorted(row.split()[0] for row in rows) == ["base", "lock", "outage"], "case coverage")
    extra = (golden / "acceptance.sha256").read_text().splitlines()
    check(
        sorted(row.split()[0] for row in extra) == ["delay", "fee-b", "movement", "restart", "rms"],
        "supplemental coverage",
    )
    run_ids = {}
    for row in rows + extra:
        case, *expected = row.split()
        check(len(expected) == (3 if row in extra else 2), "golden fields")
        manifest = manifests["movement-input" if case == "movement" else "input"]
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
