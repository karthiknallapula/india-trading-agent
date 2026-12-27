"""Run the supplementary scripts and the independent, standard-library export checker."""

import json
import runpy
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import ValidationError

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation.acceptance import _export_case, exit_dataset, movement_dataset
from trading.simulation.events import Final, canonical, parse_line
from trading.simulation.provenance import Source

ROOT = Path(__file__).resolve().parents[1]
CHECKER = runpy.run_path(str(ROOT / "tools/check_m1.py"))
CHECK = CHECKER["audit_case"]
GOLD = dict(
    (name, hashes)
    for name, *hashes in (
        row.split() for row in (ROOT / "tests/golden/acceptance.sha256").read_text().splitlines()
    )
)
# Synthetic provenance only. The export CLI captures the actual checkout.
SOURCE = Source(
    head="a" * 40, tree="b" * 40, index="b" * 40, work="c" * 64, lock="d" * 64, dirty=False
)


@pytest.fixture(scope="module")
def feed(tmp_path_factory):
    return FrozenFeed(publish_dataset(tmp_path_factory.mktemp("input"), generate_session()))


def tamper(folder, store, sql, reason, check):
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        altered = shutil.copytree(folder, Path(tmp) / folder.name)
        for target in ("engine", "venue") if store == "both" else (store,):
            with closing(sqlite3.connect(altered / f"{target}.sqlite")) as db:
                with db:
                    assert db.execute(sql).rowcount == 1
        with pytest.raises(ValueError, match=reason):
            check(altered)


@pytest.mark.parametrize(
    "case,gross,fees",
    [
        ("movement", 4, "23.96"),
        ("restart", 0, "23.96"),
        ("delay", 0, "23.96"),
        ("rms", -4, "23.96"),
        ("fee-b", 0, "23.95"),
    ],
)
def test_acceptance_scripts(tmp_path, feed, case, gross, fees, base_export):
    if case == "movement":
        feed = FrozenFeed(publish_dataset(tmp_path / "input", movement_dataset()))
    folder = tmp_path / case
    report = _export_case(folder, feed, SOURCE, SOURCE.head)

    def check(path=folder):
        CHECK(path, GOLD[case], feed.digest, SOURCE.head)

    check()
    base, _ = base_export
    baseline = parse_line((base / "economic.jsonl").read_bytes().splitlines(True)[-1])
    final = parse_line((folder / "economic.jsonl").read_bytes().splitlines(True)[-1])
    assert final.payload.manifest == report["manifest"] == feed.digest
    assert (final.event_id == baseline.event_id) == (case == "restart")
    assert (report["run_id"] == baseline.payload.run_id) == (case == "restart")
    assert (report["actions_digest"] != baseline.payload.actions_digest) == (case == "rms")
    if case in ("movement", "rms", "restart"):
        assert final.experiment == baseline.experiment
        assert (final.payload.manifest != baseline.payload.manifest) == (case == "movement")
    assert report["result"] == ("QUALIFIED_RMS" if case == "rms" else "COMPLETE")
    assert report["open"] == {}
    assert report["trades"] == 4 and report["balance"]["realized"] == gross
    assert report["balance"]["fees"] == Decimal(fees)
    assert report["balance"]["equity"] == 10000 + gross - Decimal(fees)
    if case == "movement":
        assert {e["symbol"]: Decimal(e["gross_realized"]) for e in report["episodes"]} == {
            "syn:ALPHA": 4 * (100 - 101),
            "syn:BETA": 4 * (152 - 150),
        }
        tamper(
            folder,
            "engine",
            "UPDATE receipts SET evidence='altered' WHERE rowid=1",
            "receipts",
            check,
        )
    if case == "rms":
        assert {"EXTERNAL", "RMS_ACTION"} <= set(report["incidents"])
        assert report["qualifiers"] == ["QUALIFIED_RMS"]
        (action,) = final.payload.external_actions
        assert action.quantity == 4 and action.price == 101 and action.charge is None
        assert report["external_actions"] == [action.model_dump()]
        # Even with the original RMS file hashes, changing the directory
        # and unsealed label cannot turn an intervention into a base run.
        relabelled = shutil.copytree(folder, tmp_path / "base")
        metadata = relabelled / "audit.json"
        audit = json.loads(metadata.read_bytes())
        audit["script"] = "base"
        metadata.write_bytes(canonical(audit))
        with pytest.raises(ValueError, match="sealed actions_digest"):
            check(relabelled)
        tamper(
            folder, "venue", "UPDATE interventions SET survivor='other'", "scripted actions", check
        )
        tamper(
            folder, "venue", "UPDATE interventions SET quantity=-quantity", "interventions", check
        )
    if case == "delay":
        with closing(sqlite3.connect(folder / "engine.sqlite")) as db:
            reported = dict(db.execute("SELECT intent,reported FROM working_receipts"))
        with closing(sqlite3.connect(folder / "venue.sqlite")) as db:
            working = dict(db.execute("SELECT intent,working FROM orders"))
        assert len(reported) == 2
        for key, at in reported.items():
            assert datetime.fromisoformat(at) - datetime.fromisoformat(working[key]) == timedelta(
                seconds=5
            )
        tamper(
            folder,
            "venue",
            "UPDATE deliveries SET evaluated=start WHERE seq=1",
            "deliveries",
            check,
        )
    if case == "restart":
        base = (ROOT / "tests/golden/replay.sha256").read_text().splitlines()[0].split()
        assert GOLD[case][:2] == base[1:]
        tamper(folder, "engine", "UPDATE driver SET report=x'7b7d'", "sealed report", check)
        tamper(folder, "venue", "DELETE FROM slots WHERE rowid=1", "venue slots", check)
        tamper(folder, "venue", "UPDATE slots SET used=1 WHERE rowid=1", "venue slots", check)
        tamper(
            folder,
            "venue",
            "UPDATE evaluations SET quality='MISSING' WHERE rowid=1",
            "venue evaluations",
            check,
        )
        tamper(folder, "venue", "UPDATE meta SET pair='other'", "store pair", check)


