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


def test_logged_close_control(tmp_path):
    head = history.attempt(
        tmp_path,
        "SYN15",
        history.ZERO,
        "test",
        "a" * 40,
        lambda: datetime(2026, 12, 31, tzinfo=UTC),
    )
    events, _ = history.read(tmp_path / "runs/syn13", head)
    assert [e.state for e in events] == ["STARTED", "COMPLETED"]
    result = json.loads(events[-1].evidence)
    assert result["registration_sha256"] == costs.CONTROL_PIN
    assert result["status"] == "RECONCILED" and not result["trading_authorized"]
    rows = result["cases"]
    assert [(r["cap"], r["offset_ticks"]) for r in rows] == [
        (c, t) for c in (2, 4, 7) for t in (0, 1, 4)
    ]
    assert [Decimal(r["metrics"]["net"]) for r in rows] == list(
        map(Decimal, "-11.58 -11.98 -12.38 0.44 -0.36 -1.16 18.47 17.07 15.67".split())
    )
    for row in rows:
        assert row["signals"] == rows[0]["signals"]
        assert row["same_fill_path"] and row["first_exit_minute"] == 15
        assert row["entry_orders"] == dict.fromkeys(costs.SYMBOLS, 1)
        assert row["entries"] == dict.fromkeys(costs.SYMBOLS, row["cap"])
        assert row["metrics"]["episodes"] == 2
        assert row["split_entries"] == (2 if row["cap"] == 7 else 0)
        assert not row["findings"]


def test_control_changes_only_entry_close_and_required_range():
    study = json.loads(costs.STUDY.read_bytes())
    original = costs.generate_session(study["seed"])
    parent = costs._fixture(study)
    control = costs._fixture(study, restore_close=True)
    changed = 0
    for raw, old, new in zip(original.candles, parent.candles, control.candles, strict=True):
        minute = (old.start_at - original.sessions[-1].open_at).total_seconds() / 60
        if minute in (4, 5):
            changed += 1
            assert new == old.model_copy(
                update=dict(
                    close=raw.close, high=max(old.high, raw.close), low=min(old.low, raw.close)
                )
            )
        else:
            assert old == new
    assert changed == 4


def test_control_flags_drift_and_early_exit():
    start = datetime(2026, 1, 6, tzinfo=UTC)
    fills = [
        dict(symbol=s, purpose=p, order="one", quantity=2, start=start.isoformat())
        for s in costs.SYMBOLS
        for p in ("ENTRY", "EXIT")
    ]
    rows = [
        dict(metrics={}, cap=2, signals=[i], executions=fills, findings=[], same_fill_path=False)
        for i in (1, 2)
    ]
    rows[1]["executions"] = fills + [dict(fills[0], order="two")]
    costs._check_control(rows, start)
    assert set(rows[1]["findings"]) == {
        "SIGNAL_PATH",
        "FILL_PATH",
        "ENTRY_MISMATCH_syn:ALPHA",
        "EXIT_TIMING_syn:ALPHA",
        "EXIT_TIMING_syn:BETA",
    }


def test_control_pin(tmp_path, monkeypatch):
    edited = tmp_path / "control.json"
    edited.write_bytes(costs.CONTROL.read_bytes() + b" ")
    monkeypatch.setattr(costs, "CONTROL", edited)
    with pytest.raises(ValueError, match="SYN-15 registration"):
        costs.run("a" * 40, control=True)


def test_reconciled_coverage_failure_is_flagged(tmp_path):
    from dataclasses import replace

    study = json.loads(costs.STUDY.read_bytes())
    data = costs._fixture(study, restore_close=True)
    feed = costs.FrozenFeed(costs.publish_dataset(tmp_path / "data", data))
    base = costs._scenario(feed, "a" * 40, study, 4, 0)
    late = replace(base, limits=base.limits.model_copy(update={"working_delay_us": 70_000_000}))
    scenario = replace(late, run=late.run.model_copy(update={"risk_profile": late.profiles()[0]}))
    row = dict(cap=4, offset_ticks=0, **costs._replay(tmp_path / "ledger", feed, scenario))
    assert row["incidents"] == ["COVERAGE_FAILURE"]
    costs._compare([row])
    assert "UNEXPECTED_INCIDENTS" in row["findings"]
