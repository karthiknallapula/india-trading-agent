import json
from datetime import UTC, datetime, timedelta

import pytest

from trading.simulation import history, reentry


def test_logged_reentry_boundary(tmp_path):
    head = history.attempt(
        tmp_path,
        "SYN17",
        history.ZERO,
        "test",
        "a" * 40,
        lambda: datetime(2026, 12, 31, tzinfo=UTC),
    )
    events, _ = history.read(tmp_path / "runs/syn13", head)
    assert events[-1].state == "COMPLETED"
    result = json.loads(events[-1].evidence)
    assert result["status"] == "RECONCILED" and not result["trading_authorized"]
    rows = result["cases"]
    assert [(x["volume"], x["offset_ticks"]) for x in rows] == [
        (v, o) for v in (40, 69, 70) for o in (0, 1, 4)
    ]
    assert len({r["run_id"] for r in rows}) == 9
    for row in rows:
        volume = row["volume"]
        split = volume < 70
        assert row["metrics"]["episodes"] == (2 if split else 4)
        for symbol in reentry.costs.SYMBOLS:
            t = row["trace"][symbol]
            fills = [
                f["quantity"]
                for f in row["executions"]
                if f["symbol"] == symbol and f["purpose"] == "ENTRY"
            ]
            assert fills == {40: [4, 3], 69: [6, 1], 70: [7, 7]}[volume]
            assert t["exit_minute"] == (7 if split else 6)
            assert t["reentry"]["allowed"] and t["reentry"]["reason"] == "AUTHORIZED"
            v = t["reentry"]["venue"]
            cutoff = datetime.fromisoformat(v["entry_cutoff"])
            assert datetime.fromisoformat(v["cancel_fence"]) == cutoff + timedelta(seconds=1)
            assert datetime.fromisoformat(v["ttl_deadline"]) > cutoff
            if split:
                assert v["outcome"] == "CUTOFF_NO_FULL_BAR" and v["sealed"]
                assert v["eligible_bar"] is None and v["filled"] == 0
                assert v["first_bar"] == v["entry_cutoff"]
                assert t["later_verdicts"][0] == "ENTRY_CUTOFF"
            else:
                assert v["outcome"] == "FILLED" and v["filled"] == 7
                assert datetime.fromisoformat(v["eligible_bar"]) + reentry.MIN == cutoff


def test_volume_only():
    _, _, _, base, _ = reentry.close_intervention._feeds()
    changed = reentry._volume(base, 69)
    diffs = [(a, b) for a, b in zip(base.candles, changed.candles, strict=True) if a != b]
    assert len(diffs) == 2
    for a, b in diffs:
        assert a.volume == 40 and b == a.model_copy(update={"volume": 69})
        assert a.start_at == base.sessions[-1].open_at + 4 * reentry.MIN


def test_missing_trace_retained(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("trace")

    monkeypatch.setattr(reentry.costs, "_replay", fail)
    r = reentry.run("a" * 40)
    assert r["status"] == "REVIEW" and len(r["cases"]) == 9
    assert all("error" in x for x in r["cases"])


def test_pin(tmp_path, monkeypatch):
    path = tmp_path / "changed.json"
    path.write_bytes(reentry.STUDY.read_bytes() + b" ")
    monkeypatch.setattr(reentry, "STUDY", path)
    with pytest.raises(ValueError, match="registration"):
        reentry.run("a" * 40)


@pytest.mark.parametrize("outcome", ["HALTED", "TTL_NO_FULL_BAR"])
def test_split_entry_requires_authorized_cutoff(outcome):
    symbol = "syn:ALPHA"
    start = datetime(2026, 1, 6, tzinfo=UTC)
    veto = outcome == "HALTED"
    t = dict(
        initial=dict(at=start, action="OPEN_SHORT", allowed=True, venue=dict(intent="i", filled=7)),
        exit_minute=7,
        reentry=dict(
            allowed=not veto,
            reason="HALTED" if veto else "AUTHORIZED",
            venue=None if veto else dict(outcome=outcome),
        ),
    )
    row = dict(
        run_id="x",
        volume=40,
        incidents=[],
        trace={symbol: t},
        executions=[
            dict(
                symbol=symbol,
                purpose="ENTRY",
                order="i",
                start=(start + i * reentry.MIN).isoformat(),
                quantity=n,
            )
            for i, n in [(4, 4), (5, 3)]
        ],
    )
    reentry._check([row], start)
    assert row["findings"] == ["REENTRY_syn:ALPHA"]