@pytest.fixture(scope="module")
def base_export(tmp_path_factory, feed):
    folder = tmp_path_factory.mktemp("mutations") / "base"
    _export_case(folder, feed, SOURCE, SOURCE.head)
    expected = (ROOT / "tests/golden/replay.sha256").read_text().splitlines()[0].split()[1:]

    def check(path):
        CHECK(path, expected, feed.digest, SOURCE.head)

    check(folder)
    return folder, check


@pytest.mark.parametrize(
    "store,edit,reason",
    [
        ("engine", "UPDATE episodes SET net='999'", "episodes"),
        ("both", "UPDATE meta SET manifest=printf('%064d',0)", "session binding"),
        ("engine", "UPDATE observed SET kind='altered'", "engine execution rows"),
        ("engine", "UPDATE outbox SET body='{}'", "engine execution rows"),
        ("engine", "UPDATE cancel_outbox SET attempts=99", "engine execution rows"),
        ("engine", "UPDATE working_receipts SET reported='altered'", "engine execution rows"),
        ("venue", "UPDATE orders SET body='{}'", "venue execution rows"),
        ("venue", "UPDATE evaluations SET qualified=1-qualified", "venue execution rows"),
        ("venue", "UPDATE working_reports SET due='altered'", "venue execution rows"),
    ],
)
def test_altered_execution_rows(base_export, store, edit, reason):
    folder, check = base_export
    tamper(folder, store, edit + " WHERE rowid=1", reason, check)


def test_altered_session_payload(base_export, tmp_path):
    folder, check = base_export
    altered = shutil.copytree(folder, tmp_path / folder.name)
    audit_path = altered / "audit.json"
    audit = json.loads(audit_path.read_bytes())
    audit["session_payload"] += " "
    audit_path.write_text(json.dumps(audit))
    with pytest.raises(ValueError, match="session parameters"):
        check(altered)


def test_checker_fee_schedule():
    # Two buys and two sells with the same turnover. Round only the daily sum.
    turnovers = {
        (order, buy): Fraction(value)
        for order, value in enumerate((400, 600))
        for buy in (False, True)
    }
    assert CHECKER["order_fees"](turnovers, "A") == Fraction("23.96")
    assert CHECKER["order_fees"](turnovers, "B") == Fraction("23.95")


@pytest.mark.parametrize("field", ["manifest", "market_digest", "actions_digest", "run_id"])
def test_final_identity_tamper(base_export, field):
    base, _ = base_export
    event = json.loads((base / "economic.jsonl").read_bytes().splitlines()[-1])
    event["payload"][field] = "0" * 64
    with pytest.raises(ValueError, match="Final identity"):
        parse_line(canonical(event))


