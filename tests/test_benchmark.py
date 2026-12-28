"""Exercise the offline benchmark CLI without imposing a timing target."""

import json
import subprocess
import sys
from pathlib import Path
from statistics import median

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMMAND = [sys.executable, "-m", "benchmarks.offline"]


def test_baseline_provenance():
    baseline = json.loads((ROOT / "benchmarks/baseline-linux.json").read_text())
    assert baseline["baseline_revision_kind"] == "first_published_sample"
    assert baseline["baseline_revision"] == "4737619b8d0c0358ce0cfb29f7c51d31fcd6ae00"
    assert baseline["workload"]["replay_hashes"] == [
        "1173817c06e68c723548f1d1709ec9341fc3fe3f1fad01a308a20f8a8beebff7",
        "647179dde9b064abc0ec83a08e7a2097c5a1ace79ffcfefb558521c6ba11d8a6",
    ]
    refresh = baseline["replay_hash_refresh"]
    assert refresh["revision"] == "3e6c50e09976bf017ac5909072ca98626ed19cc6"
    assert refresh["replay_hashes"] == [
        "687db041a7d1bfa967dc8355e03c7ce6445f24dc52cb260e0c88c01ae08df07b",
        "8801009555e12dee338e68fd66122fc46483eff5e442fba689c5959de733a270",
    ]


def test_benchmark_workload(tmp_path):
    output = tmp_path / "nested" / "sample.json"
    subprocess.run(
        [*COMMAND, "--warmups", "0", "--repeats", "1", "--output", str(output)],
        cwd=ROOT,
        check=True,
    )
    actual = json.loads(output.read_text())
    baseline = json.loads((ROOT / "benchmarks/baseline-linux.json").read_text())
    assert actual["schema"] == baseline["schema"] == "m1-r15-v1"
    # Preserve the historical timing sample. RC-3.18 changed reserves and
    # episode budgets, so validate the replay against the current base case.
    rows = (ROOT / "tests/golden/replay.sha256").read_text().splitlines()
    base = next(row.split()[1:] for row in rows if row.startswith("base "))
    assert actual["workload"] == {**baseline["workload"], "replay_hashes": base}
    assert actual["workload"]["events"] == 200
    assert actual["workload"]["rows"] == 1101
    assert actual["workload"]["query_rows"] == 470
    assert actual["stages"].keys() == baseline["stages"].keys()
    for report, count in ((actual, 1), (baseline, 7)):
        assert report["repeats"] == count
        for stage in report["stages"].values():
            values = stage["samples_ns"]
            assert len(values) == count and min(values) >= 0
            assert stage["median_ms"] == median(values) / 1e6
            assert stage["min_ms"] == min(values) / 1e6
            assert stage["max_ms"] == max(values) / 1e6
        seconds = report["stages"]["session"]["median_ms"] / 1000
        assert report["slots_per_second"] == pytest.approx(48 / seconds)
        assert report["events_per_second"] == pytest.approx(200 / seconds)


@pytest.mark.parametrize(
    "args", [["--repeats", "0"], ["--warmups", "-1"], ["--output", "existing"]]
)
def test_invalid_benchmark_request(tmp_path, args):
    output = tmp_path / "existing"
    output.write_text("preserve")
    command = args if args[0] != "--output" else ["--output", str(output)]
    result = subprocess.run([*COMMAND, *command], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert (
        "Invalid repetition count" if args[0] != "--output" else "Choose a new output file"
    ) in result.stderr
    assert output.read_text() == "preserve"
