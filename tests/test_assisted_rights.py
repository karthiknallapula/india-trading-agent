"""Offline policy matching and rights assistance on disposable synthetic evidence."""

import json
from hashlib import sha256

import pytest
from test_pilot_decision import DAY, NOW
from test_pilot_prepare import NAME, assist, store  # noqa: F401

from trading.data import private_store
from trading.data.pilot_alignment import approvals as a
from trading.data.pilot_alignment import preflight as pf
from trading.data.pilot_alignment import prepare as p
from trading.data.pilot_alignment.prepare import rights as r
from trading.domain.encoding import canonical_json

CONTENT = b"synthetic policy"
PAGE = b"<article>" + CONTENT + b"</article>"


@pytest.fixture
def selected(store, monkeypatch):  # noqa: F811
    root, _ = store
    monkeypatch.setattr(r, "ARTICLE", sha256(CONTENT).hexdigest())
    p.run("draft", NAME, NOW)
    assert assist("1", "1", "1", "SELECT")["status"] == "SELECTED"
    (root / r.POLICY_FILE).write_bytes(PAGE)
    return root


def test_redacted_private_draft(selected, monkeypatch):
    path = selected / "scope-a-rights.json"
    before = path.read_bytes()
    read = private_store.read

    def proofs_only(pin, *store_args):
        assert store_args == a.STORE
        return read(pin, *store_args)

    monkeypatch.setattr(private_store, "read", proofs_only)
    result = p.run("rights", NAME, NOW)
    assert result["status"] == "RIGHTS_DRAFT" and not result["signed"]
    assert result["candidates"]["proof"] == 1
    rows = p._load(selected / r.ASSISTED)["rows"]
    assert set(result["rights_gaps"]) == set(rows)
    for key, row in rows.items():
        assert row["input_pin"] not in json.dumps(result)
        assert row["retrieved_at"] is None and row["entitlement"] is None
        if key in ("history", "native"):
            assert row["terms_digest"] == r.ARTICLE and row["deletion_conditions"] is None
        else:
            assert row["terms_digest"] is None and row["permitted_processing"] is None
    assert r.ARTICLE not in str(result) and str(selected) not in str(result)
    assert read(r.ARTICLE, *a.STORE) == CONTENT
    assert p.run("rights", NAME, NOW)["gaps"] == ["OUTPUT_EXISTS"]
    assert path.read_bytes() == before
    for stage in ("check-rights", "prepare-assisted"):
        assert p.run(stage, NAME, NOW)["status"] == "BLOCKED"


@pytest.mark.parametrize("page", [b"", PAGE + PAGE, PAGE.replace(b"policy", b"new"), b"html"])
def test_policy_changed(selected, page):
    (selected / r.POLICY_FILE).write_bytes(page)
    assert p.run("rights", NAME, NOW)["gaps"] == ["POLICY_MISSING_OR_CHANGED"]
    assert not (selected / r.ASSISTED).exists()
    assert not private_store.directory(a.STORE[0]).exists()


def complete(root):
    p.run("rights", NAME, NOW)
    path = root / r.ASSISTED
    doc = p._load(path)
    for key, row in doc["rows"].items():
        row.update(entitlement="local fixture", retrieved_at=(NOW - DAY).isoformat())
        if key in ("history", "native"):
            row["deletion_conditions"] = "fixture revocation"
        else:
            row.update(
                provider="fixture",
                terms_digest=a.retain(b"fixture terms"),
                storage="PRIVATE_LOCAL",
                permitted_processing="PRIVATE_ENGINEERING",
                retain_until=(NOW + DAY).isoformat(),
                delete_by=(NOW + 2 * DAY).isoformat(),
            )
    path.write_bytes(canonical_json(doc))
    return path, doc


def test_complete(selected):
    complete(selected)
    assert p.run("check-rights", NAME, NOW)["status"] == "REVIEW"
    assert not (selected / "scope-a-pins.json").exists()
    result = p.run("prepare-assisted", NAME, NOW)
    assert result["status"] == "PREPARED" and result["historical_acceptance"] == "BLOCKED"
    pins = pf.Pins.model_validate_json((selected / "scope-a-pins.json").read_bytes())
    assert pf.inspect(NAME, NOW, pins)["selected_bytes_verified"]


@pytest.mark.parametrize(
    "change", ["source", "role", "pin", "terms", "scope", "date", "baseline", "archive", "proof"]
)
def test_block_changes(selected, change):
    path, doc = complete(selected)
    row = doc["rows"]["history"]
    if change == "source":
        doc["source"] = "a" * 64
    elif change == "role":
        doc["rows"]["sensitive"] = {}
    elif change == "pin":
        row["input_pin"] = "a" * 64
    elif change == "terms":
        row["terms_digest"] = a.retain(b"unrelated")
    elif change == "scope":
        row["permitted_processing"] = "PRIVATE_AND_INDEPENDENT"
    elif change == "date":
        row["retrieved_at"] = (NOW + DAY).isoformat()
    elif change == "baseline":
        (selected.parent / NAME).write_bytes(b"changed")
    elif change == "proof":
        (private_store.directory(a.STORE[0]) / (r.ARTICLE + a.STORE[1])).unlink()
    else:
        folder, suffix, _ = pf.STORES["history"]
        (private_store.directory(folder) / (row["input_pin"] + suffix)).write_bytes(b"changed")
    path.write_bytes(canonical_json(doc))
    result = p.run("prepare-assisted", NAME, NOW)
    assert result["status"] == "BLOCKED" and "sensitive" not in str(result)
    assert not (selected / "scope-a-pins.json").exists()
