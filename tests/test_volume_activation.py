"""Order authorization under synthetic volume revisions."""

import json
from contextlib import closing
from dataclasses import replace

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.simulation.replay import Session
from trading.simulation.volume_activation import OTHER, TARGET, rehearse, run_case, scenario

COMMIT = "a" * 40


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    return rehearse(tmp_path_factory.mktemp("boundary"), COMMIT)["cases"]


@pytest.mark.parametrize("name", ["before", "exact", "after", "duplicate", "control"])
def test_activation_boundary(cases, name):
    case = cases[name]
    assert case["decisions"] == cases["control"]["decisions"]
    blocked = name in ("before", "exact")
    assert case["verdicts"] == {
        TARGET: "ENTRY_BLOCKED" if blocked else "AUTHORIZED",
        OTHER: "AUTHORIZED",
    }
    assert case["filled_shares"] == ({OTHER: 4} if blocked else {TARGET: 4, OTHER: 4})
    assert case["trades"] == (2 if blocked else 4)
    assert case["flat"] and case["result"] == "COMPLETE"


def test_restart_after_signal(cases, tmp_path):
    assert run_case(tmp_path, COMMIT, 0, restart=True) == cases["exact"]


def test_conflict_visible_at_signal_never_queues_target(tmp_path):
    feed, spec, decision, _ = scenario(tmp_path, COMMIT, -1_000_000)
    with closing(Session(tmp_path / "run", feed, spec)) as s:
        s.play(until=decision)
        assert [
            json.loads(body)["candidate"]["instrument_id"]
            for (body,) in s.j.db.execute("SELECT body FROM activations")
        ] == [OTHER]


def test_complete_volume_revision_requires_fresh_signal(tmp_path):
    # A valid revision keeps the row eligible, but the original evidence has changed.
    feed, spec, decision, due = scenario(tmp_path, COMMIT, None)
    original = next(
        c for c in feed.dataset.candles if c.instrument_id == TARGET and c.available_at == decision
    )
    context = original.context.model_copy(
        update=dict(recorded_at=due, trace_id="volume-correction")
    )
    revised = original.model_copy(
        update=dict(context=context, available_at=due, revision=1, volume=original.volume + 1)
    )
    data = replace(feed.dataset, candles=(*feed.dataset.candles, revised))
    corrected = FrozenFeed(publish_dataset(tmp_path / "corrected", data))
    with closing(Session(tmp_path / "run", corrected, spec)) as s:
        s.play(until=due)
        verdicts = {
            json.loads(p)["instrument_id"]: json.loads(v)["reason"]
            for p, v in s.j.db.execute("SELECT proposal,verdict FROM decisions")
        }
        assert verdicts == {TARGET: "EVIDENCE_CHANGED", OTHER: "AUTHORIZED"}
        assert [o.instrument_id for _, o in s.j.orders(purpose="ENTRY")] == [OTHER]
        assert s.j.db.execute("SELECT count(*) FROM claims").fetchone()[0] == 1
