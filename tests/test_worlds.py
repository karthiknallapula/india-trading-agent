import json
import socket
import subprocess
from decimal import Decimal
from hashlib import sha256

import pytest

from trading.data import private_store
from trading.data.storage import FrozenFeed, publish_dataset
from trading.research.scanner import scan
from trading.simulation import worlds
from trading.simulation.events import canonical
from trading.simulation.multisession import Plan
from trading.simulation.replay import paired

PLAN = Plan(commit="a" * 40, sessions=2)


@pytest.mark.parametrize("seed", [0, 42, 2**32 - 1])
def test_matched_worlds_and_excluded_tails(seed):
    plan = Plan(commit=PLAN.commit, sessions=2, seed=seed)
    shared = []
    for world, edge in worlds.WORLDS:
        raw, inputs = worlds._build(plan, world, edge)
        assert raw == worlds._build(plan, world, edge)[0]
        manifest = json.loads(raw)
        assert manifest["world"] == world and manifest["edge_ticks"] == edge
        assert manifest["mode"] == "SYNTHETIC_ONLY"
        shared.append([])
        for data, day in zip(inputs, manifest["days"], strict=True):
            session = data.sessions[-1]
            rows = data.candles[-48:]
            assert max(c.end_at for c in rows) == session.close_at
            assert (
                sha256(canonical([c.model_dump(mode="json") for c in rows])).hexdigest()
                == day["candles_sha256"]
            )
            shared[-1].append((day["common_ticks"], day["stresses"], [c.volume for c in rows]))
            for stress in day["stresses"]:
                tail = stress["after_close"]
                bars = [c for c in rows if c.instrument_id == tail["instrument"]]
                assert tail["start"] == json.loads(canonical(session.close_at))
                assert tail["volume"] > 0 and bars[22].volume == 0
                assert bars[21].high == bars[21].open + 10
                assert bars[11].open != bars[10].close and bars[20].open == bars[10].close
                delta = stress["volume_delta"]
                assert abs(delta) == ((sum(c.volume for c in bars) - delta) * 12 + 5000) // 10000
    assert shared[0] == shared[1] == shared[2]


def test_monday_resolves_friday_and_extension_preserves_first_inputs(tmp_path):
    plan = Plan(commit=PLAN.commit, sessions=5)
    _, inputs = worlds._build(plan, "W1", 80)
    assert inputs[:2] == worlds._build(PLAN, "W1", 80)[1]
    feed = FrozenFeed(publish_dataset(tmp_path / "monday", inputs[-1]))
    session = feed.dataset.sessions[-1]
    assert session.trade_date.weekday() == 0
    config = paired(feed, plan.commit).run.screen
    report = scan(feed, session.session_id, session.open_at + 5 * worlds.MINUTE, config)
    assert report.prior_session_id == inputs[-2].sessions[-1].session_id


def test_replay_controls(tmp_path, monkeypatch):
    root = tmp_path / "controls"

    def forbidden(*args, **kwargs):
        pytest.fail("external access")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(private_store, "directory", forbidden)
    result = worlds.run(root, PLAN)
    assert (root / "controls.json").read_bytes() == canonical(result)
    assert result["controls"] == "PASS"
    for world, gross in (("W0", 0), ("W1", 64), ("W2", 16)):
        row = result["worlds"][world]
        totals = row["totals"]
        assert totals["gross"] == gross and totals["fees"] == Decimal("47.92")
        assert totals["net"] == gross - totals["fees"]
        assert totals["fills"] == 8 and totals["episodes"] == 4
        summary = (root / world / "summary.json").read_bytes()
        assert sha256(summary).hexdigest() == row["summary_sha256"]
        digest = sha256((root / f"{world}.json").read_bytes()).hexdigest()
        assert row["world_sha256"] == json.loads(summary)["world_sha256"] == digest


def test_control_failure_stops_publication(tmp_path, monkeypatch):
    root = tmp_path / "failed"

    def wrong(*args, **kwargs):
        assert all((root / f"{name}.json").exists() for name, _ in worlds.WORLDS)
        metrics = dict(episodes=2, fills=4, fees=1, gross=2, net=1)
        return dict(sessions=[dict(day="bad", metrics=metrics)])

    monkeypatch.setattr(worlds, "_execute", wrong)
    with pytest.raises(ValueError, match="W0"):
        worlds.run(root, PLAN)
    assert not (root / "controls.json").exists()


@pytest.mark.parametrize(("world", "gross", "net"), [("W0", 0, 0), ("W1", 32, -1), ("W2", 8, 1)])
def test_wrong_net_sign_rejected(world, gross, net):
    metrics = dict(episodes=2, fills=4, fees=1, gross=gross, net=net)
    with pytest.raises(ValueError, match=world):
        worlds._check(world, dict(sessions=[dict(day="bad", metrics=metrics)]))


def test_changed_manifest_blocks_controls(tmp_path, monkeypatch):
    root = tmp_path / "changed"

    def replay(folder, *args, **kwargs):
        (root / "W0.json").write_bytes(b"{}")
        gross = {"W0": 0, "W1": 32, "W2": 8}[folder.name]
        metrics = dict(episodes=2, fills=4, fees=24, gross=gross, net=gross - 24)
        return dict(sessions=[dict(day="test", metrics=metrics)], totals=metrics)

    monkeypatch.setattr(worlds, "_execute", replay)
    with pytest.raises(ValueError, match="definition changed"):
        worlds.run(root, PLAN)
    assert not (root / "controls.json").exists()
