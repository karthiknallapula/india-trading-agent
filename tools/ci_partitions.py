"""Opt-in Windows CI partitions. Collect the same suite on every runner."""

import json
from hashlib import sha256
from pathlib import Path

# Keep module fixtures together. Rebalance using the CI duration reports.
GROUPS = {
    "execution": ("cancel_boundary", "close_intervention", "execution_costs", "execution_stress"),
    "replay": ("reentry", "replay", "syn5_stress", "synthetic_properties", "worlds"),
}


def pytest_addoption(parser):
    parser.addoption("--ci-output", type=Path)
    parser.addoption("--ci-group", choices=["core", *GROUPS])


def pytest_collection_modifyitems(config, items):
    group = config.getoption("--ci-group")
    if group is None:
        return
    owners = {}
    for name, modules in GROUPS.items():
        for module in modules:
            path = config.rootpath / "tests" / f"test_{module}.py"
            if path in owners or not path.is_file():
                raise ValueError(f"Duplicate or missing partition file: {path}")
            owners[path] = name

    selected, excluded = [], []
    assignment = []
    for item in items:
        target = owners.get(Path(item.path), "core")
        assignment.append((item.nodeid, target))
        (selected if target == group else excluded).append(item)
    config.hook.pytest_deselected(items=excluded)
    items[:] = selected
    output = config.getoption("--ci-output")
    if output is not None:
        config.pluginmanager.register(ExecutionProof(group, assignment, output))


class ExecutionProof:
    """Publish the same assignment digest only after this leg finished its exact share."""

    def __init__(self, group, assignment, output):
        self.group = group
        self.assignment = assignment
        self.output = output
        self.finished = []

    def pytest_runtest_logfinish(self, nodeid):
        self.finished.append(nodeid)

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus or session.config.option.collectonly:
            return
        expected = [node for node, owner in self.assignment if owner == self.group]
        if not expected or sorted(expected) != sorted(self.finished):
            session.exitstatus = 1
            return
        digest = sha256(json.dumps(sorted(self.assignment)).encode()).hexdigest()
        with self.output.open("a", encoding="utf-8") as out:
            print(f"{self.group}={digest}", file=out)
        print(f"Verified {len(expected)} completed {self.group} test IDs against {digest}")
