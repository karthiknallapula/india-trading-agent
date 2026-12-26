"""Read-only cross-check of two trusted local Sprint 3.6 acceptance exports."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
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


def execution_digest(trade, intent, qty, price, start, evaluated):
    """Reconstruct the v2 execution evidence directly from venue fields."""
    fields = [trade, intent, qty, price, start, evaluated]
    raw = json.dumps(["replay-v1", "sim-v2.execution", ["sequence", fields]], separators=(",", ":"))
    return sha256(raw.encode("ascii")).hexdigest()


def audit_case(folder, expected, manifest, commit):
    audit = json.loads((folder / "audit.json").read_bytes())
    check(audit["commit"] == commit and not audit["source"]["dirty"], "source")
    check(audit["manifest"] == manifest, "manifest")
    files = ("economic.jsonl", "report.json", "recovery.jsonl")
    for file in files:
        check(digest(folder / file) == audit["hashes"][file], file)
    check([audit["hashes"][k] for k in files[: len(expected)]] == expected, "goldens")
    log = (folder / "economic.jsonl").read_bytes()
    events = [json.loads(line) for line in log.splitlines()]
    report_bytes = (folder / "report.json").read_bytes()
    report = json.loads(report_bytes)
    market = folder.name if folder.name in ("lock", "outage") else "base"
    check(
        audit["script"] == folder.name and report["case"] == market and not report["issues"],
        "scenario",
    )
    check(len({e["id"] for e in events}) == len(events), "duplicate event")
    check(all(e["experiment"] == audit["experiment"] for e in events), "experiment")
    slots = {}
    evaluations = {}
    positions = Counter()
    marks = {}
    trades = {}
    external = {}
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
            positions[symbol] += q
            cash -= q * price
            flows[symbol] -= q * price
            trade = e["trade"]
            check(trade not in trades and trade not in external, "duplicate trade")
            if e["intent"] is None:
                external[trade] = (
                    symbol,
                    q,
                    price,
                    datetime.fromisoformat(e["effective_at"]),
                    datetime.fromisoformat(e["evaluated_at"]),
                )
            else:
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
    equity = posted + sum(q * marks[s] for s, q in exposure.items())
    check(equity == Fraction(balance["equity"]), "equity")
    final = events[-1]["payload"]
    check(
        final["kind"] == "FINAL"
        and final["result"] == report["result"]
        and final["evidence"] == [expected[1]],
        "final",
    )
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
                    t: (i, q, Fraction(v), execution_digest(t, i, q, v, start, at))
                    for t, i, q, v, start, at in db.execute(
                        "SELECT trade,intent,qty,price,start,evaluated FROM deliveries"
                    )
                }
                check(deliveries == trades, "deliveries")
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
    args = parser.parse_args()
    golden = Path(__file__).resolve().parents[1] / "tests/golden"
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
    for row in rows + extra:
        case, *expected = row.split()
        check(len(expected) == (3 if row in extra else 2), "golden fields")
        manifest = manifests["movement-input" if case == "movement" else "input"]
        (a, r, first_pair), (b, other, second_pair) = [
            audit_case(root / case, expected, manifest, args.commit) for root in args.roots
        ]
        check(a["instance"] != b["instance"] and a["source"] == b["source"], "run provenance")
        check(first_pair != second_pair, "reused store pair")
        check(r == other, "report mismatch")
        print(
            case, r["result"], r["trades"], r["balance"]["fees"], r["balance"]["equity"], r["open"]
        )


if __name__ == "__main__":
    main()
