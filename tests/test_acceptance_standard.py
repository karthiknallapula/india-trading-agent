"""Keep the frozen standard aligned with the diagnostic without changing its behavior."""

import ast
import inspect
from pathlib import Path

from trading.data.pilot_alignment import readiness


def test_every_pilot_blocker_has_one_class_and_source():
    source = ast.parse(inspect.getsource(readiness.summarize))
    codes = set()
    for node in ast.walk(source):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "blockers" for t in node.targets
        ):
            mandatory = set(ast.literal_eval(node.value))
            codes.update(mandatory)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "blockers.append":
            codes.add(ast.literal_eval(node.args[0]))

    doc = Path(__file__).resolve().parents[1] / "docs" / "historical-acceptance.md"
    rows = [
        line.strip("|").split(" | ")
        for line in doc.read_text(encoding="utf-8").splitlines()
        if line.startswith("| ") and line.count("|") == 6 and not line.startswith("| Code |")
    ]
    classes = {}
    for code, source, a, b, note in rows:
        assert source.strip() and note.strip()
        assert b in {"Required", "Correct", "Limited"}
        assert a in {"Required", "Correct", "Limited", "Deferred"}
        classes[code.strip()] = (a, b)
    assert len(rows) == len(classes) == len(codes) == 24
    assert set(classes) == codes
    for code in ("DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY"):
        assert classes[code] == ("Required", "Required")
    for code in ("INDEPENDENT_ACCEPTANCE", "INDEPENDENT_INTRADAY_COMPARISON"):
        assert classes[code] == ("Deferred", "Required")
    assert classes["NATIVE_FIVE_CONFLICT"] == ("Correct", "Correct")
    from hashlib import sha256

    from trading.data.pilot_alignment import decision

    assert sha256(doc.read_bytes()).hexdigest() == decision.POLICY
    assert classes == decision.RULES
    assert mandatory == decision.MANDATORY
