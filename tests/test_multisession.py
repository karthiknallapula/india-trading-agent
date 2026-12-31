import json
import socket
import subprocess
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

import pytest

from trading.data import private_store
from trading.domain import SessionKind
from trading.research.scanner import _prior
from trading.simulation import multisession as syn
from trading.simulation.events import canonical, parse_line

PLAN = syn.Plan(commit="a" * 40, sessions=2)


@pytest.mark.parametrize(
    "update",
    [
        {"commit": "HEAD"},
        {"seed": True},
        {"sessions": 1},
        {"sessions": 21},
        {"fees": "OFF"},
        {"mode": "LIVE"},
        {"capital": "CARRY"},
    ],
)
def test_invalid_plan_creates_nothing(tmp_path, update):
    with pytest.raises(ValueError):
        syn.run(tmp_path / "bad", PLAN.model_copy(update=update))
    assert not list(tmp_path.iterdir())


def test_only_growing_history():
    short = list(syn._prefixes(PLAN))
    extended = list(syn._prefixes(syn.Plan(commit=PLAN.commit, sessions=20)))
    assert extended[:2] == short
    for i, data in enumerate(extended):
        session = data.sessions[-1]
        trading = [s for s in data.sessions if s.kind != SessionKind.NON_TRADING]
        assert len(trading) == i + 2
        assert _prior(data.sessions, session) == trading[-2]
        assert session.trade_date.weekday() < 5
        assert max(c.end_at for c in data.candles) == session.close_at
        if i:
            prior = extended[i - 1]
            assert data.sessions[: len(prior.sessions)] == prior.sessions
            skipped = data.sessions[len(prior.sessions) : -1]
            assert len(skipped) == (2 if session.trade_date.weekday() == 0 else 0)
            for offset, closed in enumerate(skipped, 1):
                assert closed.kind == SessionKind.NON_TRADING
                assert closed.trade_date == prior.sessions[-1].trade_date + timedelta(days=offset)
                assert not closed.segments
            assert data.candles[:-48] == prior.candles
            for row in data.candles[-48:]:
                assert row.context.session_id == session.session_id
                assert (
                    row.context.recorded_at == row.available_at == row.end_at + timedelta(seconds=2)
                )


def test_monday_replays_both_legs_after_weekend(tmp_path):
    summary = syn.run(tmp_path / "weekend", syn.Plan(commit=PLAN.commit, sessions=5))
    days = summary["sessions"]
    assert [d["day"] for d in days] == [
        "2026-01-06",
        "2026-01-07",
        "2026-01-08",
        "2026-01-09",
        "2026-01-12",
    ]
    for day in days:
        assert day["metrics"]["fills"] == 4
        assert day["metrics"]["episodes"] == 2
    assert summary["totals"]["fills"] == 20


def test_failed_day_never_completes_or_resumes(tmp_path, monkeypatch):
    root = tmp_path / "incomplete"

    def fail(folder, data, plan):
        if len(data.sessions) == 3:
            raise ValueError("Day two failed")
        return dict(day=folder.name)

    monkeypatch.setattr(syn, "_day", fail)
    with pytest.raises(ValueError, match="Day two"):
        syn.run(root, PLAN)
    assert not (root / "summary.json").exists()
    with pytest.raises(FileExistsError):
        syn.run(root, PLAN)


