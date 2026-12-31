import json
import shutil
import socket
import subprocess
from decimal import Decimal as D
from decimal import localcontext
from hashlib import sha256
from pathlib import Path

import pytest

from trading.data.storage import manifest_digest, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation import evaluation as ev
from trading.simulation import history, walkforward
from trading.simulation.events import canonical


def day(trades, gross, fees, fixed):
    return dict(
        trades=trades,
        gross=D(gross),
        fees=D(fees),
        fixed=D(fixed),
        net=D(gross) - D(fees) - D(fixed),
    )


def test_day_clusters_and_distinct_cost_denominators():
    result = ev._statistics([day(3, 12, 3, 2), day(1, -4, 1, 2)])
    assert result["variable_net_per_trade"] == 1
    assert result["net_per_session"] == 0
    assert result["total_costs"] == 8
    assert result["positive_days"] == result["negative_days"] == 1
    interval = result["bootstrap_95"]
    assert interval["resamples"] == 4
    assert interval["net_per_session"] == dict(low=-7, high=7, status="DESCRIPTIVE")
    assert interval["variable_net_per_trade"] == dict(low=-5, high=3, status="DESCRIPTIVE")


def test_zero_trades_single_day_and_enumeration_limit():
    empty = day(0, 0, 0, 3)
    single = ev._statistics([empty])
    assert single["variable_net_per_trade"] is None
    assert single["net_per_session"] == -3
    assert single["bootstrap_95"]["status"] == "INSUFFICIENT_DAYS"
    mixed = ev._statistics([empty, day(2, 6, 1, 3)])
    assert mixed["variable_net_per_trade"] == D("2.5")
    assert mixed["bootstrap_95"]["variable_net_per_trade"]["status"] == "UNDEFINED_ZERO_TRADES"
    with pytest.raises(ValueError):
        ev._statistics([])
    with pytest.raises(ValueError):
        ev._statistics([empty] * 6)


def test_adjustment_counts_failed_controls():
    assert ev.bonferroni(dict(W0=None, W1=D("0.04"), W2=D("0.5"))) == dict(
        W0=None, W1=D("0.12"), W2=1
    )
    with pytest.raises(ValueError):
        ev.bonferroni(dict(W1=D("0.04"), W2=D("0.5")))
    for bad in (True, D("-1"), D("NaN"), D("1.01")):
        with pytest.raises(ValueError):
            ev.bonferroni(dict(W0=bad, W1=None, W2=None))


@pytest.fixture
def study(tmp_path, monkeypatch):
    # Build a miniature receipt chain without reading any local study results.
    registration = (Path(__file__).resolve().parents[1] / ev.STUDY).read_bytes()
    target = tmp_path / ev.STUDY
    target.parent.mkdir()
    target.write_bytes(registration)
    root = tmp_path / "runs" / "syn3" / ev.PIN
    config = json.loads(registration)
    source = tmp_path / "sample"
    manifest = manifest_digest(publish_dataset(source, generate_session(config["seed"])))

    def write(path, value):
        raw = canonical(value)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    folds = [
        dict(day=d, phase=p, experiment=d, spec=dict(day=d)) for p in ev.PHASES for d in config[p]
    ]
    pin = write(
        root / "00-frozen.json",
        dict(folds=folds, commit="a" * 40, registration_sha256=ev.PIN, mode="SYNTHETIC_ONLY"),
    )
    digests = {}
    for stage in ("initial", "holdout"):
        results = {}
        for world, gross in config["daily_gross"].items():
            folder = root / stage / world
            records = []
            for fold in folds:
                if (stage == "holdout") != (fold["phase"] == "holdout"):
                    continue
                date = fold["day"]
                shutil.copytree(source, folder / date / "input")
                report = dict(
                    result="COMPLETE",
                    open={},
                    fee_status="FINAL",
                    run_id=world + date,
                    manifest=manifest,
                    episodes=[dict(closed=1, gross_realized=gross)],
                    balance=dict(fees=24, fixed=0, cash=10000 + gross - 24),
                )
                files = {"report.json": report, "spec.json": fold["spec"]}
                hashes = {k: write(folder / date / k, files.get(k, {})) for k in ev.EXPORTS}
                records.append(
                    dict(
                        **fold,
                        run_id=world + date,
                        manifest=manifest,
                        opening=10000,
                        closing=10000 + gross - 24,
                        sha256=hashes,
                        metrics=dict(gross=gross, fees=24, fixed=0, episodes=1, net=gross - 24),
                    )
                )
            results[world] = dict(
                world_sha256=write(folder / "world.json", world), sessions=records
            )
        digests[stage] = write(root / stage / "results.json", results)
    ready = write(root / "01-validated.json", dict(previous=pin, results=digests["initial"]))
    opened = write(
        root / "02-opened.json", dict(previous=ready, commit="a" * 40, registration_sha256=ev.PIN)
    )
    complete = write(root / "03-complete.json", dict(previous=opened, results=digests["holdout"]))
    monkeypatch.setattr(ev, "COMPLETE", complete)
    return tmp_path, root


