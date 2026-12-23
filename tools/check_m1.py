"""Read-only cross-check of two trusted local Sprint 3.6 acceptance exports."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from fractions import Fraction
from hashlib import sha256
from pathlib import Path


def check(ok, label):
    if not ok:
        raise ValueError(label)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def audit_case(folder, expected, manifest, commit):
    audit = json.loads((folder / "audit.json").read_bytes())
    check(audit["commit"] == commit and not audit["source"]["dirty"], "source")
    check(audit["manifest"] == manifest, "manifest")
    for file in ("economic.jsonl", "report.json", "recovery.jsonl"):
        check(digest(folder / file) == audit["hashes"][file], file)
    check([audit["hashes"][k] for k in ("economic.jsonl", "report.json")] == expected, "goldens")
    log = (folder / "economic.jsonl").read_bytes()
    events = [json.loads(line) for line in log.splitlines()]
    report = json.loads((folder / "report.json").read_bytes())
    check(report["case"] == folder.name and not report["issues"], "scenario")
    check(len({e["id"] for e in events}) == len(events), "duplicate event")
    check(all(e["experiment"] == audit["experiment"] for e in events), "experiment")
    positions = Counter()
    marks = {}
    trades = {}
    cash = posted = Fraction(10000)
    fees = Fraction(0)
    for e in events:
        p = e["payload"]
        symbol = e["instrument"]
        if e["kind"] == "FILL":
            q = p["quantity"]
            price = Fraction(p["price"])
            positions[symbol] += q
            cash -= q * price
            check(e["trade"] not in trades, "duplicate trade")
            trades[e["trade"]] = (e["intent"], abs(q), price)
        elif e["kind"] == "POSTING":
            posted += Fraction(p["cash"])
            fees += sum(Fraction(v) for _, v in p["costs"])
        elif e["kind"] == "MARK" and p["fresh"]:
            marks[symbol] = Fraction(p["price"])
    exposure = {s: q for s, q in positions.items() if q}
    balance = report["balance"]
    check(exposure == report["open"] and len(trades) == report["trades"], "exposure or fills")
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
    for store, table in (("engine", "receipts"), ("venue", "deliveries")):
        uri = (folder / (store + ".sqlite")).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity")
            check(not db.execute("PRAGMA foreign_key_check").fetchall(), "foreign keys")
            actual = {
                t: (i, q, Fraction(v))
                for t, i, q, v in db.execute(f"SELECT trade,intent,qty,price FROM {table}")
            }
            check(actual == trades, table)
            if store == "engine":
                check(db.execute("SELECT busy,final FROM driver").fetchall() == [(0, 1)], "seal")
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
                check(
                    db.execute("SELECT count(*) FROM evaluations").fetchone() == (48,), "schedule"
                )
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
    return audit, report


def manifest_digest(root):
    files = list((root / "input").rglob("manifest.json"))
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
    golden = Path(__file__).resolve().parents[1] / "tests/golden/replay.sha256"
    manifests = [manifest_digest(root) for root in args.roots]
    check(manifests[0] == manifests[1], "manifest reproducibility")
    rows = golden.read_text().splitlines()
    check(sorted(row.split()[0] for row in rows) == ["base", "lock", "outage"], "case coverage")
    for row in rows:
        case, *expected = row.split()
        (a, r), (b, other) = [
            audit_case(root / case, expected, manifests[0], args.commit) for root in args.roots
        ]
        check(a["instance"] != b["instance"] and a["source"] == b["source"], "run provenance")
        check(r == other, "report mismatch")
        print(
            case, r["result"], r["trades"], r["balance"]["fees"], r["balance"]["equity"], r["open"]
        )


if __name__ == "__main__":
    main()