def test_offline_repeat_and_future_shock(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("external access during replay")

    for module, attr in ((socket, "socket"), (subprocess, "Popen"), (private_store, "directory")):
        monkeypatch.setattr(module, attr, forbidden)
    a, b = tmp_path / "first", tmp_path / "again"
    summary = syn.run(a, PLAN)
    assert syn.run(b, PLAN) == summary
    assert (
        (a / "summary.json").read_bytes() == (b / "summary.json").read_bytes() == canonical(summary)
    )
    assert sha256((a / "plan.json").read_bytes()).hexdigest() == summary["plan_sha256"]
    first, last = summary["sessions"]
    assert first["opening"] == last["opening"] == 10000
    assert first["closing"] == Decimal("9976.04")
    assert first["metrics"]["gross"] == 0 and abs(last["metrics"]["gross"]) == 4
    assert first["run_id"] != last["run_id"]
    totals = summary["totals"]
    assert totals["fills"] == 8 and totals["episodes"] == 4
    assert (
        totals["net"]
        == first["closing"] + last["closing"] - 20000
        == totals["gross"] - totals["fees"]
    )
    for day in (first, last):
        for name, digest in day["sha256"].items():
            content = (a / day["day"] / name).read_bytes()
            assert content == (b / day["day"] / name).read_bytes()
            assert sha256(content).hexdigest() == digest

    data = list(syn._prefixes(PLAN))[-1]
    session = data.sessions[-1]
    original = a / last["day"]
    stream = (original / "economic.jsonl").read_bytes()
    report = json.loads((original / "report.json").read_bytes())
    for key in ("cash", "equity", "fees", "fixed", "realized"):
        report["balance"][key] = Decimal(report["balance"][key])
    feed = syn.FrozenFeed(syn.publish_dataset(tmp_path / "verification", data))
    policy = syn.paired(feed, PLAN.commit).policy
    assert syn._reconcile(report, stream, policy, session) == last["metrics"]
    with pytest.raises(ValueError, match="produced no fills"):
        syn._reconcile(dict(report, trades=0, episodes=[]), b"", policy, session)
    fill = next(line for line in stream.splitlines(keepends=True) if b'"kind":"FILL"' in line)
    with pytest.raises(ValueError, match="identity"):
        syn._reconcile(report, stream + fill, policy, session)
    with pytest.raises(ValueError, match="Unsettled"):
        syn._reconcile(dict(report, open={"syn:ALPHA": 1}), stream, policy, session)
    _check_posting_corruption(report, stream, policy, session)
    report["balance"]["cash"] += Decimal("0.01")
    with pytest.raises(ValueError, match="reconciliation"):
        syn._reconcile(report, stream, policy, session)

    # Undo only the future price shock, keeping timestamps and prior sessions.
    cutoff = session.open_at + timedelta(minutes=11)
    changed = replace(
        data,
        candles=tuple(
            syn._shift(c, "alternate", timedelta(), -1).model_copy(update={"context": c.context})
            if c.instrument_id == "syn:ALPHA"
            and cutoff <= c.start_at < cutoff + timedelta(minutes=9)
            else c
            for c in data.candles
        ),
    )
    folder = tmp_path / "alternate" / last["day"]
    folder.parent.mkdir()
    alternative = syn._day(folder, changed, PLAN)
    assert alternative["manifest"] != last["manifest"]
    assert alternative["metrics"]["gross"] == 0

    def prefix(raw):
        return [line for line in raw.splitlines(keepends=True) if parse_line(line).at < cutoff]

    before = prefix(stream)
    assert any(b'"kind":"FILL"' in line for line in before)
    assert before == prefix((folder / "economic.jsonl").read_bytes())


def test_private_destination_rejected(tmp_path):
    root = tmp_path / "IndiaTradingAgent" / "private-history" / "run"
    with pytest.raises(ValueError, match="private storage"):
        syn.run(root, PLAN)
    assert not root.exists()


def test_source_rejected_before_publication(tmp_path):
    data = next(syn._prefixes(PLAN))
    source = data.source.model_copy(update={"kind": syn.SourceKind.PUBLIC_REFERENCE})
    with pytest.raises(ValueError, match="synthetic source"):
        syn._day(tmp_path / "bad", replace(data, source=source), PLAN)
    assert not list(tmp_path.iterdir())


def _check_posting_corruption(report, stream, policy, session):
    lines = stream.splitlines(keepends=True)
    postings = [i for i, line in enumerate(lines) if b'"kind":"POSTING"' in line]
    for i in (postings[0], postings[-1]):
        with pytest.raises(ValueError, match="Incomplete fill postings"):
            syn._reconcile(report, b"".join(lines[:i] + lines[i + 1 :]), policy, session)
    with pytest.raises(ValueError, match="posting mismatch"):
        syn._reconcile(report, stream + lines[postings[0]], policy, session)

    # Both the session fee total and total cash remain unchanged.
    for i, change in zip(postings[:2], (Decimal("0.01"), Decimal("-0.01")), strict=True):
        event = parse_line(lines[i])
        post = event.payload
        (name, amount), *rest = post.costs
        altered = post.model_copy(
            update=dict(costs=((name, amount + change), *rest), cash=post.cash - change)
        )
        lines[i] = event.model_copy(update={"payload": altered}).line()
    with pytest.raises(ValueError, match="posting mismatch"):
        syn._reconcile(report, b"".join(lines), policy, session)
