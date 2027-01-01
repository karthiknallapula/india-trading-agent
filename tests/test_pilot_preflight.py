"""Scope A discovery and pinned checks with disposable private stores."""

import io
import json
import socket
import sys
from pathlib import Path

import pytest
from test_pilot_alignment import local, retained  # noqa: F401
from test_pilot_approvals import rights_record, save
from test_pilot_decision import DAY, NOW

from trading.data import private_store
from trading.data.connectivity import archive
from trading.data.pilot_alignment import approvals as a
from trading.data.pilot_alignment import preflight as p
from trading.data.pilot_alignment.preflight import __main__ as cli
from trading.data.pilot_review.baseline import single_snapshot
from trading.domain.encoding import canonical_json

NAME = "pilot-" + "a" * 32 + ".json"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket, "socket", lambda *args, **kw: pytest.fail("network"))


@pytest.fixture
def selection(local):  # noqa: F811
    name, history = local
    inputs = a.inventory(name, snapshot=single_snapshot())
    rights = rights_record(inputs, history)
    return name, p.Pins(history=history, inputs=save(inputs), rights=save(rights)), rights


def test_empty_store_is_not_created(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    result = p.inspect(NAME, NOW)
    assert result["status"] == "BLOCKED"
    assert set(result["gaps"]) >= {"BASELINE_MISSING", "HISTORY_MISSING", "SNAPSHOT_MISSING"}
    assert not list(tmp_path.iterdir())


def test_discovery_does_not_read_or_select(selection, monkeypatch):
    name, pins, _ = selection
    monkeypatch.setattr(Path, "open", lambda *args, **kw: pytest.fail("read"))
    result = p.inspect(name, NOW)
    assert result["candidates"]["history"] == result["candidates"]["snapshot"] == 1
    assert "HISTORY_PIN_REQUIRED" in result["gaps"]
    assert not result["selected_bytes_verified"]
    assert name not in str(result) and pins.history not in str(result)


def test_pinned_read_only(selection):
    name, pins, _ = selection
    root = archive.directory().parent

    def files():
        return {path: path.stat().st_mtime_ns for path in root.rglob("*")}

    before = files()
    result = p.inspect(name, NOW, pins)
    assert files() == before
    assert result["status"] == "REVIEW" and result["selected_bytes_verified"]
    assert result["historical_acceptance"] == "BLOCKED"
    assert not result["trading_authorized"] and not result["m3_authorized"]
    assert "SIGNED_POLICY" in result["unchecked_prerequisites"]


@pytest.mark.parametrize("case", ["missing", "duplicate", "expired", "future", "terms", "pin"])
def test_bad_rights_before_market_reads(selection, case, monkeypatch):
    name, pins, rights = selection
    first, *rest = rights.entries
    changes = {
        "future": {"retrieved_at": NOW + DAY},
        "terms": {"terms_digest": "f" * 64},
    }
    rows = (first.model_copy(update=changes.get(case, {})), *rest)
    if case == "missing":
        rows = rows[1:]
    if case == "duplicate":
        rows = (first, first, *rest[1:])
    pin = "f" * 64 if case == "pin" else save(a.RightsRecord(entries=rows))
    read = private_store.read

    def proofs_only(digest, *store):
        assert store == a.STORE
        return read(digest, *store)

    monkeypatch.setattr(private_store, "read", proofs_only)
    monkeypatch.setattr(a, "_file_pin", lambda *args: pytest.fail("baseline opened"))
    result = p.inspect(
        name, NOW + DAY if case == "expired" else NOW, pins.model_copy(update={"rights": pin})
    )
    assert result["status"] == "BLOCKED" and result["gaps"]


def test_changed_archive(selection, tmp_path, monkeypatch):
    import shutil

    name, pins, _ = selection
    shutil.copytree(archive.directory().parent, tmp_path / "IndiaTradingAgent")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    (archive.directory() / (pins.history + archive.SUFFIX)).write_bytes(b"private")
    assert p.inspect(name, NOW, pins)["gaps"] == ["HISTORY_UNAVAILABLE"]


@pytest.mark.parametrize("valid", [True, False])
def test_cli_redaction(selection, monkeypatch, capsys, valid):
    name, pins, _ = selection
    raw = (
        canonical_json(pins.model_dump()).replace(b"\n", b"\r\n")
        if valid
        else b"private invalid input"
    )
    monkeypatch.setattr(sys, "argv", ["cli", name, "--pinned"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    monkeypatch.setattr(cli, "datetime", type("Clock", (), {"now": lambda tz: NOW}))
    assert cli.main() == (0 if valid else 2)
    out, err = capsys.readouterr()
    assert not err and name not in out and pins.history not in out and "private" not in out
    assert json.loads(out)["status"] == ("REVIEW" if valid else "BLOCKED")


def test_traversal_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert p.inspect("../" + NAME, NOW)["gaps"] == ["INVALID_REPORT_TIME_OR_STORE"]


def test_optional_native_must_be_bound(selection):
    name, pins, rights = selection
    native = private_store.publish(b"synthetic native", *p.STORES["native"])
    inputs = a.inventory(name, snapshot=single_snapshot(), native=native)
    extended = pins.model_copy(update={"inputs": save(inputs)})
    assert p.inspect(name, NOW, extended)["gaps"] == ["RIGHTS_COVERAGE"]
    extended = extended.model_copy(update={"rights": save(rights_record(inputs, pins.history))})
    assert p.inspect(name, NOW, extended)["selected_bytes_verified"]
    extra = inputs.model_copy(update={"intraday_sha256": "f" * 64})
    extended = extended.model_copy(update={"inputs": save(extra)})
    assert p.inspect(name, NOW, extended)["gaps"] == ["UNSUPPORTED_REFERENCE_INPUTS"]
