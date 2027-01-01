import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from threading import Barrier

import pytest

from trading.simulation import history as h
from trading.simulation.events import canonical

COMMIT = "a" * 40
ACTOR = "operator"
NOW = datetime(2026, 12, 31, tzinfo=UTC)


def clock():
    return NOW


def run(repo, head=h.ZERO):
    return h.attempt(repo, "SYN12", head, ACTOR, COMMIT, clock)


def test_real_calibration_retains_each_trial_and_rerun(tmp_path):
    root = tmp_path / "runs/syn13"
    first = run(tmp_path)
    old = {p: p.read_bytes() for p in root.iterdir()}
    with pytest.raises(FileExistsError):
        run(tmp_path)
    last = run(tmp_path, first)
    assert all(p.read_bytes() == raw for p, raw in old.items())
    assert first != last
    records, _ = h.read(root, last)
    assert records[1].evidence == records[3].evidence
    for result in json.loads(records[1].evidence)["worlds"].values():
        assert len(result["wins_by_trial"]) == 2000
    assert h.summary(root, last)["outcomes"] == {"COMPLETED": 2}
    with pytest.raises(ValueError, match="Checkpoint"):
        run(tmp_path, first)
    for p in set(root.iterdir()) - old.keys():
        p.unlink()
    assert h.summary(root)["head"] == first
    with pytest.raises(ValueError, match="Checkpoint"):
        h.summary(root, last)


@pytest.mark.parametrize("exc,state", [(RuntimeError, "FAILED"), (KeyboardInterrupt, "ABANDONED")])
def test_failure_is_recorded_before_retry(tmp_path, monkeypatch, exc, state):
    root = tmp_path / "runs/syn13"

    def fail():
        assert h.summary(root)["pending"]
        raise exc("private message")

    with monkeypatch.context() as m:
        m.setattr(h.calibration, "run", fail)
        with pytest.raises(exc):
            run(tmp_path)
    assert all(b"private message" not in p.read_bytes() for p in root.iterdir())
    last = run(tmp_path, h.summary(root)["head"])
    assert h.summary(root, last)["outcomes"] == {state: 1, "COMPLETED": 1}


def test_hard_stop_blocks_new_runs_until_explicit_abandon(tmp_path, monkeypatch):
    root = tmp_path / "runs/syn13"

    def stop():
        raise SystemExit(3)

    monkeypatch.setattr(h.calibration, "run", stop)
    with pytest.raises(SystemExit):
        run(tmp_path)
    head = h.summary(root)["head"]
    with pytest.raises(ValueError, match="Unfinished"):
        run(tmp_path, head)
    with pytest.raises(ValueError, match="Checkpoint"):
        h.abandon(root, h.ZERO, ACTOR, COMMIT, clock)
    new = h.abandon(root, head, "reviewer", COMMIT, clock)
    assert h.summary(root, new)["last_state"] == "ABANDONED"
    with pytest.raises(ValueError, match="No unfinished"):
        h.abandon(root, new, ACTOR, COMMIT, clock)


@pytest.mark.parametrize("damage", ["gap", "rewrite", "partial", "illegal", "extra"])
def test_history_rejects_damage(tmp_path, damage):
    root = tmp_path / "runs/syn13"
    run(tmp_path)
    first, last = sorted(root.iterdir())
    if damage == "gap":
        first.unlink()
    elif damage == "rewrite":
        first.write_bytes(first.read_bytes().replace(b"operator", b"reviewer"))
    elif damage == "partial":
        last.write_bytes(b"{")
    elif damage == "illegal":
        last.write_bytes(canonical(json.loads(last.read_bytes()) | {"state": "STARTED"}))
    else:
        (root / "unrecognized").touch()
    with pytest.raises(ValueError):
        h.read(root)


def test_changed_terminal_needs_external_head(tmp_path):
    root = tmp_path / "runs/syn13"
    pin = run(tmp_path)
    last = sorted(root.iterdir())[-1]
    last.write_bytes(
        canonical(
            json.loads(last.read_bytes()) | dict(state="FAILED", evidence=None, reason="ERROR")
        )
    )
    assert h.summary(root)["last_state"] == "FAILED"
    with pytest.raises(ValueError, match="Checkpoint"):
        h.read(root, pin)


def test_concurrent_claims_only_execute_once(tmp_path, monkeypatch):
    root = tmp_path / "runs/syn13"
    head = run(tmp_path)
    barrier = Barrier(2)
    original = h._store

    def race(*args, **kw):
        if args[7] == "STARTED":
            barrier.wait(timeout=15)
        return original(*args, **kw)

    monkeypatch.setattr(h, "_store", race)

    def attempt(_):
        try:
            return run(tmp_path, head)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert results.count(None) == 1
    assert h.summary(root)["attempts"] == 2


