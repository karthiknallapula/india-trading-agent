import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from trading.simulation import close_intervention as study
from trading.simulation import execution_costs as costs
from trading.simulation import history


def test_logged_matched_ranges(tmp_path):
    head = history.attempt(
        tmp_path,
        "SYN16",
        history.ZERO,
        "test",
        "a" * 40,
        lambda: datetime(2026, 12, 31, tzinfo=UTC),
    )
    events, _ = history.read(tmp_path / "runs/syn13", head)
    result = json.loads(events[-1].evidence)
    assert not result["findings"]
    assert len(result["changes"]) == 4
    assert len(set(result["manifests"].values())) == 2
    assert result["trading_authorized"] is False
    assert [(p["cap"], p["offset_ticks"]) for p in result["cases"]] == [
        (c, t) for c in (2, 4, 7) for t in (0, 1, 4)
    ]
    assert len({p[k]["run_id"] for p in result["cases"] for k in ("restored", "shifted")}) == 18
    for pair in result["cases"]:
        assert pair["restored"]["experiment"] == pair["shifted"]["experiment"]
        assert not pair["findings"]
        split = pair["cap"] == 7
        for symbol in costs.SYMBOLS:
            obs = pair["symbols"][symbol]
            a, b = obs["restored"], obs["shifted"]
            assert a["initial"] == b["initial"]
            assert len(a["initial"]) == (2 if split else 1)
            assert a["orders"] == 1 and b["orders"] == (1 if split else 2)
            assert a["exit_minute"] == 15 and b["exit_minute"] == (7 if split else 6)
            assert a["prior"] == b["prior"]
    assert events[-1].state == "COMPLETED"


def test_reject_missing_or_nonclose_changes():
    data = costs._fixture(json.loads(costs.STUDY.read_bytes()), restore_close=True)
    with pytest.raises(ValueError, match="Missing"):
        study._verify_pair(data, data)
    candle = data.candles[0]
    changed = candle.model_copy(update={"high": candle.high + costs.TICK})
    with pytest.raises(ValueError, match="range"):
        study._verify_pair(data, replace(data, candles=(changed, *data.candles[1:])))


def test_reject_registration_drift(tmp_path, monkeypatch):
    edited = tmp_path / "edited.json"
    edited.write_bytes(study.STUDY.read_bytes() + b" ")
    monkeypatch.setattr(study, "STUDY", edited)
    with pytest.raises(ValueError, match="registration"):
        study.run("a" * 40)


def test_failed_replays_retained(monkeypatch):
    def fail(*args):
        raise ValueError("replay")

    monkeypatch.setattr(costs, "_replay", fail)
    result = study.run("a" * 40)
    assert result["status"] == "REVIEW"
    assert all(p["findings"] == ["INCOMPLETE_PAIR"] for p in result["cases"])


def test_partial_second_entry_fails_total_check():
    start = datetime(2026, 1, 6, tzinfo=UTC)

    def row(second):
        return dict(
            cap=4,
            offset_ticks=0,
            incidents=[],
            metrics=dict(episodes=4 if second else 2),
            signals=[],
            executions=[
                dict(
                    symbol=s,
                    purpose="ENTRY",
                    quantity=q,
                    start=start.isoformat(),
                    side="BUY",
                    price="10",
                    order=str(i),
                )
                for s in costs.SYMBOLS
                for i, q in enumerate([4, 1] if second else [4])
            ],
        )

    pair = study._compare(row(False), row(True), start, start)
    assert "ENTRY_TOTAL_syn:ALPHA" in pair["findings"]
    assert "ENTRY_COUNT_syn:ALPHA" not in pair["findings"]
