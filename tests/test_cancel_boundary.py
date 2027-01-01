import json
from datetime import UTC, datetime, timedelta

import pytest

from trading.simulation import cancel_boundary as study
from trading.simulation import history


def test_logged_cancel_boundary(tmp_path):
    head = history.attempt(
        tmp_path,
        "SYN18",
        history.ZERO,
        "test",
        "a" * 40,
        lambda: datetime(2026, 12, 31, tzinfo=UTC),
    )
    events, _ = history.read(tmp_path / "runs/syn13", head)
    result = json.loads(events[-1].evidence)
    assert events[-1].state == "COMPLETED"
    assert result["status"] == "RECONCILED" and not result["trading_authorized"]
    end = datetime.fromisoformat(result["bar_end"])
    rows = result["cases"]
    assert [(r["cancel_minus_bar_end_us"], r["offset_ticks"]) for r in rows] == [
        (d, o) for d in (-1, 0, 1) for o in (0, 1, 4)
    ]
    for row in rows:
        assert set(row["trace"]) == set(study.costs.SYMBOLS)
        for order in row["trace"].values():
            fence = datetime.fromisoformat(order["cancel_at"])
            assert fence - end == timedelta(microseconds=row["cancel_minus_bar_end_us"])
            assert order["sealed"] and order["reserved"] == 0
            assert order["filled"] == order["posted"] == (4 if fence < end else 7)
            assert order["status"] == ("CANCELLED" if fence < end else "FILLED")
            deliveries = order["deliveries"]
            assert [d["quantity"] for d in deliveries] == ([4] if fence < end else [4, 3])
            if fence >= end:
                assert datetime.fromisoformat(deliveries[-1]["evaluated"]) > fence
                assert datetime.fromisoformat(deliveries[-1]["start"]) + study.MIN == end


def test_boundary_rejects_inconsistent_evidence():
    start = datetime(2026, 1, 6, tzinfo=UTC)
    order = dict(
        working=start,
        cancel_at=start,
        deliveries=[dict(start=start, quantity=4, acknowledged=False)],
        sealed=False,
    )
    assert study._check(order, start, 0) == ["FENCE", "FILL_PATH", "DELIVERY", "FINAL_STATE"]


def test_registration_pin(tmp_path, monkeypatch):
    path = tmp_path / "changed.json"
    path.write_bytes(study.STUDY.read_bytes() + b" ")
    monkeypatch.setattr(study, "STUDY", path)
    with pytest.raises(ValueError, match="registration"):
        study.run("a" * 40)


def test_replay_failure_retained(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("failed")

    monkeypatch.setattr(study.costs, "_replay", fail)
    result = study.run("a" * 40)
    assert result["status"] == "REVIEW" and len(result["cases"]) == 9
    assert all(r["findings"] == ["REPLAY_OR_TRACE_FAILED"] for r in result["cases"])


def test_extra_entry_is_flagged(monkeypatch):
    def extra(*args, **kwargs):
        return dict(
            run_id=str(args[0]),
            incidents=[],
            trace=dict.fromkeys(study.costs.SYMBOLS),
            executions=[
                dict(symbol=s, purpose="ENTRY", quantity=n)
                for s in study.costs.SYMBOLS
                for n in (7, 3)
            ],
        )

    monkeypatch.setattr(study.costs, "_replay", extra)
    monkeypatch.setattr(study, "_check", lambda *args: [])
    result = study.run("a" * 40)
    assert result["status"] == "REVIEW"
    assert all("syn:ALPHA:ENTRY_TOTAL" in row["findings"] for row in result["cases"])
