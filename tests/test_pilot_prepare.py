"""Private Scope A preparation with synthetic inputs only."""

import json
import socket
import sys
from pathlib import Path

import pytest
from test_pilot_decision import DAY, NOW

from trading.data import private_store
from trading.data.pilot_alignment import approvals as a
from trading.data.pilot_alignment import preflight as pf
from trading.data.pilot_alignment import prepare as p
from trading.data.pilot_alignment.prepare import __main__ as cli
from trading.domain.encoding import canonical_json

NAME = "pilot-" + "a" * 32 + ".json"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(socket, "socket", lambda *args, **kw: pytest.fail("network"))
    pins = {
        k: private_store.publish(k.encode(), *pf.STORES[k])
        for k in ("history", "snapshot", "native")
    }
    root = private_store.directory(p.FOLDER)
    (root.parent / NAME).write_bytes(b"private baseline")
    return root, pins


def test_draft_private_and_exclusive(store, monkeypatch, capsys):
    root, pins = store
    second = private_store.publish(b"second", *pf.STORES["history"])
    monkeypatch.setattr(sys, "argv", ["cli", "draft", NAME])
    with monkeypatch.context() as guard:
        original = Path.open

        def writes_only(path, mode="r", *args, **kw):
            assert mode == "xb"
            return original(path, mode, *args, **kw)

        guard.setattr(Path, "open", writes_only)
        assert cli.main() == 0
    out, err = capsys.readouterr()
    assert not err and all(v not in out for v in [NAME, str(root), *pins.values(), second])
    assert json.loads(out)["candidates"]["history"] == 2
    path = root / "scope-a-selection.json"
    draft = p._load(path)
    assert draft["select"] == dict.fromkeys(pins)
    assert p.run("select", NAME, NOW)["status"] == "BLOCKED"
    assert p.run("draft", NAME, NOW)["gaps"] == ["OUTPUT_EXISTS"]
    assert p._load(path) == draft
    assert not private_store.directory(a.STORE[0]).exists()


def select(root, pins):
    assert p.run("draft", NAME, NOW)["status"] == "DRAFT"
    path = root / "scope-a-selection.json"
    form = p._load(path)
    form["select"] = pins
    path.write_bytes(canonical_json(form))
    return p.run("select", NAME, NOW)


def fill(root):
    path = root / "scope-a-rights.json"
    rows = p._load(path)
    for row in rows.values():
        row.update(
            provider="fixture",
            entitlement="private test",
            terms_digest=a.retain(b"terms"),
            retrieved_at=(NOW - DAY).isoformat(),
            permitted_processing="PRIVATE_ENGINEERING",
            storage="PRIVATE_LOCAL",
            retain_until=(NOW + DAY).isoformat(),
            delete_by=(NOW + 2 * DAY).isoformat(),
        )
    row = rows["history"]
    del row["retain_until"], row["delete_by"]
    row.update(
        retention="DOCUMENTED_OPEN_ENDED",
        retention_clause="Section 2, indefinite",
        deletion_conditions="Delete on revocation",
    )
    path.write_bytes(canonical_json(rows))
    return path, rows


@pytest.mark.parametrize("omit", [True, False])
def test_roundtrip(store, omit):
    root, pins = store
    if omit:
        pins["native"] = "OMIT"
    assert select(root, pins)["status"] == "SELECTED"
    assert p.run("prepare", NAME, NOW)["status"] == "BLOCKED"
    _, rows = fill(root)
    assert ("native" in rows) != omit
    result = p.run("prepare", NAME, NOW)
    assert result["status"] == "PREPARED" and not result["signed"]
    assert result["historical_acceptance"] == "BLOCKED"
    assert p.run("prepare", NAME, NOW)["gaps"] == ["OUTPUT_EXISTS"]
    selected = pf.Pins.model_validate_json((root / "scope-a-pins.json").read_bytes())
    assert pf.inspect(NAME, NOW, selected)["selected_bytes_verified"]
    assert pf.inspect(NAME, NOW + DAY, selected)["gaps"] == ["RIGHTS_DATES"]
    row = a.OpenEndedRights.model_validate_json(canonical_json(rows["history"]))
    assert not a.current_right(row, NOW, NOW, "B")
    assert not a.current_right(row, NOW - 2 * DAY, NOW, "A")


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "extra",
        "unknown",
        "duplicate",
        "expired",
        "future",
        "terms",
        "baseline",
        "archive",
        "changed",
        "blank",
    ],
)
def test_blocked(store, failure):
    root, pins = store
    select(root, pins)
    path, rows = fill(root)
    row = rows["history"]
    if failure == "missing":
        del row["retention_clause"]
    elif failure == "extra":
        row["delete_by"] = None
    elif failure == "unknown":
        row["retention"] = "UNKNOWN"
    elif failure == "expired":
        rows["baseline"]["retain_until"] = NOW.isoformat()
    elif failure == "future":
        row["retrieved_at"] = (NOW + DAY).isoformat()
    elif failure == "terms":
        row["terms_digest"] = "b" * 64
    elif failure == "baseline":
        (root.parent / NAME).write_bytes(b"changed")
    elif failure == "archive":
        folder, suffix, _ = pf.STORES["history"]
        (private_store.directory(folder) / (pins["history"] + suffix)).write_bytes(b"changed")
    elif failure == "changed":
        row["input_pin"] = pins["native"]
    elif failure == "blank":
        row["deletion_conditions"] = " "
    data = canonical_json(rows)
    if failure == "duplicate":
        data = b'{"history":{},' + data[1:]
    path.write_bytes(data)
    assert p.run("prepare", NAME, NOW)["status"] == "BLOCKED"
    assert not (root / "scope-a-pins.json").exists()
    assert len(pf.candidates(*a.STORE)) == 1


def test_stale_selection(store):
    root, pins = store
    assert select(root, pins | {"history": "a" * 64})["status"] == "BLOCKED"
    assert not (root / "scope-a-rights.json").exists()
