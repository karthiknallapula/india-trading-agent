"""Review guardrails for checked-in code, not a Python sandbox."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

RESEARCH = Path(__file__).resolve().parents[1] / "trading" / "research"
RULE_IMPORTS = {
    "__future__": {"annotations"},
    "decimal": {"ROUND_HALF_EVEN", "Context", "Decimal"},
    "typing": {"TYPE_CHECKING"},
    "trading.domain.reference": {"Direction"},
}
REGISTRY_IMPORTS = {
    "collections.abc": {"Callable"},
    "datetime": {"datetime", "timedelta"},
    "hashlib": {"sha256"},
    "typing": {"Annotated", "Literal", "Self"},
    "pydantic": {"Field", "model_validator"},
    "trading.domain.common": {"Identifier", "Model", "PositiveCount", "Sha256", "UtcTimestamp"},
    "trading.domain.encoding": {"canonical_json"},
    "trading.domain.reference": {"Direction"},
    ".identity": {"logical_key"},
    ".rules.rsi": {"rsi_fixture"},
    ".scanner": {"ScanReport"},
    ".snapshot": {"Feature", "FeatureSnapshot", "FeatureSpec", "IndicatorVersion"},
}


def violations(source, imports):
    tree = ast.parse(source)
    type_only = {
        stmt
        for guard in tree.body
        if isinstance(guard, ast.If)
        and isinstance(guard.test, ast.Name)
        and guard.test.id == "TYPE_CHECKING"
        for stmt in guard.body
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield node.lineno
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            names = {item.name for item in node.names}
            if node in type_only and module == "trading.research.snapshot" and names == {"Feature"}:
                continue
            if not names <= imports.get(module, set()):
                yield node.lineno
        elif isinstance(node, ast.Name) and node.id in {
            "open",
            "__import__",
            "eval",
            "exec",
            "compile",
        }:
            yield node.lineno
        elif isinstance(node, ast.Attribute) and node.attr in {
            "today",
            "now",
            "utcnow",
            "fromtimestamp",
            "read_bytes",
            "write_bytes",
            "read_text",
            "write_text",
            "open",
            "import_module",
        }:
            yield node.lineno


def test_source_dependencies():
    registry = RESEARCH / "strategy.py"
    rules = sorted((RESEARCH / "rules").rglob("*.py"))
    assert RESEARCH / "rules" / "rsi.py" in rules
    for path in [registry, *rules]:
        imports = REGISTRY_IMPORTS if path == registry else RULE_IMPORTS
        lines = list(violations(path.read_text(encoding="utf-8"), imports))
        assert not lines, (path, lines)


@pytest.mark.parametrize(
    "source",
    [
        "import duckdb as db",
        "from trading.data import storage",
        "from ...data.storage import query_as_of",
        "from .scanner import scan",
        "from trading.execution.contracts import AuthorizedOrder",
        "from trading.simulation.clock import Clock",
        "from pathlib import Path",
        "from time import time as clock",
        "from trading.research.snapshot import Feature",
        "def rule():\n    import os",
        "open('input')",
        "datetime.now()",
        "__import__('duckdb')",
    ],
)
def test_guard_detects_forbidden_dependency(source):
    for imports in (RULE_IMPORTS, REGISTRY_IMPORTS):
        assert list(violations(source, imports)), source


def test_standalone_rule_import():
    script = """
import sys
from trading.research.rules.rsi import rsi_fixture
assert callable(rsi_fixture)
blocked = ('trading.data', 'trading.simulation', 'trading.execution', 'trading.research.scanner',
           'trading.research.snapshot', 'trading.research.timing', 'duckdb', 'pyarrow', 'pandas')
unexpected = sorted(name for name in sys.modules if name.startswith(blocked))
if unexpected:
    raise RuntimeError(unexpected)
"""
    subprocess.run([sys.executable, "-c", script], cwd=RESEARCH.parents[1], check=True)
