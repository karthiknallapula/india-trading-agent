"""Offline-only Windows pilot archive checks with invented responses."""

import base64
import hashlib
import json
import sys
from datetime import timedelta
from unittest.mock import Mock

import pytest
from test_connectivity import AT, TOKEN, payload, run_offline, with_extra_rows

from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return archive.directory()


def test_opt_in_and_verify_without_helper(monkeypatch, tmp_path, root, capsys):
    extra = [["2026-12-18T15:39:00+05:30", 901, 901, 901, 901, 777, 0]]
    data = with_extra_rows(extra)
    assert run_offline(monkeypatch, tmp_path, data) == 1
    assert not root.exists()
    assert run_offline(monkeypatch, tmp_path, data, "--retain-private") == 1
    [path] = root.iterdir()
    content = path.read_bytes()
    pin = hashlib.sha256(content).hexdigest()
    assert path.name == f"{pin}.ita-history"
    output = capsys.readouterr().out
    assert pin in output and "raw_base64" not in output
    doc = json.loads(content)
    assert doc["batch_received_utc"] == AT.isoformat() and doc["publication_time"] is None
    assert doc["quality"]["summary"]["warnings"]["AFTER_CLOSE_EXCLUDED"] == 5
    for line in data.splitlines():
        name, body = line.decode().split()
        assert doc["raw_base64"][name] == body
        bars = doc["regular_minutes"][name]
        assert len(bars) == 1875
        assert bars[-1]["start_utc"] == "2026-12-18T09:59:00+00:00"
        assert all("901" not in bar["ohlc"] for bar in bars)
    helper = Mock(side_effect=AssertionError("verify cannot start helper"))
    monkeypatch.setattr(pilot.subprocess, "run", helper)
    monkeypatch.setattr(sys, "argv", ["pilot", "verify", "--sha256", pin])
    pilot.main()
    assert "verified. REVIEW" in capsys.readouterr().out
    path.write_bytes(TOKEN)
    with pytest.raises(SystemExit) as exc:
        pilot.main()
    assert exc.value.code == 2 and TOKEN.decode() not in capsys.readouterr().err
    helper.assert_not_called()


def test_repeated_and_revised_captures(root):
    data = payload()
    first = archive.store(data, AT)
    saved = (root / f"{first}.ita-history").read_bytes()
    assert archive.store(data, AT) == first
    later = archive.store(data, AT + timedelta(days=1))
    lines = data.splitlines()
    symbol, encoded = lines[0].split()
    raw = base64.b64decode(encoded).replace(b"100, 101", b"100.0123, 101", 1)
    lines[0] = symbol + b" " + base64.b64encode(raw)
    changed = archive.store(b"\n".join(lines), AT + timedelta(days=1))
    assert len({first, later, changed}) == len(list(root.iterdir())) == 3
    assert (root / f"{first}.ita-history").read_bytes() == saved
    doc = json.loads((root / f"{changed}.ita-history").read_bytes())
    assert doc["regular_minutes"][symbol.decode()][-1]["ohlc"][0] == "100.0123"
    assert archive.verify(first) == archive.verify(changed) == "REVIEW"


def test_conflict_and_rehashed_forgery(root):
    data = payload()
    pin = archive.store(data, AT)
    path = root / f"{pin}.ita-history"
    doc = json.loads(path.read_bytes())
    doc["regular_minutes"]["TCS"][0]["volume"] += 1
    fake = archive.canonical_json(doc)
    wrong = hashlib.sha256(fake).hexdigest()
    (root / f"{wrong}.ita-history").write_bytes(fake)
    with pytest.raises(ValueError, match="mismatch"):
        archive.verify(wrong)
    path.write_bytes(fake)
    with pytest.raises(ValueError):
        archive.store(data, AT)
    assert path.read_bytes() == fake


@pytest.mark.parametrize("problem", ["missing", "malformed", "metadata", "partial"])
def test_no_partial_or_unsafe_content(monkeypatch, tmp_path, root, capsys, problem):
    data = payload(1) if problem == "missing" else payload()
    if problem == "partial":
        data = data.splitlines()[0]
    elif problem != "missing":
        lines = data.splitlines()
        name, encoded = lines[0].split()
        body = json.loads(base64.b64decode(encoded))
        body["message"] = TOKEN.decode()
        if problem == "malformed":
            body["data"]["candles"][0][1] = TOKEN.decode()
        lines[0] = name + b" " + base64.b64encode(json.dumps(body).encode())
        data = b"\n".join(lines)
    assert run_offline(monkeypatch, tmp_path, data, "--retain-private") == 2
    assert not list(root.iterdir())
    output = capsys.readouterr()
    assert TOKEN.decode() not in output.out + output.err
    for file in tmp_path.rglob("pilot-*.json"):
        assert TOKEN not in file.read_bytes()


@pytest.mark.parametrize("operation", ["fsync", "link"])
def test_interrupted_publish(root, monkeypatch, operation):
    monkeypatch.setattr(archive.private_store.os, operation, Mock(side_effect=OSError("disk")))
    with pytest.raises(OSError):
        archive.store(payload(), AT)
    assert not list(root.iterdir())


@pytest.mark.parametrize("pin", ["", "../escape", "a" * 63, "Z" * 64])
def test_invalid_pin(root, pin):
    with pytest.raises(ValueError):
        archive.verify(pin)
    assert not root.exists()


@pytest.mark.parametrize("location", ["relative", "OneDrive - Private", "checkout"])
def test_unsafe_storage_stops_before_request(tmp_path, monkeypatch, location):
    base = tmp_path / location
    if location == "checkout":
        (base / ".git").mkdir(parents=True)
        (base / ".git" / "HEAD").touch()
    monkeypatch.setenv("LOCALAPPDATA", location if location == "relative" else str(base))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["pilot", "run", "--retain-private"])
    child = Mock()
    monkeypatch.setattr(pilot.subprocess, "run", child)
    with pytest.raises(SystemExit) as exc:
        pilot.main()
    assert exc.value.code == 2
    child.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [["run", "--retain"], ["verify"], ["store", "--retain-private"], ["run", "--sha256", "0" * 64]],
)
def test_invalid_flags_never_reach_helper(monkeypatch, args):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["pilot", *args])
    child = Mock()
    monkeypatch.setattr(pilot.subprocess, "run", child)
    with pytest.raises(SystemExit) as exc:
        pilot.main()
    assert exc.value.code == 2
    child.assert_not_called()
