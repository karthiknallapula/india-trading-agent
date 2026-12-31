import json
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from trading.data import private_store
from trading.data.storage import manifest_digest, publish_dataset
from trading.simulation import walkforward as wf
from trading.simulation.events import canonical

RAW = (Path(__file__).resolve().parents[1] / wf.STUDY).read_bytes()
HEAD = "a" * 40


def test_registration_requires_clean_committed_bytes(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    study = tmp_path / wf.STUDY
    study.parent.mkdir()
    study.write_bytes(RAW)
    other = tmp_path / "source.py"
    other.write_bytes(b"pass\n")
    git("add", wf.STUDY, other.name)
    with pytest.raises(subprocess.CalledProcessError):
        wf._preflight(tmp_path)
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "Register synthetic test",
    )
    assert wf._preflight(tmp_path)[1] == RAW
    extra = tmp_path / "untracked.py"
    extra.write_bytes(b"pass\n")
    with pytest.raises(ValueError, match="clean checkout"):
        wf._preflight(tmp_path)
    extra.unlink()
    other.write_bytes(b"changed\n")
    with pytest.raises(ValueError, match="clean checkout"):
        wf._preflight(tmp_path)
    other.write_bytes(b"pass\n")
    assert wf._preflight(tmp_path)[1] == RAW
    study.write_bytes(RAW + b" ")
    with pytest.raises(ValueError):
        wf._preflight(tmp_path)


def test_frozen_chronology_and_actual_day(tmp_path):
    plan, specs, frozen = wf._freeze(HEAD, RAW)
    folds = frozen["folds"]
    assert [f["phase"] for f in folds] == ["development"] * 2 + ["validation"] * 2 + ["holdout"]
    for i, fold in enumerate(folds):
        assert fold["history"] == [f["day"] for f in folds[:i]]
        assert all(day < fold["day"] for day in fold["history"])
    assert len({f["experiment"] for f in folds}) == 5
    first, second = list(specs)[:2]
    prefix = plan.model_copy(update={"sessions": 2})
    data = wf._build(prefix, "W1", 80)[1][0]
    with pytest.raises(ValueError, match="Frozen"):
        wf._day(tmp_path / "wrong", data, prefix, expected_spec=specs[second])
    row = wf._day(tmp_path / first, data, prefix, expected_spec=specs[first])
    assert row["metrics"]["gross"] == 32
    assert row["sha256"]["spec.json"] == wf._digest(canonical(folds[0]["spec"]))


@pytest.fixture
def study(tmp_path, monkeypatch):
    root = tmp_path / "study"
    built = []
    build = wf._build

    def guard(plan, world, edge):
        if plan.sessions == 5:
            assert (root / "02-opened.json").is_file()
        built.append(plan.sessions)
        return build(plan, world, edge)

    def replay(folder, data, plan, *, expected_spec):
        assert folder.name == data.sessions[-1].trade_date.isoformat()
        assert all(c.end_at <= data.sessions[-1].close_at for c in data.candles)
        folder.mkdir()
        manifest = manifest_digest(publish_dataset(folder / "input", data))
        digests = {}
        for name in wf.EXPORTS:
            raw = (
                canonical(expected_spec.model_dump(mode="json")) if name == "spec.json" else b"test"
            )
            (folder / name).write_bytes(raw)
            digests[name] = wf._digest(raw)
        gross = {"W0": 0, "W1": 32, "W2": 8}[folder.parent.name]
        return dict(
            day=folder.name,
            manifest=manifest,
            sha256=digests,
            metrics=dict(episodes=2, fills=4, fees=24, gross=gross, net=gross - 24),
        )

    def forbidden(*args, **kwargs):
        pytest.fail("external access")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(private_store, "directory", forbidden)
    monkeypatch.setattr(wf, "_build", guard)
    monkeypatch.setattr(wf, "_day", replay)
    return root, built