def test_checker_reprices_residual_from_mark(base_export):
    base, _ = base_export
    audit = json.loads((base / "audit.json").read_bytes())
    item = dict(
        instrument="syn:ALPHA",
        quantity=-4,
        opening_notional="400",
        mark="95",
        adverse_price="110",
        from_mark="60",
        from_opening="40",
    )
    report = dict(
        stress_basis="MARK_TO_ADVERSE_PRICE",
        stress="60",
        stress_components=[item],
        open={"syn:ALPHA": -4},
        balance=dict(stress=None, stress_basis="LIVE_ORDER_RISK_WITH_FEES"),
    )

    def verify():
        # Both sealed copies agree. Only independent repricing catches the edit.
        CHECKER["check_stress"](
            audit, report, report.copy(), {"syn:ALPHA": 95}, {"syn:ALPHA": -400}
        )

    verify()
    report["stress"] = "40"
    with pytest.raises(ValueError, match="stress total"):
        verify()
    item["from_mark"] = "40"
    with pytest.raises(ValueError, match="residual stress"):
        verify()


def test_bars_match_parquet(base_export, tmp_path):
    import pyarrow.parquet as pq

    folder, check = base_export
    root = publish_dataset(tmp_path / "input", generate_session())
    assert FrozenFeed(root).digest == json.loads((folder / "audit.json").read_bytes())["manifest"]
    rows = {
        (r["instrument_id"], r["start_at"]): r
        for path in root.rglob("*.parquet")
        for r in pq.ParquetFile(path).read().to_pylist()
        if r["session_id"] == "paired-6"
    }
    bars = json.loads((folder / "bars.json").read_bytes())
    for bar in bars:
        row = rows.pop((bar["instrument"], datetime.fromisoformat(bar["start"])))
        for k in ("open", "high", "low", "close"):
            assert Decimal(bar[k]) == row[k]
        for k in ("volume", "revision"):
            assert bar[k] == row[k]
        for k in ("end", "available"):
            assert datetime.fromisoformat(bar[k]) == row[k + "_at"]
        assert bar["complete"] == row["is_complete"] and bar["quality"] == row["quality_flags"]
    assert not rows
    altered = shutil.copytree(folder, tmp_path / "base")
    (altered / "bars.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="sealed bars"):
        check(altered)


def test_impossible_fill_even_with_refreshed_references(monkeypatch, tmp_path, feed):
    from trading.simulation import exchange

    original = exchange.quote

    def impossible(side, limit, bar, band, offset):
        price, clamped = original(side, limit, bar, band, offset)
        if price and side == "BUY" and bar.instrument_id == "syn:ALPHA":
            assert bar.high + band.tick <= limit
            price = bar.high + band.tick
        return price, clamped

    monkeypatch.setattr(exchange, "quote", impossible)
    folder = tmp_path / "base"
    _export_case(folder, feed, SOURCE, SOURCE.head)
    refs = shutil.copytree(ROOT / "tests/golden", tmp_path / "references")
    pins = json.loads((refs / "stores.json").read_bytes())
    for store in ("venue", "engine"):
        with closing(sqlite3.connect(folder / f"{store}.sqlite")) as db:
            pins["base"][store] = CHECKER["store_reference"](db)
    (refs / "stores.json").write_text(json.dumps(pins))
    hashes = json.loads((folder / "audit.json").read_bytes())["hashes"]
    expected = [hashes[k] for k in ("economic.jsonl", "report.json")]
    with pytest.raises(ValueError, match="fill outside bar"):
        CHECK(folder, expected, feed.digest, SOURCE.head, refs)


@pytest.mark.parametrize(
    "kind,value,reason",
    [("MARK", "100.25", "mark differs"), ("FILL", "100.01", "fill band or tick")],
)
def test_price_evidence(base_export, kind, value, reason):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    event = next(e for e in events if e["kind"] == kind and e["instrument"] == "syn:ALPHA")
    event["payload"]["price"] = value
    audit = json.loads((folder / "audit.json").read_bytes())
    report = json.loads((folder / "report.json").read_bytes())
    with pytest.raises(ValueError, match=reason):
        CHECKER["check_bars"](folder, audit, report, events)


def test_checker_rejects_lifo_and_underbudget(base_export):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    report = json.loads((folder / "report.json").read_bytes())
    audit = json.loads((folder / "audit.json").read_bytes())
    _, bars = CHECKER["check_bars"](folder, audit, report, events)
    with closing(sqlite3.connect(folder / "engine.sqlite")) as db:
        report["episodes"][0]["budget"] = "0"
        with pytest.raises(ValueError, match="episode budget"):
            CHECKER["check_book"](events, report, db, audit, bars)

        # Split the entry into two orders at different prices, close only the first lot.
        def pair(trade, q, price, lots, gain):
            fee = CHECKER["charge"](Fraction(abs(q) * price), q > 0, "A")
            ids = dict(trade=trade, order=trade, instrument="syn:ALPHA", intent=trade)
            return [
                dict(**ids, kind="FILL", payload=dict(quantity=q, price=price)),
                dict(
                    **ids,
                    kind="POSTING",
                    payload=dict(lots=lots, realized=gain, costs=[["total", fee]]),
                ),
            ]

        history = pair("a", 1, 100, [["a", 1]], 0) + pair("b", 1, 102, [["b", 1]], 0)
        lifo = pair("c", -1, 105, [["b", -1]], 3)
        with pytest.raises(ValueError, match="FIFO posting"):
            CHECKER["check_book"](history + lifo, report, db, audit, bars)


@pytest.mark.parametrize("case", ["exit-data", "missing-band", "rms-charge"])
def test_qualified_exports(tmp_path, feed, case):
    if case == "exit-data":
        feed = FrozenFeed(publish_dataset(tmp_path / "exit-input", exit_dataset()))
    folder = tmp_path / case
    _export_case(folder, feed, SOURCE, SOURCE.head)
    audit, report, _ = CHECK(folder, GOLD[case], feed.digest, SOURCE.head)
    final = parse_line((folder / "economic.jsonl").read_bytes().splitlines(True)[-1]).payload
    assert final.result == report["result"]
    if case == "rms-charge":
        assert report["result"] == "QUALIFIED_RMS"
        assert final.external_actions[0].charge == Decimal("7.25")
        assert report["balance"]["equity"] == "9964.79"
        return
    assert len(final.unresolved_bands) == 1
    slot = final.unresolved_bands[0]
    assert slot.instrument == "syn:ALPHA"
    assert slot.start == feed.dataset.sessions[-1].open_at + timedelta(
        minutes=10 if case == "exit-data" else 23
    )
    raw = final.model_dump()
    for rows in [(), (slot, slot)]:
        with pytest.raises(ValidationError, match="band"):
            Final.model_validate(dict(raw, unresolved_bands=rows))
    with pytest.raises(ValidationError, match="band"):
        Final.model_validate(
            dict(
                raw,
                qualifiers=tuple(q for q in final.qualifiers if q != "QUALIFIED_UNRESOLVED_BAND"),
            )
        )
    if case == "exit-data":
        assert final.result == "QUALIFIED_EXIT_DATA"
        assert final.qualifiers == ("QUALIFIED_UNRESOLVED_BAND", "QUALIFIED_EXIT_DATA")
        assert final.missed_exits[0].instrument == "syn:BETA"
        assert final.missed_exits[0].quality == "MISSING"
        report["unresolved_bands"][0]["start"] = report["missed_exits"][0]["start"]
        with closing(sqlite3.connect(folder / "venue.sqlite")) as db:
            with pytest.raises(ValueError, match="sealed unresolved_bands"):
                CHECKER["check_qualifiers"](db, report, report.copy(), {}, None)
    else:
        assert final.result == "INCOMPLETE_CRITICAL"
        assert final.stress is None and final.stress_components[0].mark is None
        assert report["balance"]["fresh"] is False and not report["balance"]["finalized"]
        report["stress_components"][0]["from_mark"] = "0"
        with pytest.raises(ValueError, match="unknown stress"):
            CHECKER["check_stress"](audit, report, report.copy(), {}, {"syn:ALPHA": -400})


def test_unknown_case_and_unbound_shock(tmp_path, base_export):
    folder, check = base_export
    with pytest.raises(ValueError, match="unpinned case"):
        check(tmp_path / "unknown")
    altered = shutil.copytree(folder, tmp_path / "base")
    path = altered / "audit.json"
    audit = json.loads(path.read_bytes())
    audit["stress_fraction"] = "0.20"
    path.write_text(json.dumps(audit))
    with pytest.raises(ValueError, match="stress profile"):
        check(altered)
    del audit["stress_fraction"]
    path.write_text(json.dumps(audit))
    with pytest.raises(ValueError, match="invalid case base"):
        check(altered)
