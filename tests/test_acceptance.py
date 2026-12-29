"""Run the supplementary scripts and the independent, standard-library export checker."""

import json
import runpy
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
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
PARQUET = runpy.run_path(str(ROOT / "tools/check_bars.py"))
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
    compare_input(folder)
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
        altered = shutil.copytree(folder, tmp_path / "altered")
        path = altered / "bars.json"
        bars = json.loads(path.read_bytes())
        bars[0]["high"] = str(Decimal(bars[0]["high"]) + Decimal("0.05"))
        path.write_bytes(canonical(bars))
        digest = sha256(path.read_bytes()).hexdigest()
        audit = json.loads((folder / "audit.json").read_bytes())
        audit["hashes"]["bars.json"] = digest
        (altered / "audit.json").write_bytes(canonical(audit))
        (altered / "report.json").write_bytes(canonical(dict(report, bars_digest=digest)))
        with pytest.raises(ValueError, match="bars differ from input"):
            PARQUET["compare"](altered, *PARQUET["read_rows"](tmp_path / "input"))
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
        ("venue", "UPDATE orders SET cancel_at=working", "venue fill window"),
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
            audit,
            report,
            report.copy(),
            {"syn:ALPHA": 95},
            {"syn:ALPHA": -400},
            datetime.fromisoformat("2026-01-06T04:10:03Z"),
        )

    verify()
    report["stress"] = "40"
    with pytest.raises(ValueError, match="stress total"):
        verify()
    item["from_mark"] = "40"
    with pytest.raises(ValueError, match="residual stress"):
        verify()


def compare_input(folder):
    factory = {"movement": movement_dataset, "exit-data": exit_dataset}.get(
        folder.name, generate_session
    )
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        root = publish_dataset(Path(tmp), factory())
        PARQUET["compare"](folder, *PARQUET["read_rows"](root))


def test_bars_match_parquet(base_export, tmp_path):
    folder, check = base_export
    compare_input(folder)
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
    reject_resealed(folder, feed, "fill outside bar")


def test_locked_cover_with_refreshed_references(monkeypatch, tmp_path, feed):
    from trading.simulation import exchange, guarded

    quote, exit_price = exchange.quote, guarded.exit_price

    def unlocked(band):
        return band.model_copy(update={"buy_locked": False}) if band else None

    monkeypatch.setattr(
        guarded, "exit_price", lambda band, *args: exit_price(unlocked(band), *args)
    )
    monkeypatch.setattr(
        exchange,
        "quote",
        lambda side, limit, bar, band, offset: quote(side, limit, bar, unlocked(band), offset),
    )
    folder = tmp_path / "lock"
    report = _export_case(folder, feed, SOURCE, SOURCE.head)
    assert report["result"] == "COMPLETE" and not report["open"]
    reject_resealed(folder, feed, "fill on locked side")