def test_access_order_and_audit(study):
    root, built = study
    with pytest.raises(FileNotFoundError):
        wf._run(root, HEAD, RAW, "open")
    assert not built
    wf._run(root, HEAD, RAW, "prepare")
    assert built == [4] * 3
    with pytest.raises(FileExistsError):
        wf._run(root, HEAD, RAW, "prepare")
    with pytest.raises(ValueError, match=f"prepared at {HEAD}"):
        wf._run(root, "b" * 40, RAW, "open")
    assert not (root / "02-opened.json").exists()
    result = wf._run(root, HEAD, RAW, "open")
    assert result == wf._run(root, HEAD, RAW, "verify")
    with pytest.raises(ValueError, match=f"prepared at {HEAD}"):
        wf._run(root, "b" * 40, RAW, "verify")
    with pytest.raises(FileExistsError):
        wf._run(root, HEAD, RAW, "open")
    assert built == [4] * 3 + [5] * 3
    assert len(json.loads((root / "holdout/results.json").read_bytes())["W1"]["sessions"]) == 1
    with pytest.raises(ValueError):
        wf._run(root, HEAD, RAW + b" ", "verify")
    (root / "02-opened.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="Changed"):
        wf._run(root, HEAD, RAW, "verify")


@pytest.mark.parametrize(
    "file",
    [
        "initial/results.json",
        "initial/W0/world.json",
        "initial/W1/2026-01-09/economic.jsonl",
        "01-validated.json",
    ],
)
def test_changed_inputs_block_opening(study, file):
    root, built = study
    wf._run(root, HEAD, RAW, "prepare")
    (root / file).write_bytes(b"{}")
    with pytest.raises(ValueError):
        wf._run(root, HEAD, RAW, "open")
    assert built == [4] * 3
    assert not (root / "02-opened.json").exists()


def test_interruption_consumes_opening(study, monkeypatch):
    root, _ = study
    wf._run(root, HEAD, RAW, "prepare")

    def fail(*args):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(wf, "_build", fail)
    with pytest.raises(RuntimeError):
        wf._run(root, HEAD, RAW, "open")
    with pytest.raises(FileExistsError):
        wf._run(root, HEAD, RAW, "open")
    assert not (root / "03-complete.json").exists()


def test_concurrent_opening(study):
    root, built = study
    wf._run(root, HEAD, RAW, "prepare")

    def attempt(_):
        try:
            return wf._run(root, HEAD, RAW, "open")["event"]
        except FileExistsError:
            return "BLOCKED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["BLOCKED", "COMPLETE"]
    assert built.count(5) == 3


@pytest.mark.parametrize(
    "field,value",
    [
        ("mode", "LIVE"),
        ("recipe", "other"),
        ("strategy", "other"),
        ("capital", "CARRY"),
        ("selection", "BEST"),
        ("trading_authorized", True),
        ("trading_authorized", 0),
        ("daily_gross", {"W0": 0, "W1": 31, "W2": 8}),
        ("daily_net_sign", {"W0": -1, "W1": True, "W2": -1}),
    ],
)
def test_repin_cannot_override_controls(monkeypatch, field, value):
    raw = canonical(json.loads(RAW) | {field: value})
    monkeypatch.setattr(wf, "PIN", wf._digest(raw))
    with pytest.raises(ValueError, match="Registration"):
        wf._freeze(HEAD, raw)


@pytest.mark.parametrize("pattern", ["*.parquet", "reference.json"])
def test_corrupted_input_never_consumes_opening(study, pattern):
    root, built = study
    wf._run(root, HEAD, RAW, "prepare")
    file = next((root / "initial/W1/2026-01-09/input").rglob(pattern))
    raw = file.read_bytes()
    file.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises(ValueError):
        wf._run(root, HEAD, RAW, "open")
    assert built == [4] * 3
    assert not (root / "02-opened.json").exists()


def test_valid_input_must_match_receipt(tmp_path):
    plan, _, _ = wf._freeze(HEAD, RAW)
    data = wf._build(plan.model_copy(update={"sessions": 2}), "W0", 0)[1][0]
    publish_dataset(tmp_path / "input", data)
    with pytest.raises(ValueError, match="manifest mismatch"):
        wf._verify_input(tmp_path, plan.seed, "0" * 64)


def test_changed_commit_in_evidence_is_not_a_checkout_change(study):
    root, _ = study
    wf._run(root, HEAD, RAW, "prepare")
    path = root / "00-frozen.json"
    path.write_bytes(canonical(json.loads(path.read_bytes()) | {"commit": "b" * 40}))
    with pytest.raises(ValueError, match="Changed study evidence"):
        wf._run(root, HEAD, RAW, "open")
    assert not (root / "02-opened.json").exists()