def test_deterministic_read_only_report(study, monkeypatch):
    repo, root = study

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external access or replay")

    for module, name in (
        (walkforward, "_run"),
        (walkforward, "_build"),
        (subprocess, "Popen"),
        (socket, "socket"),
        (Path, "write_bytes"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    result = ev.evaluate(repo)
    assert result["status"] == "DESCRIPTIVE_ONLY" and result["trading_authorized"] is False
    with localcontext() as ctx:
        ctx.prec = 2
        assert canonical(ev.evaluate(repo)) == canonical(result)
    assert before == {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    assert result["multiple_testing"]["adjusted"] == dict.fromkeys(ev.CONTROLS)
    for world, report in result["worlds"].items():
        assert len(result["trial_log"][world]["run_ids"]) == 5
        assert [report["phases"][p]["sessions"] for p in ev.PHASES] == [2, 2, 1]
        interval = report["all_days_descriptive"]["bootstrap_95"]
        assert interval["resamples"] == 3125
        assert interval["net_per_session"]["status"] == "DEGENERATE"


@pytest.mark.parametrize(
    "file",
    [
        "00-frozen.json",
        "01-validated.json",
        "02-opened.json",
        "03-complete.json",
        "initial/results.json",
        "holdout/results.json",
    ],
)
def test_altered_chain_blocks_all(study, file):
    repo, root = study
    (root / file).write_bytes(b"{}")
    result = ev.evaluate(repo)
    assert result["status"] == "BLOCKED" and "worlds" not in result
    assert all(t["status"] == "BLOCKED" for t in result["trial_log"].values())


@pytest.mark.parametrize(
    "file", ["world.json", "2026-01-12/report.json", "2026-01-12/economic.jsonl"]
)
def test_corrupted_variant_remains_in_trial_log(study, file):
    repo, root = study
    (root / "holdout" / "W1" / file).write_bytes(b"altered")
    result = ev.evaluate(repo)
    assert result["status"] == "BLOCKED" and "worlds" not in result
    assert result["trial_log"]["W1"]["status"] == "FAILED"
    assert result["trial_log"]["W2"]["status"] == "VERIFIED"
    assert result["multiple_testing"]["family_size"] == 3


def test_evaluation_rejects_changed_holdout_input(study):
    repo, root = study
    file = next((root / "holdout/W1/2026-01-12/input").rglob("reference.json"))
    file.write_bytes(b"{}")
    result = ev.evaluate(repo)
    assert result["status"] == "BLOCKED" and "worlds" not in result
    assert result["trial_log"]["W1"]["status"] == "FAILED"
    assert result["trial_log"]["W2"]["status"] == "VERIFIED"


def test_fresh_walkforward_to_evaluation(tmp_path, monkeypatch):
    """Exercise the full receipt chain in an isolated registry with real replays."""
    raw = (Path(__file__).resolve().parents[1] / ev.STUDY).read_bytes()
    registration = tmp_path / ev.STUDY
    registration.parent.mkdir()
    registration.write_bytes(raw)
    root = tmp_path / "runs" / "syn3" / ev.PIN
    commit = "c" * 40
    assert walkforward._run(root, commit, raw, "prepare")["event"] == "VALIDATED"
    assert not (root / "holdout").exists()
    complete = walkforward._run(root, commit, raw, "open")
    assert complete["event"] == "COMPLETE"
    assert walkforward._run(root, commit, raw, "verify") == complete

    # Only the test registry's anchor differs. Keep production verification intact.
    digest = sha256(canonical(complete)).hexdigest()
    assert digest != ev.COMPLETE
    assert ev.evaluate(tmp_path)["status"] == "BLOCKED"
    with monkeypatch.context() as patch:
        patch.setattr(ev, "COMPLETE", digest)
        result = ev.evaluate(tmp_path)
        proof = history.holdout(tmp_path, opening=complete["previous"], completion=digest)
        assert proof["evaluation_sha256"] == sha256(canonical(result)).hexdigest()
    assert result["status"] == "DESCRIPTIVE_ONLY"
    assert result["source_commit"] == commit
    assert result["trading_authorized"] is False
    expected = {"W0": D("-119.80"), "W1": D("40.20"), "W2": D("-79.80")}
    assert result["worlds"].keys() == expected.keys()
    for world, net in expected.items():
        trial = result["trial_log"][world]
        assert trial["status"] == "VERIFIED"
        assert len(set(trial["run_ids"])) == 5
        report = result["worlds"][world]
        assert [report["phases"][phase]["sessions"] for phase in ev.PHASES] == [2, 2, 1]
        totals = report["all_days_descriptive"]
        assert totals["sessions"] == 5 and totals["closed_trades"] == 10
        assert totals["net"] == net