def reject_resealed(folder, feed, reason):
    tmp_path = folder.parent
    refs = shutil.copytree(ROOT / "tests/golden", tmp_path / "references")
    pins = json.loads((refs / "stores.json").read_bytes())
    for store in ("venue", "engine"):
        with closing(sqlite3.connect(folder / f"{store}.sqlite")) as db:
            pins[folder.name][store] = CHECKER["store_reference"](db)
    (refs / "stores.json").write_text(json.dumps(pins))
    hashes = json.loads((folder / "audit.json").read_bytes())["hashes"]
    expected = [hashes[k] for k in ("economic.jsonl", "report.json")]
    with pytest.raises(ValueError, match=reason):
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
    compare_input(folder)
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
        assert report["valuation_basis"] == final.valuation_basis == "LAST_VALID_CLOSE"
        assert report["fee_status"] == final.fee_status == "PROVISIONAL"
        sealed = json.loads((folder / "economic.jsonl").read_bytes().splitlines()[-1])["at"]
        with pytest.raises(ValueError, match="seal time"):
            CHECKER["check_seal"](audit, {"kind": "FINAL", "at": "2026-01-06T04:10:00Z"})
        report["stress_components"][0]["from_mark"] = "0"
        with pytest.raises(ValueError, match="unknown stress"):
            CHECKER["check_stress"](
                audit,
                report,
                report.copy(),
                {},
                {"syn:ALPHA": -400},
                datetime.fromisoformat(sealed),
            )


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


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("sell_locked", True, "locked side"),
        ("buy_locked", True, "locked side"),
        ("trading", False, "trading disabled"),
        ("limit", "100.05", "below limit"),
        ("side", "BUY", "fill side"),
        ("quantity", 3, "fill cumulative"),
        ("cumulative", 3, "fill cumulative"),
        ("price", "100.05", "execution price"),
        ("intent", None, "without matching order"),
    ],
)
def test_execution_constraints(base_export, field, value, reason):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    audit = json.loads((folder / "audit.json").read_bytes())
    report = json.loads((folder / "report.json").read_bytes())
    fill = next(e for e in events if e["kind"] == "FILL")
    order = next(e for e in events if e["kind"] == "ORDER" and e["order"] == fill["order"])
    if field in ("buy_locked", "sell_locked", "trading"):
        payload = json.loads(audit["session_payload"])
        for band in dict(payload[2][1][2][1])["bands"][1]:
            for pair in band[1]:
                if pair[0] == field:
                    pair[1] = value
        audit["session_payload"] = json.dumps(payload)
    elif field in ("price", "cumulative"):
        fill["payload"][field] = value
    elif field == "intent":
        order[field] = value
    else:
        order["payload"][field] = value
    with pytest.raises(ValueError, match=reason):
        CHECKER["check_bars"](folder, audit, report, events)


@pytest.mark.parametrize("case", ["lock", "outage"])
def test_residual_at_seal(tmp_path, feed, case):
    folder = tmp_path / case
    _export_case(folder, feed, SOURCE, SOURCE.head)
    compare_input(folder)
    lines = (ROOT / "tests/golden/replay.sha256").read_text().splitlines()
    expected = next(line.split()[1:] for line in lines if line.split()[0] == case)
    audit, report, _ = CHECK(folder, expected, feed.digest, SOURCE.head)
    event = json.loads((folder / "economic.jsonl").read_bytes().splitlines()[-1])
    final = event["payload"]
    assert report["valuation_basis"] == final["valuation_basis"] == "CURRENT_MARK"
    assert report["fee_status"] == final["fee_status"] == "FINAL"
    if case == "lock":
        sealed = datetime.fromisoformat(event["at"])
        report["balance"]["stress"] = "1"
        for at, reason in [
            (sealed, "unbounded live stress"),
            (sealed - timedelta(seconds=4), "unsupported bounded live stress"),
        ]:
            with pytest.raises(ValueError, match=reason):
                CHECKER["check_stress"](
                    audit, report, final, {"syn:ALPHA": 100}, {"syn:ALPHA": -400}, at
                )


def test_band_gap_precedes_missing_candle(tmp_path):
    data = exit_dataset()
    start = data.sessions[-1].open_at + timedelta(minutes=10)
    data = replace(
        data,
        candles=tuple(
            c for c in data.candles if (c.instrument_id, c.start_at) != ("syn:ALPHA", start)
        ),
    )
    feed = FrozenFeed(publish_dataset(tmp_path / "input", data))
    folder = tmp_path / "exit-data"
    _export_case(folder, feed, SOURCE, SOURCE.head)
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    final = events[-1]["payload"]
    (slot,) = final["unresolved_bands"]
    assert slot["instrument"] == "syn:ALPHA" and datetime.fromisoformat(slot["start"]) == start
    assert [m["instrument"] for m in final["missed_exits"]] == ["syn:BETA"]
    CHECKER["check_bars"](
        folder,
        json.loads((folder / "audit.json").read_bytes()),
        json.loads((folder / "report.json").read_bytes()),
        events,
        missing_slots=(("syn:ALPHA", 10), ("syn:BETA", 15)),
    )