def test_holdout_requires_both_pins_and_full_evaluation(tmp_path, monkeypatch):
    root = tmp_path / "runs/syn3" / h.walkforward.PIN
    root.mkdir(parents=True)
    claim = canonical(dict(event="OPENED", mode="SYNTHETIC_ONLY"))
    opening = sha256(claim).hexdigest()
    final = canonical(dict(event="COMPLETE", mode="SYNTHETIC_ONLY", previous=opening))
    completion = sha256(final).hexdigest()
    monkeypatch.setattr(h.evaluation, "COMPLETE", completion)
    (root / "02-opened.json").write_bytes(claim)
    (root / "03-complete.json").write_bytes(final)
    with pytest.raises(ValueError, match="digest"):
        h.holdout(tmp_path, opening=h.ZERO, completion=completion)
    with pytest.raises(ValueError, match="anchor"):
        h.holdout(tmp_path, opening=opening, completion=h.ZERO)
    with pytest.raises(ValueError, match="blocked"):
        h.attempt(tmp_path, "SYN3_AUDIT", h.ZERO, ACTOR, COMMIT, clock)
    assert h.summary(tmp_path / "runs/syn13")["last_state"] == "FAILED"


def test_review_retains_all_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(h.calibration, "_trial", lambda *args: 100)
    records, _ = h.read(tmp_path / "runs/syn13", run(tmp_path))
    assert records[-1].state == "REVIEW"
    assert json.loads(records[-1].evidence)["worlds"]["null"]["wins_by_trial"] == [100] * 2000


def test_reject_bad_actor_and_redirect(tmp_path):
    with pytest.raises(ValueError):
        h.attempt(tmp_path, "SYN12", h.ZERO, "bad actor", COMMIT, clock)
    target = tmp_path / "target"
    target.mkdir()
    try:
        (tmp_path / "runs").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    with pytest.raises(ValueError, match="Redirected"):
        run(tmp_path)
    assert not list(target.iterdir())


def test_clock_rollback_preserves_review(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(h.calibration, "_trial", lambda *args: 100)
    earlier = NOW - timedelta(seconds=1)
    ticks = iter([NOW, earlier])
    head = h.attempt(tmp_path, "SYN12", h.ZERO, ACTOR, COMMIT, lambda: next(ticks))
    root = tmp_path / "runs/syn13"
    records, _ = h.read(root, head)
    assert records[-1].state == "REVIEW" and records[-1].at == NOW
    assert records[-1].observed_at == earlier
    assert json.loads(records[-1].evidence)["worlds"]["null"]["wins_by_trial"] == [100] * 2000
    assert h.summary(root, head)["clock_corrections"] == 1
    with pytest.raises(ValueError, match="Clock moved backwards"):
        h.attempt(tmp_path, "SYN12", head, ACTOR, COMMIT, lambda: earlier)


def test_abandon_race_preserves_unlinked_result(tmp_path, monkeypatch):
    root = tmp_path / "runs/syn13"

    def race():
        h.abandon(root, h.summary(root)["head"], "reviewer", COMMIT, clock)
        return dict(status="REVIEW", registration_sha256=h.PINS["SYN12"], trading_authorized=False)

    monkeypatch.setattr(h.calibration, "run", race)
    with pytest.raises(FileExistsError):
        run(tmp_path)
    records, _ = h.read(root)
    assert records[-1].state == "ABANDONED"
    path = root.parent / "syn13-conflicts" / (records[-1].previous + ".json")
    saved = h.Record.model_validate_json(path.read_bytes())
    assert (
        saved.previous == records[-1].previous and json.loads(saved.evidence)["status"] == "REVIEW"
    )


def test_syn13_cli_requires_clean_checkout(tmp_path):
    import runpy
    import subprocess
    from pathlib import Path

    commit = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools/syn13.py"))["_commit"]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init")
    source = tmp_path / "source.py"
    source.write_text("pass\n")
    git("add", source.name)
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "fixture",
    )
    assert commit(tmp_path) == git("rev-parse", "HEAD").decode().strip()
    extra = tmp_path / "new.py"
    extra.touch()
    with pytest.raises(ValueError, match="clean checkout"):
        commit(tmp_path)
    extra.unlink()
    source.write_text("changed\n")
    with pytest.raises(ValueError, match="clean checkout"):
        commit(tmp_path)
