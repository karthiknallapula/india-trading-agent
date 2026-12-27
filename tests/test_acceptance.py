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

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation.acceptance import _export_case, movement_dataset
from trading.simulation.events import canonical, parse_line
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
    assert CHECKER["order_fees"](turnovers, False) == Fraction("23.96")
    assert CHECKER["order_fees"](turnovers, True) == Fraction("23.95")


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