def test_buy_execution_partial_and_limit():
    from collections import Counter

    order = dict(instrument="X", intent="i", payload=dict(side="BUY", quantity=4, limit="101"))
    fill = dict(
        instrument="X", intent="i", order="o", payload=dict(quantity=2, cumulative=2, price="100.1")
    )
    band = dict(lot=1, trading=True, buy_locked=False, tick=["decimal", "0.05"])
    row = dict(low="99", open="100", high="102")
    filled = Counter()
    check = CHECKER["check_execution"]
    check(fill, order, filled, band, row, 2)
    fill["payload"]["cumulative"] = 4
    check(fill, order, filled, band, row, 2)
    fill["payload"]["cumulative"] = 6
    with pytest.raises(ValueError, match="fill cumulative"):
        check(fill, order, filled, band, row, 2)
    fill["payload"]["cumulative"] = 2
    order["payload"]["limit"] = "100"
    with pytest.raises(ValueError, match="fill above limit"):
        check(fill, order, Counter(), band, row, 2)
    fill["payload"]["price"] = "100"
    with pytest.raises(ValueError, match="only touched"):
        check(fill, order, Counter(), band, dict(row, low="100"), 2)


def test_stop_bypass_with_refreshed_references(monkeypatch, tmp_path, feed):
    from trading.simulation.exchange import Exchange

    due = Exchange.due

    def bypass(self, instrument=None):
        for start, row, order in due(self, instrument):
            if order.trigger is not None:
                row = dict(row, trigger_end=start.isoformat())
            yield start, row, order

    monkeypatch.setattr(Exchange, "due", bypass)
    folder = tmp_path / "lock"
    _export_case(folder, feed, SOURCE, SOURCE.head)
    reject_resealed(folder, feed, "fill before trigger")


def test_partial_rms_with_refreshed_references(monkeypatch, tmp_path, feed):
    from trading.simulation.exchange import Exchange

    finalize = Exchange.finalize

    def partial(self, now):
        finalize(self, now)
        self.db.execute("UPDATE interventions SET quantity=2 WHERE quantity=4")

    monkeypatch.setattr(Exchange, "finalize", partial)
    folder = tmp_path / "rms"
    report = _export_case(folder, feed, SOURCE, SOURCE.head)
    assert report["open"] == {"syn:ALPHA": -2}
    reject_resealed(folder, feed, "RMS quantity")


