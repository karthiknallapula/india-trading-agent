"""SYN-14. Registered full replays for fictional size and adverse-fill scenarios."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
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
SYMBOLS = ("syn:ALPHA", "syn:BETA")


def _fixture(study):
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


def _replay(folder, feed, scenario):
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
        return dict(
            run_id=report["run_id"],
            experiment=scenario.run.experiment,
            economic_sha256=sha256(stream).hexdigest(),
            entries=entries,
            split_entries=sum(n > 1 for n in orders.values()),
            clamped_fills=sum(f["clamped"] for f in fills),
            metrics=metrics,
            executions=fills,
            signals=signals,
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
        flags = row["findings"] = []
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


@exact
def run(commit):
    raw = STUDY.read_bytes()
    if sha256(raw).hexdigest() != PIN:
        raise ValueError("Changed SYN-14 registration")
    study = json.loads(raw)
    rows = []
    with TemporaryDirectory() as folder:
        root = Path(folder)
        feed = FrozenFeed(publish_dataset(root / "feed", _fixture(study)))
        for cap, offset in product(study["quantity_caps"], study["venue_adverse_ticks"]):
            scenario = _scenario(feed, commit, study, cap, offset)
            row = dict(cap=cap, offset_ticks=offset)
            try:
                row.update(_replay(root / f"case-{cap}-{offset}", feed, scenario))
            except ValueError:
                row["error"] = "REPLAY_OR_RECONCILIATION_FAILED"
            rows.append(row)
    issues = _compare(rows)
    passed = not issues and not any(row.get("findings") for row in rows)
    result = dict(
        study=study["study"],
        registration_sha256=PIN,
        registration_commit=REGISTRATION,
        commit=commit,
        manifest=feed.digest,
        mode=study["mode"],
        trading_authorized=False,
        selection="NONE",
        status="RECONCILED" if passed else "REVIEW",
        findings=issues,
        cases=rows,
    )
    return json.loads(canonical(result))
