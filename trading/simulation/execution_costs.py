"""SYN-14 and SYN-15. Registered full replays for fictional size and adverse-fill scenarios."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import TICK, generate_session

from .accounting import exact
from .events import Decision, canonical, parse_line
from .multisession import _reconcile
from .replay import Session, paired

STUDY = Path(__file__).resolve().parents[2] / "studies/syn14.json"
PIN = "0490ec323b03b917f64b4cf2db79870701fb3816abc38c92fbd8ef74f0938504"
REGISTRATION = "8a89926a45452cee95350229a264c02f903d72eb"
CONTROL = STUDY.with_name("syn15.json")
CONTROL_PIN = "6a76d36536b95231f1f1b512e81043a33d25a8b74006489a64df2ae07ce94b18"
CONTROL_REGISTRATION = "cd795045e282b22167bceccf264460ab9077483c"
SYMBOLS = ("syn:ALPHA", "syn:BETA")


def _fixture(study, *, restore_close=False):
    data = generate_session(study["seed"])
    start = data.sessions[-1].open_at
    candles = []
    for c in data.candles:
        minute = (c.start_at - start) // timedelta(minutes=1)
        if minute in (4, 5):
            ticks = study["entry_improvement_ticks"]
        elif 11 <= minute < 20:
            ticks = -study["exit_move_ticks"]
        else:
            candles.append(c)
            continue
        delta = ticks * TICK * (1 if c.instrument_id == SYMBOLS[0] else -1)
        fields = {k: getattr(c, k) + delta for k in ("open", "high", "low", "close")}
        if restore_close and minute in (4, 5):
            fields.update(
                close=c.close, high=max(fields["high"], c.close), low=min(fields["low"], c.close)
            )
        if minute == 4:
            fields["volume"] = study["first_entry_volume"]
        candles.append(c.model_copy(update=fields))
    return replace(data, candles=tuple(candles))


def _scenario(feed, commit, study, cap, offset):
    base = paired(feed, commit, fees=study["fees"])
    limits = base.limits.model_copy(
        update=dict(quantity=cap, offset_ticks=study["exit_limit_offset_ticks"])
    )
    market = base.market.model_copy(update=dict(offset_ticks=offset))
    scenario = replace(base, limits=limits, market=market)
    risk, fees, venue = scenario.profiles()
    run = base.run.model_copy(update=dict(risk_profile=risk, fee_profile=fees, venue_profile=venue))
    return replace(scenario, run=run)


def _replay(folder, feed, scenario, *, trace=None):
    with closing(Session(folder, feed, scenario)) as replay:
        report = replay.play()
        stream = b"".join(replay.j.stores.lines())
        metrics = _reconcile(report, stream, scenario.policy, replay.session)
        signals = [
            dict(at=e.at, symbol=e.instrument, action=e.payload.action)
            for e in map(parse_line, stream.splitlines(keepends=True))
            if isinstance(e.payload, Decision) and e.payload.signal
        ]
        entries = dict.fromkeys(SYMBOLS, 0)
        orders = {}
        fills = []
        for symbol, purpose, side, intent, start, qty, price, clamped in replay.j.venue.db.execute(
            """SELECT json_extract(body,'$.instrument_id'), json_extract(body,'$.purpose'),
                      json_extract(body,'$.side'), intent, start, qty, price, clamped
               FROM deliveries JOIN orders USING(intent) JOIN allocations USING(trade)
               ORDER BY deliveries.seq"""
        ):
            if purpose == "ENTRY":
                entries[symbol] += qty
                orders[intent] = orders.get(intent, 0) + 1
            fills.append(
                dict(
                    symbol=symbol,
                    purpose=purpose,
                    order=intent,
                    side=side,
                    start=start,
                    quantity=qty,
                    price=price,
                    clamped=bool(clamped),
                )
            )
        if len(fills) != metrics["fills"]:
            raise ValueError("Missing allocation evidence")
        result = dict(
            run_id=report["run_id"],
            experiment=scenario.run.experiment,
            economic_sha256=sha256(stream).hexdigest(),
            entries=entries,
            split_entries=sum(n > 1 for n in orders.values()),
            clamped_fills=sum(f["clamped"] for f in fills),
            incidents=report["incidents"],
            metrics=metrics,
            executions=fills,
            signals=signals,
        )
        if trace is not None:
            result["trace"] = trace(replay, result)
        return result


def _incident_flags(row):
    # Retrospective audit check. These fixtures expect no execution incidents.
    return [] if row.get("incidents") == [] else ["UNEXPECTED_INCIDENTS"]


def _entry_total(row, symbol):
    return sum(
        f["quantity"]
        for f in row["executions"]
        if f["purpose"] == "ENTRY" and f["symbol"] == symbol
    )


def _path(row):
    return [
        (f["symbol"], f["purpose"], f["side"], f["start"], f["quantity"]) for f in row["executions"]
    ]


def _compare(rows):
    complete = [r for r in rows if "metrics" in r]
    issues = []
    if len(complete) != 9:
        issues.append("INCOMPLETE_GRID")
    if any(
        len({row[key] for row in complete}) != len(complete) for key in ("run_id", "experiment")
    ):
        issues.append("DUPLICATE_IDENTITY")
    if not any(r["split_entries"] for r in complete):
        issues.append("NO_PARTIAL_ENTRY")
    if not any(r["clamped_fills"] for r in complete):
        issues.append("NO_CLAMPED_FILL")
    baseline = {}
    previous = {}
    for row in complete:
        flags = row["findings"] = _incident_flags(row)
        cap = row["cap"]
        metrics = row["metrics"]
        if metrics["episodes"] != 2:
            flags.append("EPISODE_COUNT")
        if metrics["gross"] > previous.get(cap, metrics["gross"]):
            flags.append("GROSS_INCREASED")
        previous[cap] = metrics["gross"]
        if row["offset_ticks"] == 0:
            baseline[cap] = row
        if cap not in baseline:
            flags.append("MISSING_BASELINE")
            continue
        base = baseline[cap]
        row["same_fill_path"] = _path(row) == _path(base)
        if row["entries"] != base["entries"]:
            flags.append("ENTRY_QUANTITY_CHANGED")
        for key in ("gross", "fees", "net"):
            row[key + "_change"] = metrics[key] - base["metrics"][key]
    return issues


def _check_control(rows, start):
    reference = None
    for row in rows:
        if "metrics" not in row:
            continue
        flags = row["findings"]
        if reference is None:
            reference = row["signals"]
        if not reference or row["signals"] != reference:
            flags.append("SIGNAL_PATH")
        if not row.get("same_fill_path"):
            flags.append("FILL_PATH")
        counts = row["entry_orders"] = {}
        exits = []
        for symbol in SYMBOLS:
            fills = [f for f in row["executions"] if f["symbol"] == symbol]
            entries = [f for f in fills if f["purpose"] == "ENTRY"]
            counts[symbol] = len({f["order"] for f in entries})
            if counts[symbol] != 1 or sum(f["quantity"] for f in entries) != row["cap"]:
                flags.append(f"ENTRY_MISMATCH_{symbol}")
            times = [datetime.fromisoformat(f["start"]) for f in fills if f["purpose"] != "ENTRY"]
            if not times or min(times) < start + timedelta(minutes=11):
                flags.append(f"EXIT_TIMING_{symbol}")
            exits.extend(times)
        if exits:
            row["first_exit_minute"] = (min(exits) - start) // timedelta(minutes=1)


def _grid(study, data, commit):
    rows = []
    with TemporaryDirectory() as folder:
        root = Path(folder)
        feed = FrozenFeed(publish_dataset(root / "feed", data))
        for cap, offset in product(study["quantity_caps"], study["venue_adverse_ticks"]):
            scenario = _scenario(feed, commit, study, cap, offset)
            row = dict(cap=cap, offset_ticks=offset)
            try:
                row.update(_replay(root / f"case-{cap}-{offset}", feed, scenario))
            except ValueError:
                row["error"] = "REPLAY_OR_RECONCILIATION_FAILED"
            rows.append(row)
    return rows, feed.digest


@exact
def run(commit, *, control=False):
    raw = STUDY.read_bytes()
    if sha256(raw).hexdigest() != PIN:
        raise ValueError("Changed SYN-14 registration")
    study = json.loads(raw)
    registration = study
    if control:
        spec = CONTROL.read_bytes()
        if sha256(spec).hexdigest() != CONTROL_PIN:
            raise ValueError("Changed SYN-15 registration")
        registration = json.loads(spec)
        if registration["parent_sha256"] != PIN:
            raise ValueError("Unexpected parent study")
    data = _fixture(study, restore_close=control)
    rows, manifest = _grid(study, data, commit)
    issues = _compare(rows)
    if control:
        _check_control(rows, data.sessions[-1].open_at)
    passed = not issues and not any(row.get("findings") for row in rows)
    result = dict(
        study=registration["study"],
        registration_sha256=CONTROL_PIN if control else PIN,
        registration_commit=CONTROL_REGISTRATION if control else REGISTRATION,
        commit=commit,
        manifest=manifest,
        mode=study["mode"],
        trading_authorized=False,
        selection="NONE",
        status="RECONCILED" if passed else "REVIEW",
        findings=issues,
        cases=rows,
    )
    return json.loads(canonical(result))