@pytest.mark.parametrize(
    "edit,reason",
    [
        ("trigger", "fill before trigger"),
        ("late", "fill before working"),
        ("EXPIRED", "fill after terminal order"),
        ("CANCELLED", "fill after terminal order"),
        ("REJECTED", "fill after terminal order"),
        ("usage", "slot usage"),
        ("budget", "slot budget"),
    ],
)
def test_fill_window_and_volume(base_export, edit, reason):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    fill = next(e for e in events if e["kind"] == "FILL")
    order = next(e for e in events if e["kind"] == "ORDER" and e["order"] == fill["order"])
    end = datetime.fromisoformat(fill["effective_at"])
    if edit == "trigger":
        order["payload"]["trigger"] = "1"
    elif edit == "late":
        # Accepted exactly at the open but not working until one second later.
        order["at"] = (end - timedelta(minutes=1)).isoformat()
    elif edit in ("usage", "budget"):
        slot = next(
            e["payload"]
            for e in events
            if e["kind"] == "SLOT"
            and e["instrument"] == fill["instrument"]
            and e["payload"]["used"]
        )
        slot["used"] = 3 if edit == "usage" else 10000
    else:
        terminal = dict(order, at=fill["effective_at"], payload=dict(order["payload"], status=edit))
        if edit == "REJECTED":
            terminal["order"] = None
        events.append(terminal)
    with pytest.raises(ValueError, match=reason):
        CHECKER["check_bars"](
            folder,
            json.loads((folder / "audit.json").read_bytes()),
            json.loads((folder / "report.json").read_bytes()),
            events,
        )


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_stop_requires_prior_eligible_bar(side):
    start = datetime.fromisoformat("2026-01-06T03:52:00Z")
    minute = timedelta(minutes=1)
    evaluated = start + minute + timedelta(seconds=2)
    order = dict(
        at=(start - minute - timedelta(seconds=1)).isoformat(),
        payload=dict(side=side, trigger="100"),
    )
    event = dict(
        order="o",
        intent="i",
        evaluated_at=evaluated.isoformat(),
        at=(evaluated + minute).isoformat(),
    )
    bar = dict(high="100", low="100")
    tick = Fraction("0.05")

    def verify(valid):
        # A late delivery is valid if the evaluation preceded termination.
        CHECKER["check_eligibility"](
            event,
            order,
            start,
            {("order", "o"): evaluated + timedelta(seconds=1)},
            valid,
            timedelta(seconds=1),
        )

    verify([(start - minute, bar, tick)])
    with pytest.raises(ValueError, match="fill before trigger"):
        verify([(start - 2 * minute, bar, tick), (start, bar, tick)])
    missed = "99" if side == "BUY" else "101"
    with pytest.raises(ValueError, match="fill before trigger"):
        verify([(start - minute, dict(high=missed, low=missed), tick)])


def test_accepted_stop_cannot_lose_trigger(base_export):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    order = next(e for e in events if e["kind"] == "ORDER" and e["payload"]["trigger"])
    order["payload"]["trigger"] = None
    with pytest.raises(ValueError, match="accepted order differs from intent"):
        CHECKER["check_bars"](
            folder,
            json.loads((folder / "audit.json").read_bytes()),
            json.loads((folder / "report.json").read_bytes()),
            events,
        )


@pytest.mark.parametrize("delay_only", [False, True])
def test_missed_fill_with_refreshed_references(monkeypatch, tmp_path, feed, delay_only):
    from trading.simulation import exchange

    original = exchange.quote
    first = feed.dataset.sessions[-1].open_at + timedelta(minutes=4)

    def suppress(side, limit, bar, band, offset):
        if not delay_only or bar.start_at == first:
            return None, False
        return original(side, limit, bar, band, offset)

    monkeypatch.setattr(exchange, "quote", suppress)
    folder = tmp_path / "base"
    report = _export_case(folder, feed, SOURCE, SOURCE.head)
    assert report["result"] == "COMPLETE"
    assert report["trades"] == (4 if delay_only else 0)
    assert report["balance"]["equity"] == (Decimal("9976.04") if delay_only else 10000)
    reject_resealed(folder, feed, "missed fill")


def test_shifted_stop_with_refreshed_references(monkeypatch, tmp_path, feed):
    from trading.simulation.journal import Journal

    original = Journal.enqueue

    def shift(self, order):
        if order.purpose == "PROTECT" and order.instrument_id == "syn:ALPHA":
            order = order.model_copy(update={"trigger": order.trigger + Decimal("0.05")})
        return original(self, order)

    monkeypatch.setattr(Journal, "enqueue", shift)
    folder = tmp_path / "base"
    report = _export_case(folder, feed, SOURCE, SOURCE.head)
    assert report["balance"]["equity"] == Decimal("9976.04")
    reject_resealed(folder, feed, "protective terms")


