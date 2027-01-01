"""Read actual synthetic capture formats. No network, accounts or private production files."""

import json
import shutil
import socket
from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_assisted_rights import CONTENT, PAGE
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_native_five import LATER, NOW, inputs, payload
from test_pilot_decision import DAY

from trading.data import native_five, private_store
from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.pilot_alignment import approvals as a
from trading.data.pilot_alignment import preflight as pf
from trading.data.pilot_alignment import prepare as p
from trading.data.pilot_alignment.prepare import provenance as pv
from trading.data.pilot_alignment.prepare import rights as r
from trading.domain.encoding import canonical_json


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    root = tmp_path_factory.mktemp("source")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("LOCALAPPDATA", str(root))
        capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
        body = inputs()
        report = pilot._save(*pilot._batch(body, AT), AT)
        pin = archive.store(body, LATER)
        native_five.store(payload(), SimpleNamespace(history=pin, received=LATER), NOW)
    return root, report


@pytest.fixture
def local(source, tmp_path, monkeypatch):
    original, name = source
    shutil.copytree(original, tmp_path, dirs_exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(r, "ARTICLE", sha256(CONTENT).hexdigest())
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: pytest.fail("network"))
    root = private_store.directory(p.FOLDER)

    def start(native="1"):
        assert p.run("draft", name, NOW)["status"] == "DRAFT"
        answers = iter(["1", "1", native, "SELECT"])
        assert p.run("assist", name, NOW, ask=lambda prompt: next(answers))["status"] == "SELECTED"
        (root / r.POLICY_FILE).write_bytes(PAGE)
        assert p.run("rights", name, NOW)["status"] == "RIGHTS_DRAFT"

    def run(stage="provenance", method="FETCH", now=NOW):
        answers = iter(["INSPECT", method])
        return p.run(stage, name, now, ask=lambda prompt: next(answers))

    return root, name, start, run


@pytest.mark.parametrize("method", ["FETCH", "OBSERVED"])
def test_receipts(local, method):
    root, name, start, run = local
    start()
    original = (root / r.ASSISTED).read_bytes()
    result = run(method=method)
    assert result["status"] == "PROVENANCE_DRAFT" and result["gaps"] == ["RIGHTS_REQUIRED"]
    assert result["historical_acceptance"] == "BLOCKED" and not result["signed"]
    assert result["provenance"]["missing_receipts"] == ([] if method == "FETCH" else ["snapshot"])
    doc = p._load(root / pv.OUTPUT)
    rows = doc["rows"]
    assert rows["baseline"]["provider"].startswith("ITA local")
    assert rows["baseline"]["retrieved_at"] == AT.isoformat()
    assert rows["history"]["retrieved_at"] == LATER.isoformat()
    assert rows["native"]["retrieved_at"] == NOW.isoformat()
    assert rows["snapshot"]["retrieved_at"] == (AT.isoformat() if method == "FETCH" else None)
    assert rows["snapshot"]["terms_digest"] is None and rows["baseline"]["storage"] is None
    assert all(row["entitlement"] is None for row in rows.values())
    assert all(
        x not in json.dumps(result)
        for x in [
            str(root),
            name,
            AT.isoformat(),
            doc["source"],
            *(row["input_pin"] for row in rows.values()),
        ]
    )
    assert (root / r.ASSISTED).read_bytes() == original
    assert run()["gaps"] == ["OUTPUT_EXISTS"]
    assert run("check-provenance")["status"] == "BLOCKED"


def test_no_consent(local, monkeypatch):
    root, name, start, _ = local
    start()
    monkeypatch.setattr(a, "_file_pin", lambda *args: pytest.fail("baseline read"))
    assert p.run("provenance", name, NOW)["gaps"] == ["INTERACTIVE_TERMINAL_REQUIRED"]
    assert p.run("provenance", name, NOW, ask=lambda prompt: "")["gaps"] == ["SELECTION_CANCELLED"]
    assert not (root / pv.OUTPUT).exists()


@pytest.mark.parametrize(
    "case", ["host", "source", "history", "time", "future", "payload", "date", "prior"]
)
def test_bad_provenance(local, case):
    root, _, start, run = local
    key = "snapshot" if case == "source" else "native" if case in ("history", "time") else "history"
    folder, suffix, limit = pf.STORES[key]
    (path,) = private_store.directory(folder).glob("*" + suffix)
    if case in ("host", "source", "history", "time", "prior"):
        doc = json.loads(path.read_bytes())
        if case == "host":
            doc["host"] = "invalid"
        if case == "source":
            doc["expected_source"] = "invalid"
        if case == "history":
            doc["history_pin"] = "a" * 64
        if case == "time":
            doc["batch_received_utc"] = LATER.isoformat()
        if case == "prior":
            doc["responses"][0]["sha256"] = "a" * 64
        path.unlink()
        private_store.publish(canonical_json(doc), folder, suffix, limit)
    start()
    if case == "payload":
        path.write_bytes(b"changed")
    if case == "date":
        form = p._load(root / r.ASSISTED)
        form["rows"]["history"]["retrieved_at"] = AT.isoformat()
        (root / r.ASSISTED).write_bytes(canonical_json(form))
    assert run(now=LATER if case == "future" else NOW)["gaps"] == ["PROVENANCE_CONFLICT"]
    assert not (root / pv.OUTPUT).exists()


def test_completed_without_native(local):
    root, name, start, run = local
    start("OMIT")
    assert run()["status"] == "PROVENANCE_DRAFT"
    path = root / pv.OUTPUT
    doc = p._load(path)
    assert "native" not in doc["rows"]
    for key, row in doc["rows"].items():
        row["entitlement"] = "test"
        if key == "history":
            row["deletion_conditions"] = "fixture"
        else:
            row.update(
                terms_digest=a.retain(b"fixture"),
                retain_until=(NOW + DAY).isoformat(),
                delete_by=(NOW + DAY).isoformat(),
                storage="PRIVATE_LOCAL",
                permitted_processing="PRIVATE_ENGINEERING",
            )
    path.write_bytes(canonical_json(doc))
    assert run("check-provenance")["status"] == "REVIEW"
    assert run("prepare-provenance")["status"] == "PREPARED"
    doc["rows"]["history"]["retrieved_at"] = AT.isoformat()
    path.write_bytes(canonical_json(doc))
    assert run("check-provenance")["status"] == "BLOCKED"


def test_cli_redacts(local, monkeypatch, capsys):
    import sys

    from trading.data.pilot_alignment.prepare import __main__ as cli

    root, name, start, _ = local
    start()
    monkeypatch.setattr(sys, "argv", ["cli", "provenance", name])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(cli, "datetime", type("Clock", (), {"now": lambda tz: NOW}))
    replies = iter(["INSPECT", "OBSERVED"])
    monkeypatch.setattr("builtins.input", lambda: next(replies))
    assert cli.main() == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["status"] == "PROVENANCE_DRAFT"
    assert all(x not in out + err for x in [name, str(root), AT.isoformat(), r.ARTICLE])


def test_imported_retrieval_cannot_follow_observation(local):
    root, _, start, run = local
    start()
    run(method="OBSERVED")
    path = root / pv.OUTPUT
    doc = p._load(path)
    doc["rows"]["snapshot"]["retrieved_at"] = LATER.isoformat()
    path.write_bytes(canonical_json(doc))
    assert run("check-provenance")["gaps"] == ["PROVENANCE_CONFLICT"]
