"""Offline reconstruction of fixed pilot diagnostics and later captures."""

import json
import sys
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from test_connectivity import AT, with_extra_rows
from test_instrument_snapshots import capture, equity

from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS
from trading.data.pilot_review import __main__ as cli
from trading.data.pilot_review import review
from trading.data.pilot_review.baseline import load
from trading.domain.encoding import canonical_json

LATER = AT + timedelta(days=1)


def batch(changed=False):
    return with_extra_rows(
        [
            [
                f"{day}T15:{minute}:00+05:30",
                100,
                100,
                100,
                100,
                int(minute == (38 if day == DAYS[0] or changed else 39)),
                0,
            ]
            for day in DAYS
            for minute in range(30, 39 if day == DAYS[0] else 40)
        ]
    )


@pytest.fixture(scope="module")
def source():
    payload = batch()
    return pilot._batch(payload, AT)


@pytest.fixture
def evidence(tmp_path, monkeypatch, source):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    pin = capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
    name = pilot._save(*source, AT)
    return tmp_path / "IndiaTradingAgent" / name, pin


def test_redacted_preflight(evidence, monkeypatch, capsys):
    path, pin = evidence
    child = Mock(side_effect=AssertionError)
    monkeypatch.setattr(cli.subprocess, "run", child)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return LATER

    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["pilot_review", "reconcile", path.name])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert pin not in out and path.name not in out and "sha256" not in out
    report = json.loads(out)
    assert report["status"] == "REVIEW" and report["history_checked"] is False
    assert report["prior_report"] == dict(
        valid_minutes=9375,
        excluded_by_volume=dict(ZERO_VOLUME=220, POSITIVE_VOLUME=25),
        sessions_by_positive_excluded_minutes={"1": 25},
        positive_minutes_ist={"15:38": 5, "15:39": 20},
    )
    capture([equity()], LATER)
    assert cli.main() == 2
    error = capsys.readouterr()
    assert not error.out and path.name not in error.err
    assert review(pin, LATER, report=path.name)["status"] == "REVIEW"
    child.assert_not_called()


def test_compare_archive(evidence):
    path, pin = evidence
    history = archive.store(batch(), LATER)
    result = review(pin, LATER, report=path.name, history_pin=history)
    assert result["status"] == "REVIEW" and result["baseline_match"] and result["exclusions_match"]
    assert result["changed_responses"] == []
    assert result["prior_report"]["positive_minutes_ist"] == result["positive_minutes_ist"]
    for earlier in (AT, AT - timedelta(hours=1)):
        with pytest.raises(ValueError, match="follow"):
            review(pin, LATER, report=path.name, history_pin=archive.store(batch(), earlier))


def test_one_changed_body_with_same_totals(evidence):
    path, pin = evidence
    lines = batch().splitlines()
    lines[0] = batch(True).splitlines()[0]
    result = review(
        pin, LATER, report=path.name, history_pin=archive.store(b"\n".join(lines), LATER)
    )
    assert result["changed_responses"] == ["RELIANCE"]
    assert result["status"] == "BLOCKED"
    assert result["findings"] == ["EXCLUSIONS_CHANGED", "RESPONSE_BYTES_CHANGED"]
    assert result["excluded_by_volume"] == result["prior_report"]["excluded_by_volume"]


@pytest.mark.parametrize(
    "field",
    [
        "schema",
        "host",
        "run",
        "digest",
        "path",
        "order",
        "summary",
        "slot",
        "warning",
        "duplicate",
        "extra",
        "zeros",
    ],
)
def test_inconsistent_evidence(evidence, field):
    path, _ = evidence
    doc = json.loads(path.read_bytes())
    q = doc["quality"]
    response = doc["responses"][0]
    warnings = q["sessions"][0]["warnings"]
    match field:
        case "schema":
            doc["schema_version"] = 3
        case "host":
            doc["host"] = "other"
        case "run":
            doc["run_id"] = "0" * 32
        case "digest":
            response["sha256"] = "0" * 64
        case "path":
            response["path"] += "/"
        case "order":
            doc["responses"].reverse()
        case "summary":
            q["summary"]["valid_minutes"] = 9374
        case "slot":
            q["sessions"].pop()
        case "warning":
            warnings[-1]["fields"] = ["UNKNOWN"]
        case "duplicate":
            warnings[-1]["start"] = warnings[-2]["start"]
        case "extra":
            doc["other"] = True
        case "zeros":
            response["zero_volume_outside_session"] = 0
    path.write_bytes(canonical_json(doc))
    with pytest.raises(ValueError):
        load(path.name, LATER)


def test_scope_and_time(evidence):
    path, _ = evidence
    for filename in ("../" + path.name, str(path), "pilot-x.json"):
        with pytest.raises(ValueError):
            load(filename, LATER)
    with pytest.raises(ValueError):
        load(path.name, AT - timedelta(seconds=1))


def test_same_bytes_with_inconsistent_warning(evidence):
    path, pin = evidence
    doc = json.loads(path.read_bytes())
    quality = doc["quality"]
    session = quality["sessions"][0]
    warning = dict(session["warnings"][0], code="VOLUME_MOVE", start="2026-12-14T03:46:00+00:00")
    session["warnings"].insert(1, warning)
    quality["summary"]["warnings"]["VOLUME_MOVE"] = 1
    path.write_bytes(canonical_json(doc))
    result = review(pin, LATER, report=path.name, history_pin=archive.store(batch(), LATER))
    assert result["baseline_match"] and result["exclusions_match"]
    assert result["status"] == "BLOCKED" and result["findings"] == ["AUDIT_CHANGED"]
