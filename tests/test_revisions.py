"""Offline private revision checks against invented provider-shaped observations."""

import base64
import hashlib
import json
import sys
from datetime import timedelta

import pytest
from test_connectivity import AT, TOKEN, payload

from trading.data.connectivity import archive
from trading.data.revisions import __main__ as cli
from trading.data.revisions import compare, events

LATER = AT + timedelta(days=3)
ISIN = "INE002A01018"


@pytest.fixture(autouse=True)
def private(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def event(name="Bonus", day="21 Dec 2026", **changes):
    return dict(
        dict(
            name=name,
            expiry_date=day,
            amount=None,
            ratio="1:1",
            event_details=[dict(name="Announcement date", value="1 Dec 2026")],
        ),
        **changes,
    )


def body(rows):
    return json.dumps(dict(status="success", data=rows)).encode()


def save(rows, at=AT, isin=ISIN):
    raw = body(rows)
    return events.capture(raw, isin, hashlib.sha256(raw).hexdigest(), at)


@pytest.mark.parametrize(
    "name,kind",
    [
        ("Split", "SPLIT"),
        ("Bonus", "BONUS"),
        ("Dividend", "DIVIDEND"),
        ("Demerger", "DEMERGER"),
        ("Rights", "RIGHTS"),
        ("Novel", "UNKNOWN"),
    ],
)
def test_track_observation(name, kind):
    rows = [event(name)]
    pin = save(rows)
    assert pin == save(rows)
    doc = events.verify(pin, AT)
    assert doc["events"][0]["kind"] == kind
    assert doc["publication_time"] is None and doc["identity"] == "CALLER_SUPPLIED"
    assert base64.b64decode(doc["raw_base64"]) == body(rows)
    with pytest.raises(ValueError):
        events.verify(pin, AT - timedelta(seconds=1))


def test_action_changes_and_identity():
    a, b = event(), event("Dividend", amount=2.5, ratio=None)
    first = save([a, b])
    reordered = save([b, a], LATER)
    result = events.compare(first, reordered, LATER)
    assert result["source_changed"] and not result["added"] and not result["removed"]
    changed = save([a, dict(b, amount=3)], LATER)
    result = events.compare(first, changed, LATER)
    assert result["added"][0]["amount"] == "3"
    assert result["removed"][0]["amount"] == "2.5"
    for left, right in (
        (first, first),
        (changed, first),
        (first, save([a], LATER, "INE009A01021")),
    ):
        with pytest.raises(ValueError):
            events.compare(left, right, LATER)


@pytest.mark.parametrize(
    "bad",
    [
        [event(), event()],
        [event(" ")],
        [event(day="31 Feb 2026")],
        [event(day="21 Xyz 2026")],
        [event(ratio=True)],
        [event(ratio="1:0")],
        [event(ratio=TOKEN.decode())],
        [event(amount=-1)],
        [event(amount=True)],
        [event(amount=float("nan"))],
        [event(event_details=[{}])],
        [event(extra=TOKEN.decode())],
        [None],
        {},
    ],
)
def test_reject_bad_actions(tmp_path, bad):
    with pytest.raises(ValueError):
        save(bad)
    assert not list(tmp_path.rglob("*.ita-actions"))


def test_no_unpinned_unknown_or_naive_sources():
    with pytest.raises(ValueError):
        save([], isin="unverified")
    with pytest.raises(ValueError):
        save([], AT.replace(tzinfo=None))
    with pytest.raises(ValueError):
        events.capture(body([]), ISIN, "0" * 64, AT)
    raw = b'{"status":"success","data":[],"data":[]}'
    with pytest.raises(ValueError):
        events.capture(raw, ISIN, hashlib.sha256(raw).hexdigest(), AT)


def test_event_tamper(tmp_path):
    pin = save([event()])
    [path] = tmp_path.rglob("*.ita-actions")
    doc = json.loads(path.read_bytes())
    doc["events"][0]["kind"] = "DIVIDEND"
    raw = events.canonical_json(doc)
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        events.verify(pin, AT)
    forged = hashlib.sha256(raw).hexdigest()
    path.rename(path.with_name(forged + path.suffix))
    with pytest.raises(ValueError):
        events.verify(forged, AT)


def version(scale=False):
    lines = payload().splitlines()
    for i, line in enumerate(lines):
        symbol, encoded = line.split()
        doc = json.loads(base64.b64decode(encoded))
        rows = doc["data"]["candles"]
        rows.reverse()
        if scale and i == 0:
            for row in rows:
                row[1:5] = [value / 2 for value in row[1:5]]
                row[5] *= 2
        if scale and i == 1:
            rows[35][5] += 1
        if i == 2:
            rows.append(["2026-12-18T15:39:00+05:30", 100, 100, 100, 100, 1, 0])
        lines[i] = symbol + b" " + base64.b64encode(json.dumps(doc).encode())
    return b"\n".join(lines)


def test_exact_inverse_scaling_and_partial_change(tmp_path):
    first = archive.store(payload(), AT)
    second = archive.store(version(True), LATER)
    action = save([event(), event("Split", "23 Dec 2026")], LATER)
    result = compare(first, second, LATER, [action])
    assert result["status"] == "BLOCKED" and not result["adjustments_applied"]
    assert result["causality"] == "UNVERIFIED"
    for day in result["symbols"]["RELIANCE"]["days"]:
        assert day["regular"]["changed"] == 375
        assert day["regular"]["observed_share_factor"] == "2"
        assert [e["kind"] for e in day["possible_events"]] == ["BONUS"]
    single = result["symbols"]["INFY"]["days"][0]["regular"]
    assert single["fields"] == {"volume": 1} and single["observed_share_factor"] is None
    assert result["symbols"]["TCS"]["action_pin"] is None
    assert len(list(tmp_path.rglob("*.ita-history"))) == 2
    assert archive.verify(first) == "REVIEW"


def test_order_and_excluded_changes_only():
    first = archive.store(payload(), AT)
    second = archive.store(version(), LATER)
    result = compare(first, second, LATER)
    assert result["status"] == "REVIEW"
    assert result["symbols"]["HDFCBANK"]["excluded"]["added"] == 1
    for row in result["symbols"].values():
        assert row["response_bytes_changed"]
        assert all(day["regular"]["changed"] == 0 for day in row["days"])


def test_unresolved_demerger_and_dates():
    data = payload()
    first = archive.store(data, AT)
    second = archive.store(data, LATER)
    pin = save([event("Demerger", "16 Dec 2026")], LATER)
    result = compare(first, second, LATER, [pin])
    assert result["status"] == "BLOCKED"
    days = result["symbols"]["RELIANCE"]["days"]
    assert [day["unresolved_action"] for day in days] == [True, True, False, False, False]
    assert days[0]["possible_events"][0]["before_first_capture_day"]


def test_reject_future_and_reversed_history(monkeypatch):
    def verified(pin):
        return (AT if pin == "a" else LATER), "REVIEW", {}

    monkeypatch.setattr("trading.data.revisions.verified_rows", verified)
    pin = save([])
    for first, last, at, pins in (
        ("a", "b", AT, []),
        ("b", "a", LATER, []),
        ("a", "b", LATER, [pin, pin]),
        ("a", "b", LATER, [save([], LATER + timedelta(seconds=1))]),
    ):
        with pytest.raises(ValueError):
            compare(first, last, at, pins)


def test_cli(tmp_path, monkeypatch, capsys):
    raw = body([event()])
    path = tmp_path / "demo.ita-actions.json"
    path.write_bytes(raw)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review",
            "capture",
            str(path),
            "--isin",
            ISIN,
            "--sha256",
            hashlib.sha256(raw).hexdigest().upper(),
        ],
    )
    assert cli.main() == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["event_count"] == 1 and "raw_base64" not in summary
    monkeypatch.setattr(sys, "argv", ["review", "verify", summary["pin"]])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == summary
    monkeypatch.setattr(sys, "argv", ["review", "history", TOKEN.decode(), "missing"])
    assert cli.main() == 2
    output = capsys.readouterr()
    assert not output.out and TOKEN.decode() not in output.err
