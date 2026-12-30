"""Keep the proposal aligned with the diagnostic without changing its behavior."""

import ast
import inspect
import re
from pathlib import Path

from trading.data.pilot_alignment import readiness


def test_every_pilot_blocker_has_one_class_and_source():
    source = ast.parse(inspect.getsource(readiness.summarize))
    codes = set()
    for node in ast.walk(source):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "blockers" for t in node.targets
        ):
            codes.update(ast.literal_eval(node.value))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "blockers.append":
            codes.add(ast.literal_eval(node.args[0]))

    doc = Path(__file__).resolve().parents[1] / "docs" / "historical-acceptance.md"
    rows = re.findall(
        r"^\| ([A-Z_]+) \| ([^|]+) \| (Required|Correct|Limited) \| ([^|]+) \|$",
        doc.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    classes = {code: kind for code, _, kind, _ in rows}
    assert len(rows) == len(classes) == len(codes) == 24
    assert set(classes) == codes
    for code in ("DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY", "INDEPENDENT_ACCEPTANCE"):
        assert classes[code] == "Required"
