"""Opt-in Windows CI partitions. Collect the same suite on every runner."""

from pathlib import Path

# Keep module fixtures together. Rebalance using the CI duration reports.
GROUPS = {
    "execution": ("cancel_boundary", "close_intervention", "execution_costs", "execution_stress"),
    "replay": ("reentry", "replay", "syn5_stress", "synthetic_properties", "worlds"),
}


def pytest_addoption(parser):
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
    for item in items:
        target = owners.get(Path(item.path), "core")
        (selected if target == group else excluded).append(item)
    config.hook.pytest_deselected(items=excluded)
    items[:] = selected
