"""SYN-17. Seven-share entry capacity and re-entry timing."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.data.storage import FrozenFeed, publish_dataset

from . import close_intervention
from . import execution_costs as costs
from .accounting import exact
from .clock import MIN, first_bar
from .events import canonical
from .run import entry_id

STUDY = costs.STUDY.with_name("syn17.json")
PIN = "c9b7e1646352ea2c15b09a3dde53f90b82a36abf8587aa44f005672b84e8bb8a"
REGISTRATION = "5bd547e2091131b08d68efb78a2308a25bcf6a06"


def _volume(data, volume):
    at = data.sessions[-1].open_at + 4 * MIN
    targets = {(s, at) for s in costs.SYMBOLS}
    candles = []
    for bar in data.candles:
        key = (bar.instrument_id, bar.start_at)
        if key in targets:
            targets.remove(key)
            bar = bar.model_copy(update={"volume": volume})
        candles.append(bar)
    if targets:
        raise ValueError("Missing entry minute")
    return replace(data, candles=tuple(candles))


def _venue(replay, intent):
    row = replay.j.venue.db.execute(
        "SELECT accepted,working,cancel_at,filled,sealed FROM orders WHERE intent=?", (intent,)
    ).fetchone()
    if row is None:
        return None
    accepted, working, end = map(datetime.fromisoformat, row[:3])
    candidate = first_bar(replay.session, working)
    eligible = first_bar(replay.session, working, cancel=end)
    ttl = working + timedelta(microseconds=replay.spec.ttl_us)
    cutoff = replay.clock.deadlines(replay.session)[0]
    outcome = "UNEXPLAINED"
    if row["filled"]:
        outcome = "FILLED"
    elif (
        row["sealed"]
        and candidate
        and eligible is None
        and end == replay.clock.cancel_effective(min(ttl, cutoff))
    ):
        outcome = "CUTOFF_NO_FULL_BAR" if cutoff < ttl else "TTL_NO_FULL_BAR"
    return dict(
        intent=intent,
        accepted=accepted,
        working=working,
        entry_cutoff=cutoff,
        ttl_deadline=ttl,
        first_bar=candidate,
        eligible_bar=eligible,
        cancel_fence=end,
        filled=row["filled"],
        sealed=bool(row["sealed"]),
        outcome=outcome,
    )


def _trace(replay, result):
    start = replay.session.open_at
    trace = {}
    for symbol in costs.SYMBOLS:
        fills = [f for f in result["executions"] if f["symbol"] == symbol]
        exits = [datetime.fromisoformat(f["start"]) for f in fills if f["purpose"] != "ENTRY"]
        if not exits:
            raise ValueError("Missing exit")
        attempts = []
        for proposal, signal, verdict in replay.j.db.execute(
            """SELECT proposal,signal,verdict FROM decisions
               WHERE json_extract(proposal,'$.instrument_id')=?
               AND json_extract(proposal,'$.action') IN ('OPEN_LONG','OPEN_SHORT')
               ORDER BY json_extract(verdict,'$.at'),signal""",
            (symbol,),
        ):
            p, v = json.loads(proposal), json.loads(verdict)
            attempts.append(
                dict(
                    at=datetime.fromisoformat(v["at"]),
                    action=p["action"],
                    allowed=v["allowed"],
                    reason=v["reason"],
                    signal=signal,
                )
            )
        post = [a for a in attempts if a["at"] >= min(exits) + MIN]
        if not attempts or not post:
            raise ValueError("Missing opening signal")
        for a in (attempts[0], post[0]):
            a["venue"] = _venue(replay, entry_id(result["experiment"], a["signal"]))
        trace[symbol] = dict(
            initial=attempts[0],
            exit_minute=(min(exits) - start) // MIN,
            reentry=post[0],
            later_verdicts=[a["reason"] for a in post[1:]],
        )
    return trace


def _expected_reentry(venue, split):
    if not split:
        return venue["filled"] == 7 and venue["outcome"] == "FILLED"
    return (
        venue["outcome"] == "CUTOFF_NO_FULL_BAR"
        and venue["sealed"]
        and venue["filled"] == 0
        and venue["eligible_bar"] is None
        and venue["first_bar"] == venue["entry_cutoff"]
        and venue["working"] < venue["entry_cutoff"] < venue["ttl_deadline"]
    )


def _check(rows, start):
    issues = []
    first = {}
    if len({r.get("run_id") for r in rows if "run_id" in r}) != 9:
        issues.append("INCOMPLETE_OR_DUPLICATE")
    for row in rows:
        if "trace" not in row:
            continue
        flags = row["findings"] = costs._incident_flags(row)
        n = row["volume"] // 10
        split = n < 7
        for symbol, t in row["trace"].items():
            a, b = t["initial"], t["reentry"]
            key = (a["at"], a["action"])
            if key != first.setdefault(symbol, key):
                flags.append(f"OPEN_CHANGED_{symbol}")
            fills = [
                (f["order"], (datetime.fromisoformat(f["start"]) - start) // MIN, f["quantity"])
                for f in row["executions"]
                if f["symbol"] == symbol and f["purpose"] == "ENTRY"
            ]
            initial = a["venue"]
            if not a["allowed"] or not initial or initial["filled"] != 7:
                flags.append(f"INITIAL_ORDER_{symbol}")
                continue
            expected = [(initial["intent"], 4, n)]
            venue = b["venue"]
            if split:
                expected.append((initial["intent"], 5, 7 - n))
            elif venue:
                expected.append((venue["intent"], 8, 7))
            if fills != expected or t["exit_minute"] != (7 if split else 6):
                flags.append(f"TIMING_{symbol}")
            authorized = b["allowed"] and b["reason"] == "AUTHORIZED" and venue is not None
            if not authorized or not _expected_reentry(venue, split):
                flags.append(f"REENTRY_{symbol}")
    return issues


@exact
def run(commit):
    spec = close_intervention._load(STUDY, PIN)
    if spec["parent_sha256"] != close_intervention.PIN:
        raise ValueError("Unexpected parent")
    _, study, _, data, _ = close_intervention._feeds()
    rows = []
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for volume in spec["volumes"]:
            feed = FrozenFeed(publish_dataset(root / f"feed-{volume}", _volume(data, volume)))
            for offset in study["venue_adverse_ticks"]:
                scenario = costs._scenario(feed, commit, study, spec["cap"], offset)
                row = dict(volume=volume, offset_ticks=offset, manifest=feed.digest)
                try:
                    row.update(
                        costs._replay(
                            root / f"case-{volume}-{offset}", feed, scenario, trace=_trace
                        )
                    )
                except ValueError:
                    row["error"] = "REPLAY_OR_TRACE_FAILED"
                rows.append(row)
    issues = _check(rows, data.sessions[-1].open_at)
    if len({r["manifest"] for r in rows}) != 3:
        issues.append("FEED_IDENTITY")
    passed = not issues and not any(r.get("findings") for r in rows)
    return json.loads(
        canonical(
            dict(
                study=spec["study"],
                registration_sha256=PIN,
                registration_commit=REGISTRATION,
                commit=commit,
                mode=spec["mode"],
                selection="NONE",
                trading_authorized=False,
                findings=issues,
                cases=rows,
                status="RECONCILED" if passed else "REVIEW",
            )
        )
    )
