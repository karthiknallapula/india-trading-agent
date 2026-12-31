"""SYN-1. Isolated M1 replays over growing fictional session histories."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_HALF_UP, Context, Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import SESSION, generate_session
from trading.domain import SessionKind, SourceKind
from trading.domain.common import Model

from .accounting import exact
from .events import Fill, Posting, canonical, parse_line
from .provenance import GitID
from .replay import Session, paired
from .report import session_bars


class Plan(Model):
    recipe: Literal["syn-1-v1"] = "syn-1-v1"
    mode: Literal["SYNTHETIC_ONLY"] = "SYNTHETIC_ONLY"
    capital: Literal["RESET_DAILY"] = "RESET_DAILY"
    commit: GitID
    sessions: int = Field(default=3, ge=2, le=20)
    seed: int = Field(default=42, ge=0, lt=2**32)
    fees: Literal["A", "B"] = "A"


@exact
def _shift(row, sid, shift, jump):
    context = row.context.model_copy(
        update=dict(
            session_id=sid,
            trace_id=f"{sid}-{row.context.trace_id}",
            recorded_at=row.context.recorded_at + shift,
        )
    )
    return row.model_copy(
        update=dict(
            context=context,
            start_at=row.start_at + shift,
            end_at=row.end_at + shift,
            available_at=row.available_at + shift,
            open=row.open + jump,
            high=row.high + jump,
            low=row.low + jump,
            close=row.close + jump,
        )
    )


def _dated_session(base, day):
    if day == base.trade_date:
        return base
    shift = day - base.trade_date
    times = dict(open_at=base.open_at + shift, close_at=base.close_at + shift)
    segment = base.segments[0].model_copy(update=times)
    return base.model_copy(
        update=dict(session_id=f"syn1-{day}", trade_date=day, segments=(segment,), **times)
    )


def _calendar(previous, session):
    """Declare skipped weekend dates so the scanner can resolve the prior session."""
    day = previous.trade_date + timedelta(days=1)
    while day < session.trade_date:
        if day.weekday() < 5:
            raise ValueError("Missing synthetic weekday")
        yield session.model_copy(
            update=dict(
                session_id=f"closed-{day}",
                trade_date=day,
                kind=SessionKind.NON_TRADING,
                open_at=None,
                close_at=None,
                segments=(),
            )
        )
        day += timedelta(days=1)
    yield session


def _prefixes(plan, *, shocks=True):
    data = generate_session(plan.seed)
    base = data.sessions[-1]
    rows = [c for c in data.candles if c.context.session_id == base.session_id]
    yield data
    day = base.trade_date
    for index in range(1, plan.sessions):
        day += timedelta(days=3 if day.weekday() == 4 else 1)
        shift = day - base.trade_date
        session = _dated_session(base, day)
        sid = session.session_id
        # A temporary shock leaves the next day's reference prices unchanged.
        shock = Decimal("1.00") if index % 2 else Decimal("-1.00")
        candles = tuple(
            _shift(
                c,
                sid,
                shift,
                shock
                if shocks
                and c.instrument_id == "syn:ALPHA"
                and timedelta(minutes=11) <= c.start_at - base.open_at < timedelta(minutes=20)
                else 0,
            )
            for c in rows
        )
        data = replace(
            data,
            sessions=(*data.sessions, *_calendar(data.sessions[-1], session)),
            candles=(*data.candles, *candles),
        )
        yield data


@exact
def fee_sensitivity(gross: Decimal, raw: Decimal, fixed: Decimal, multiplier: Decimal):
    """Reprice a fixed path. Scale variable costs before the single session rounding."""
    if (
        not all(isinstance(x, Decimal) and x.is_finite() for x in (gross, raw, fixed, multiplier))
        or min(raw, fixed, multiplier) < 0
    ):
        raise ValueError("Invalid fee stress inputs")
    fees = (raw * multiplier).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP, context=Context(prec=80)
    )
    return fees, gross - fees - fixed


@exact
def _reconcile(report, economic, policy, session):
    """Reprice filled orders separately from the journal's incremental postings."""
    balance = report["balance"]
    episodes = report["episodes"]
    if (
        report["result"] != "COMPLETE"
        or report["fee_status"] != "FINAL"
        or not balance["finalized"]
        or report["open"]
        or report["issues"]
        or report["qualifiers"]
        or report.get("controls")
        or any(e["closed"] != 1 for e in episodes)
    ):
        raise ValueError("Unsettled session")
    schedule = policy.select(session.trade_date, session.open_at)
    pending = {}
    charges = []
    trades = set()
    positions = Counter()
    turnover = Counter()
    gross = Decimal(0)
    for line in economic.splitlines(keepends=True):
        event = parse_line(line)
        fill = event.payload
        if isinstance(fill, Posting):
            if event.trade is None:
                if event.order is not None or event.instrument is not None or len(fill.costs) != 1:
                    raise ValueError("Invalid session charge")
                kind, amount = fill.costs[0]
                if fill.cash != -amount:
                    raise ValueError("Invalid session cash")
                charges.append((kind, amount))
            elif pending.pop(event.trade, None) != (
                event.order,
                event.instrument,
                fill.costs,
                fill.cash,
            ):
                raise ValueError("Fill posting mismatch")
            continue
        if not isinstance(fill, Fill):
            continue
        if not event.trade or event.trade in trades or not event.order:
            raise ValueError("Invalid fill identity")
        trades.add(event.trade)
        positions[event.instrument] += fill.quantity
        gross -= fill.quantity * fill.price
        side = "BUY" if fill.quantity > 0 else "SELL"
        value = abs(fill.quantity) * fill.price
        costs = schedule.delta(side, value, turnover[event.order, side])
        cash = -fill.quantity * fill.price - sum(v for _, v in costs)
        pending[event.trade] = (event.order, event.instrument, costs, cash)
        turnover[event.order, side] += value
    if not trades:
        raise ValueError("Paired synthetic session produced no fills")
    raw = sum((schedule.cost(side, value) for (_, side), value in turnover.items()), Decimal(0))
    fees, net = fee_sensitivity(gross, raw, policy.fixed, Decimal(1))
    expected = [("FIXED", policy.fixed)] if policy.fixed else []
    expected.append(("ROUNDING", fees - raw))
    if pending or charges != expected:
        raise ValueError("Incomplete fill postings or incorrect session charges")
    if (
        any(positions.values())
        or len(trades) != report["trades"]
        or gross != balance["realized"]
        or fees != balance["fees"]
        or policy.fixed != balance["fixed"]
        or policy.opening + net != balance["cash"]
        or balance["cash"] != balance["equity"]
        or sum(Decimal(e["gross_realized"]) for e in episodes) != gross
        or sum(Decimal(e["net"]) for e in episodes) != gross - raw
    ):
        raise ValueError("Session reconciliation failed")
    return dict(
        fills=len(trades),
        episodes=len(episodes),
        gross=gross,
        fees=fees,
        fixed=policy.fixed,
        net=net,
    )