@pytest.mark.parametrize(
    "field,value",
    [("quantity", 3), ("limit", "100.45"), ("side", "SELL"), ("trigger", None), ("remove", None)],
)
def test_protective_terms(base_export, field, value):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    report = json.loads((folder / "report.json").read_bytes())
    audit = json.loads((folder / "audit.json").read_bytes())
    _, bars = CHECKER["check_bars"](folder, audit, report, events)
    stop = next(
        e["intent"]
        for e in events
        if e["kind"] == "INTENT" and e["instrument"] == "syn:ALPHA" and e["payload"]["trigger"]
    )
    if field == "remove":
        events = [e for e in events if e["intent"] != stop]
    else:
        for e in events:
            if e["intent"] == stop and e["kind"] in ("ORDER", "INTENT"):
                e["payload"][field] = value
    reason = "missing protective order" if field == "remove" else "protective terms"
    with (
        closing(sqlite3.connect(folder / "engine.sqlite")) as db,
        pytest.raises(ValueError, match=reason),
    ):
        CHECKER["check_book"](events, report, db, audit, bars)


@pytest.mark.parametrize(
    "edit,reason",
    [
        ("omit", "missed fill"),
        ("partial", "missed fill"),
        ("capacity", "unsupported binding budget"),
        ("starts", "unsupported first_starts"),
    ],
)
def test_required_entries(base_export, edit, reason):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    report = json.loads((folder / "report.json").read_bytes())
    audit = json.loads((folder / "audit.json").read_bytes())
    fill = next(e for e in events if e["kind"] == "FILL")
    slot = next(
        e["payload"]
        for e in events
        if e["kind"] == "SLOT" and e["instrument"] == fill["instrument"] and e["payload"]["used"]
    )
    if edit == "starts":
        raw = json.loads(audit["session_payload"])
        dict(raw[2][1][2][1])["first_starts"][1].append(["sequence", []])
        audit["session_payload"] = json.dumps(raw)
    else:
        if edit == "partial":
            fill["payload"].update(quantity=-3, cumulative=3)
            slot["used"] = 3
        else:
            events = [e for e in events if e["trade"] != fill["trade"]]
            slot["used"] = 0
        if edit == "capacity":
            raw = json.loads(audit["session_payload"])
            dict(raw[2][1][2][1])["participation"][1] = "0.001"
            audit["session_payload"] = json.dumps(raw)
            # Remove all fills so the reported usage also fits this reduced budget.
            events = [e for e in events if e["kind"] != "FILL"]
            for e in events:
                if e["kind"] == "SLOT":
                    e["payload"]["used"] = 0
    with pytest.raises(ValueError, match=reason):
        CHECKER["check_bars"](folder, audit, report, events)


def test_venue_stop_type(base_export):
    folder, _ = base_export
    events = list(map(json.loads, (folder / "economic.jsonl").read_bytes().splitlines()))
    with closing(sqlite3.connect(":memory:")) as db:
        with closing(sqlite3.connect(folder / "venue.sqlite")) as source:
            source.backup(db)
        db.execute(
            "UPDATE orders SET body=json_set(body,'$.order_type','LIMIT') "
            "WHERE json_extract(body,'$.purpose')='PROTECT'"
        )
        with pytest.raises(ValueError, match="venue protective terms"):
            CHECKER["check_venue_stops"](db, events)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_first_required_stop_slot(side):
    start = datetime.fromisoformat("2026-01-06T03:50:00Z")
    minute = timedelta(minutes=1)
    cancel = start + 3 * minute
    order = dict(instrument="X", payload=dict(side=side, limit="100", trigger="100"))
    bar = dict(low="99", high="101")
    valid = [(start + n * minute, bar, Fraction("0.05")) for n in range(3)]

    def band(a, b, locked):
        return dict(
            instrument="X",
            published=["utc", start.isoformat()],
            effective=["utc", a.isoformat()],
            until=["utc", b.isoformat()],
            buy_locked=locked,
            sell_locked=locked,
        )

    bands = [band(start, start + 2 * minute, True), band(start + 2 * minute, cancel, False)]
    required = CHECKER["required_slot"]
    assert required(order, start, cancel, valid, bands) == start + 2 * minute
    assert required(order, start, cancel - timedelta(microseconds=1), valid, bands) is None
    assert required(order, start + 2 * minute, cancel, valid, bands) is None
