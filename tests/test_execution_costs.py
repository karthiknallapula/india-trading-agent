import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from trading.simulation import execution_costs as costs
from trading.simulation import history


def test_logged_grid_reconciles_but_exposes_reentry(tmp_path):
    head = history.attempt(
        tmp_path,
        "SYN14",
        history.ZERO,
        "test",
        "a" * 40,
        lambda: datetime(2026, 12, 31, tzinfo=UTC),
    )
    events, _ = history.read(tmp_path / "runs/syn13", head)
    assert [e.state for e in events] == ["STARTED", "REVIEW"]
    result = json.loads(events[-1].evidence)
    assert result["status"] == "REVIEW" and result["trading_authorized"] is False
    assert not result["findings"]
    cases = result["cases"]
    assert len({r["experiment"] for r in cases}) == len({r["run_id"] for r in cases}) == 9
    for row in cases:
        cap = row["cap"]
        metrics = row["metrics"]
        assert row["same_fill_path"]
        assert row["findings"] == ([] if cap == 7 else ["EPISODE_COUNT"])
        assert metrics["episodes"] == (2 if cap == 7 else 4)
        assert row["split_entries"] == (2 if cap == 7 else 0)
        assert row["clamped_fills"] == sum(f["clamped"] for f in row["executions"])
        if row["offset_ticks"] == 4:
            assert row["clamped_fills"] == metrics["fills"]
        cash = Decimal(0)
        for symbol in costs.SYMBOLS:
            fills = [f for f in row["executions"] if f["symbol"] == symbol]
            entries = [f for f in fills if f["purpose"] == "ENTRY"]
            assert len({f["order"] for f in entries}) == (1 if cap == 7 else 2)
            assert [f["quantity"] for f in entries] == ([4, 3] if cap == 7 else [cap, cap])
            inventory = 0
            for fill in fills:
                qty = fill["quantity"] * (1 if fill["side"] == "BUY" else -1)
                inventory += qty
                assert abs(inventory) <= cap
                cash -= qty * Decimal(fill["price"])
            assert inventory == 0
        assert cash == Decimal(metrics["gross"])
        assert cash - Decimal(metrics["fees"]) == Decimal(metrics["net"])
        assert Decimal(row["gross_change"]) - Decimal(row["fees_change"]) == Decimal(
            row["net_change"]
        )
    assert [Decimal(row["metrics"]["net"]) for row in cases] == list(
        map(Decimal, "-35.36 -35.96 -36.56 -23.52 -24.72 -25.92 -22.83 -24.23 -25.62".split())
    )


def test_no_replay_after_registration_edit(tmp_path, monkeypatch):
    path = tmp_path / "edited.json"
    path.write_bytes(costs.STUDY.read_bytes() + b" ")
    monkeypatch.setattr(costs, "STUDY", path)
    with pytest.raises(ValueError, match="registration"):
        costs.run("a" * 40)


def test_reconciliation_failures_remain_visible(monkeypatch):
    def fail(*args):
        raise ValueError("test")

    monkeypatch.setattr(costs, "_replay", fail)
    result = costs.run("a" * 40)
    assert result["status"] == "REVIEW" and "INCOMPLETE_GRID" in result["findings"]
    assert len(result["cases"]) == 9
    assert all("error" in row for row in result["cases"])