def _day(folder, data, plan, *, expected_spec=None):
    if (
        data.source.kind != SourceKind.SYNTHETIC
        or data.source.generator_version != SESSION
        or data.source.seed != plan.seed
    ):
        raise ValueError("Unexpected synthetic source")
    folder.mkdir()
    feed = FrozenFeed(publish_dataset(folder / "input", data))
    scenario = paired(feed, plan.commit, fees=plan.fees)
    if expected_spec is not None and scenario.run != expected_spec:
        raise ValueError("Frozen run specification changed")
    with closing(Session(folder / "ledger", feed, scenario)) as replay:
        report = replay.play()
        files = {
            "spec.json": canonical(replay.spec.model_dump(mode="json")),
            "report.json": canonical(report),
            "bars.json": session_bars(replay),
            "economic.jsonl": b"".join(replay.j.stores.lines()),
            "recovery.jsonl": b"".join(replay.j.stores.lines("recovery")),
        }
        metrics = _reconcile(report, files["economic.jsonl"], scenario.policy, replay.session)
    for name, content in files.items():
        (folder / name).write_bytes(content)
    return dict(
        day=folder.name,
        manifest=feed.digest,
        run_id=report["run_id"],
        opening=scenario.policy.opening,
        closing=report["balance"]["cash"],
        metrics=metrics,
        sha256={k: sha256(v).hexdigest() for k, v in files.items()},
    )


def _new_root(root: Path):
    if root.drive.startswith("\\\\") or any(
        p.name.casefold() == "indiatradingagent" or p.is_symlink() or p.is_junction()
        for p in (root, *root.parents)
    ):
        raise ValueError("Use a fresh local directory outside private storage")
    root.mkdir(parents=True, exist_ok=False)


def run(root: Path, plan: Plan):
    plan = Plan.model_validate(plan)
    return _execute(root, plan, _prefixes(plan))


@exact
def _execute(root, plan, datasets, *, world_digest=None):
    _new_root(root)
    raw = canonical(plan.model_dump(mode="json"))
    (root / "plan.json").write_bytes(raw)
    days = []
    for data in datasets:
        day = data.sessions[-1].trade_date.isoformat()
        if days and day <= days[-1]["day"]:
            raise ValueError("Non-increasing session date")
        days.append(_day(root / day, data, plan))
    if len(days) != plan.sessions:
        raise ValueError("Incomplete session series")
    totals = {key: sum(d["metrics"][key] for d in days) for key in days[0]["metrics"]}
    summary = dict(
        mode=plan.mode,
        capital=plan.capital,
        status="COMPLETE",
        plan_sha256=sha256(raw).hexdigest(),
        sessions=days,
        totals=totals,
    )
    if world_digest is not None:
        summary["world_sha256"] = world_digest
    pending = root / "summary.tmp"
    pending.write_bytes(canonical(summary))
    pending.replace(root / "summary.json")
    return summary


def _arguments(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--sessions", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--fees", choices=("A", "B"), default="A")
    args = vars(parser.parse_args())
    root = args.pop("root")
    return root, Plan(**args)


def main():
    result = run(*_arguments(__doc__))
    print(
        canonical(
            dict(mode=result["mode"], sessions=len(result["sessions"]), totals=result["totals"])
        ).decode(),
        end="",
    )


if __name__ == "__main__":
    main()
