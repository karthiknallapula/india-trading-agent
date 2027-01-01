"""Check Windows CI coverage using actual pytest collection without running nested tests."""

import runpy
import subprocess
import sys
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GROUPS = runpy.run_path(str(ROOT / "tools/ci_partitions.py"))["GROUPS"]


def _collect(*args):
    output = subprocess.check_output(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *args],
        cwd=ROOT,
        encoding="utf-8",
    )
    nodes = Counter(
        line for line in output.splitlines() if line.startswith("tests/") and "::" in line
    )
    assert nodes
    return nodes


def test_windows_matrix_covers_every_test_once():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    groups = [
        line.split()[-1]
        for line in workflow.splitlines()
        if line.strip().startswith("group: ") and "${{" not in line
    ]
    assert sorted(groups) == sorted(["all", "core", *GROUPS])
    expected = _collect()
    combined = Counter()
    for group in ("core", *GROUPS):
        nodes = _collect("-p", "tools.ci_partitions", "--ci-group", group)
        assert not combined.keys() & nodes.keys()
        combined.update(nodes)
    assert combined == expected
