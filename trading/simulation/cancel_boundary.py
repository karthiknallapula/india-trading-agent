"""SYN-18. Check partial entry matching at the effective cancellation instant."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset

from . import close_intervention, reentry
from . import execution_costs as costs
from .accounting import exact
from .clock import MIN
from .events import canonical

STUDY = costs.STUDY.with_name("syn18.json")
PIN = "a2d2c03fb01f278f94115393ebe68d091545110ec308c47370e74505c33d6557"
REGISTRATION = "92b9dbedc8aeff3d578f9ec73a53aa66646eb717"


def _scenario(base, ttl):
    scenario = replace(base, market=base.market.model_copy(update={"entry_ttl_us": ttl}))
    return replace(
        scenario,
        run=base.run.model_copy(update={"ttl_us": ttl, "venue_profile": scenario.profiles()[2]}),
    )


def _trace(replay, result):
    trace = {}
    venue = replay.j.venue.db
    for symbol in costs.SYMBOLS:
        first = venue.execute(
            """SELECT intent,working,cancel_at,filled,sealed,json_extract(body,'$.quantity')
            FROM orders WHERE json_extract(body,'$.instrument_id')=?
            AND json_extract(body,'$.purpose')='ENTRY' ORDER BY seq LIMIT 1""",
            (symbol,),
        ).fetchone()
        if not first:
            raise ValueError("Missing initial order")
        intent, working, cancel, filled, sealed, qty = first
        status, posted, reserved = replay.j.db.execute(
            "SELECT status,filled,reserved FROM outbox WHERE intent=?", (intent,)
        ).fetchone()
        deliveries = [
            dict(
                start=datetime.fromisoformat(s),
                evaluated=datetime.fromisoformat(e),
                due=datetime.fromisoformat(d),
                quantity=q,
                acknowledged=bool(a),
            )
            for s, e, d, q, a in venue.execute(
                "SELECT start,evaluated,due,qty,acknowledged FROM deliveries "
                "WHERE intent=? ORDER BY seq",
                (intent,),
            )
        ]
        trace[symbol] = dict(
            intent=intent,
            working=datetime.fromisoformat(working),
            cancel_at=datetime.fromisoformat(cancel),
            quantity=qty,
            filled=filled,
            sealed=bool(sealed),
            status=status,
            posted=posted,
            reserved=reserved,
            deliveries=deliveries,
        )
    return trace


def _check(order, start, delta_us):
    end = start + 6 * MIN
    expected = [(start + 4 * MIN, 4)]
    if delta_us >= 0:
        expected.append((start + 5 * MIN, 3))
    flags = []
    if order["working"] != start + 3 * MIN + timedelta(seconds=4) or order[
        "cancel_at"
    ] != end + timedelta(microseconds=delta_us):
        flags.append("FENCE")
    deliveries = order["deliveries"]
    if [(d["start"], d["quantity"]) for d in deliveries] != expected:
        flags.append("FILL_PATH")
    for d in deliveries:
        evaluated = d["start"] + MIN + timedelta(seconds=2)
        if not d["acknowledged"] or d["evaluated"] != evaluated or d["due"] != evaluated:
            flags.append("DELIVERY")
            break
    total = sum(q for _, q in expected)
    status = "FILLED" if total == 7 else "CANCELLED"
    if not (
        order["sealed"]
        and order["quantity"] == 7
        and order["filled"] == order["posted"] == total
        and order["status"] == status
        and order["reserved"] == 0
    ):
        flags.append("FINAL_STATE")
    return flags


@exact
def run(commit):
    spec = close_intervention._load(STUDY, PIN)
    parent = close_intervention._load(reentry.STUDY, spec["parent_sha256"])
    if parent["parent_sha256"] != close_intervention.PIN:
        raise ValueError("Unexpected parent")
    _, study, _, data, _ = close_intervention._feeds()
    start = data.sessions[-1].open_at
    rows = []
    with TemporaryDirectory() as folder:
        root = Path(folder)
        feed = FrozenFeed(publish_dataset(root / "feed", data))
        for ttl in spec["ttl_us"]:
            delta = ttl - 175_000_000
            for offset in study["venue_adverse_ticks"]:
                base = costs._scenario(feed, commit, study, parent["cap"], offset)
                row = dict(
                    ttl_us=ttl, cancel_minus_bar_end_us=delta, offset_ticks=offset, findings=[]
                )
                try:
                    row.update(
                        costs._replay(
                            root / f"case-{ttl}-{offset}", feed, _scenario(base, ttl), trace=_trace
                        )
                    )
                except ValueError:
                    row["findings"].append("REPLAY_OR_TRACE_FAILED")
                else:
                    row["findings"].extend(costs._incident_flags(row))
                    for symbol in costs.SYMBOLS:
                        if costs._entry_total(row, symbol) != (4 if delta < 0 else 7):
                            row["findings"].append(f"{symbol}:ENTRY_TOTAL")
                        flags = _check(row["trace"][symbol], start, delta)
                        row["findings"].extend(f"{symbol}:{flag}" for flag in flags)
                rows.append(row)
    issues = []
    if len({r["run_id"] for r in rows if "run_id" in r}) != 9:
        issues.append("INCOMPLETE_OR_DUPLICATE")
    passed = not issues and not any(r["findings"] for r in rows)
    return json.loads(
        canonical(
            dict(
                study=spec["study"],
                registration_sha256=PIN,
                registration_commit=REGISTRATION,
                commit=commit,
                manifest=feed.digest,
                bar_end=start + 6 * MIN,
                mode=spec["mode"],
                selection="NONE",
                trading_authorized=False,
                findings=issues,
                cases=rows,
                status="RECONCILED" if passed else "REVIEW",
            )
        )
    )
