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


def test_execution_proof_requires_each_assigned_id_once(tmp_path):
    from types import SimpleNamespace

    proof = runpy.run_path(str(ROOT / "tools/ci_partitions.py"))["ExecutionProof"]
    output = tmp_path / "output"
    plan = [("a", "core"), ("b", "core"), ("c", "execution"), ("d", "replay")]
    session = SimpleNamespace(config=SimpleNamespace(option=SimpleNamespace(collectonly=False)))
    for ids in ([], ["a"], ["a", "a"], ["a", "c"]):
        p = proof("core", plan, output)
        session.exitstatus = 0
        for node in ids:
            p.pytest_runtest_logfinish(node)
        p.pytest_sessionfinish(session, 0)
        assert session.exitstatus == 1 and not output.exists()
    for group in ("core", *GROUPS):
        p = proof(group, plan, output)
        session.exitstatus = 0
        for node, owner in plan:
            if group == owner:
                p.pytest_runtest_logfinish(node)
        p.pytest_sessionfinish(session, 0)
        assert session.exitstatus == 0
    values = dict(line.split("=") for line in output.read_text().splitlines())
    assert set(values) == {"core", *GROUPS} and len(set(values.values())) == 1


def test_windows_step_and_aggregate_contract():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    step = workflow.split("      - name: Run Windows tests", 1)[1].split("      - name:", 1)[0]
    assert [line.strip() for line in step.splitlines() if line.strip().startswith("if:")] == [
        "if: runner.os == 'Windows'"
    ]
    assert '--rootdir=. --ci-output="$env:GITHUB_OUTPUT"' in step
    gate = workflow.split("  windows-validation:", 1)[1]
    for group in ("core", *GROUPS):
        assert f"{group}: ${{{{ steps.windows.outputs.{group} }}}}" in workflow
        assert f"{group.upper()}: ${{{{ needs.validation.outputs.{group} }}}}" in gate
    if sys.platform.startswith("linux"):
        import os
        import textwrap

        command = textwrap.dedent(gate.split("run: |", 1)[1])
        good = dict(
            os.environ, RESULT="success", CORE="a" * 64, EXECUTION="a" * 64, REPLAY="a" * 64
        )

        def check(**updates):
            return subprocess.run(["bash", "-ec", command], env=good | updates).returncode

        assert check() == 0
        assert check(EXECUTION="") and check(REPLAY="") and check(CORE="")
        assert check(REPLAY="b" * 64) and check(RESULT="failure")


def test_external_step_output_does_not_change_root(tmp_path):
    output = tmp_path / "step output"
    output.touch()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "tools.ci_partitions",
            "--ci-group",
            "execution",
            "--rootdir=.",
            f"--ci-output={output}",
            "tests/test_cancel_boundary.py::test_registration_pin",
        ],
        cwd=ROOT,
        check=True,
    )
    assert output.read_text().startswith("execution=")
