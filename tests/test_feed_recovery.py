"""Synthetic research disconnect with a separately functioning simulated venue."""

from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from test_replay import assert_blocked_activations

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation.feed_recovery import HOLD, FeedInterruption
from trading.simulation.replay import Session, paired


@pytest.fixture(scope="module")
def feed(tmp_path_factory):
    return FrozenFeed(publish_dataset(tmp_path_factory.mktemp("feed"), generate_session()))


def scenario(feed, lost=183, back=240, resume_sec=422):
    def at(seconds):
        if seconds is not None:
            return feed.dataset.sessions[-1].open_at + timedelta(seconds=seconds)

    return paired(feed, "a" * 40).with_interruption(
        FeedInterruption(
            disconnected_at=at(lost), reconnected_at=at(back), resume_at=at(resume_sec)
        )
    )


def reasons(report):
    return [e["reason"] for e in report["feed_events"]]


def test_disconnect_wins_activation_race_and_survives_restart(feed, tmp_path):
    spec = scenario(feed)
    plan = spec.interruption
    with closing(Session(tmp_path / "run", feed, spec)) as s:
        s.play(until=plan.disconnected_at)
        assert_blocked_activations(s, HOLD)
        assert not s.j.db.execute("SELECT 1 FROM activations").fetchone()
        count = s.j.db.execute("SELECT count(*) FROM research").fetchone()[0]
    with closing(Session(tmp_path / "run", feed, spec, resume=True)) as s:
        s.play(until=plan.resume_at - timedelta(seconds=1))
        assert s.j.db.execute("SELECT count(*) FROM research").fetchone()[0] == count
        assert not list(s.j.orders())
        s.play(until=plan.resume_at)
        assert s.j.db.execute("SELECT count(*) FROM activations").fetchone()[0] == 2
        r = s.play()
    assert reasons(r) == ["FEED_DISCONNECTED", "FEED_RECONNECTED", "FEED_RESUMED"]
    assert r["result"] == "COMPLETE" and r["trades"] == 4


def test_reconnect_alone_leaves_working_entries_cancelled(feed, tmp_path):
    with closing(Session(tmp_path / "run", feed, scenario(feed, 185, 240, None))) as s:
        r = s.play()
        assert s.j.db.execute("SELECT count(*) FROM cancel_outbox").fetchone()[0] == 2
        assert not list(s.j.orders())
    assert reasons(r) == ["FEED_DISCONNECTED", "FEED_RECONNECTED"]
    assert r["issues"] == [HOLD] and r["trades"] == 0


@pytest.mark.parametrize(
    "back,resume_sec,reason", [(None, None, "FEED_DISCONNECTED"), (365, 602, "FEED_UNRECONCILED")]
)
def test_protected_positions_exit_during_hold(feed, tmp_path, back, resume_sec, reason):
    with closing(Session(tmp_path / "run", feed, scenario(feed, 362, back, resume_sec))) as s:
        s.play(until=s.session.open_at + timedelta(seconds=423))
        assert sorted(s.j.position(k) for k in s.symbols) == [-4, 4]
        assert (
            s.j.db.execute(
                "SELECT count(*) FROM cover WHERE status='VERIFIED' AND verified_at IS NOT NULL"
            ).fetchone()[0]
            == 2
        )
        r = s.play()
    assert reasons(r)[-1] == reason
    assert r["result"] == "INCOMPLETE_CRITICAL" and r["issues"] == [HOLD]
    assert r["trades"] == 4 and not r["open"] and r["fee_status"] == "FINAL"


@pytest.mark.parametrize(
    "back,resume_sec,reason",
    [(240, 362, "FEED_WARMUP"), (240.000001, 422, "FEED_WARMUP"), (240, 542, "FEED_ENTRY_CLOSED")],
)
def test_denial_is_latched(feed, tmp_path, back, resume_sec, reason):
    with closing(Session(tmp_path / "run", feed, scenario(feed, 183, back, resume_sec))) as s:
        r = s.play()
    assert reasons(r)[-1] == reason
    assert r["trades"] == 0 and r["issues"] == [HOLD]


@pytest.mark.parametrize("delay", [None, 0, 1])
def test_backfill_cutoff_for_one_symbol(tmp_path, delay):
    data = generate_session()
    start = data.sessions[-1].open_at
    rows = []
    for c in data.candles:
        if c.instrument_id == "syn:BETA" and c.end_at == start + timedelta(minutes=5):
            if delay is None:
                continue
            arrival = start + timedelta(seconds=422, microseconds=delay)
            c = c.model_copy(
                update={
                    "available_at": arrival,
                    "context": c.context.model_copy(update={"recorded_at": arrival}),
                }
            )
        rows.append(c)
    feed = FrozenFeed(publish_dataset(tmp_path, replace(data, candles=tuple(rows))))
    with closing(Session(tmp_path / "run", feed, scenario(feed))) as s:
        r = s.play()
    if delay == 0:
        assert reasons(r)[-1] == "FEED_RESUMED" and r["trades"] == 4
    else:
        assert reasons(r)[-1] == "FEED_INPUT_GAP" and r["trades"] == 0
        assert r["issues"] == [HOLD]


def test_health_failure_does_not_unlock(feed, tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr("trading.simulation.feed_recovery.build_snapshot", unavailable)
    with closing(Session(tmp_path / "run", feed, scenario(feed))) as s:
        r = s.play()
    assert reasons(r)[-1] == "FEED_HEALTH_UNAVAILABLE" and r["issues"] == [HOLD]


@pytest.mark.parametrize(
    "times",
    [
        (-1, 240, 422),
        (183, 183, 422),
        (183, None, 422),
        (183, 240, 240),
        (183, 240, 423),
        (183, 240, 1442),
    ],
)
def test_invalid_timing(feed, times):
    with pytest.raises(ValueError):
        scenario(feed, *times).validate(feed)


def test_plan_bound_to_experiment(feed):
    spec = scenario(feed)
    other = scenario(feed, resume_sec=482)
    assert spec.run.experiment != other.run.experiment
    with pytest.raises(ValueError):
        replace(spec, interruption=other.interruption).validate(feed)
