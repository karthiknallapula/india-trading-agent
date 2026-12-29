import base64
import hashlib
import json
import os
import sqlite3
import ssl
import sys
import uuid
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import assessment
from trading.domain.reference import IST

TOKEN = b"dummy-credential-for-tests"
AT = datetime(2026, 12, 19, tzinfo=UTC)


def payload(count=375):
    rows = []
    for day in assessment.DAYS:
        opening = datetime.combine(day, assessment.time(9, 15), IST)
        for i in range(count):
            rows.append(
                [(opening + i * assessment.MINUTE).isoformat(), 100, 101, 99, 100, 400 + i, 0]
            )
    body = json.dumps({"status": "success", "data": {"candles": rows[::-1]}}).encode()
    return b"".join(s.encode() + b" " + base64.b64encode(body) + b"\n" for s in reader.SAMPLE)


def test_complete_pilot():
    report = assessment.report(payload(), AT)
    assert report.summary()["expected_minutes"] == report.summary()["valid_minutes"] == 9375
    assert report.status == "REVIEW"
    assert report.summary()["warnings"] == {"TICK_UNVERIFIED": 25}
    assert "Synthetic" not in report.markdown()
    assert "2026-12-14" in report.markdown()
    assert report.sessions[0].audit.instrument_id == "RELIANCE"


def test_missing_slots():
    report = assessment.report(payload(1), AT)
    assert report.status == "BLOCKED"
    assert report.summary()["errors"] == {"MISSING": 9350}


@pytest.mark.parametrize("bad", [b"", b"RELIANCE abcd", b"OTHER 123", payload(1).splitlines()[0]])
def test_incomplete_response(bad):
    with pytest.raises(ValueError):
        assessment.report(bad, AT)


def test_reject_unclosed_sample():
    with pytest.raises(ValueError):
        assessment.report(payload(1), AT - timedelta(days=1))


def test_fixed_routes():
    assert len(reader.SAMPLE) == 5
    for s, isin in reader.SAMPLE.items():
        assert (
            reader._path(s)
            == f"/v3/historical-candle/NSE_EQ%7C{isin}/minutes/1/2026-12-18/2026-12-14"
        )
    with pytest.raises(KeyError):
        reader._path("/v2/orders")


def test_reader_reservation_fails_closed_under_contention(tmp_path):
    path = tmp_path / "pilot.sqlite"
    owner = sqlite3.connect(path)
    try:
        owner.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            reader._reserve(path, 100)
    finally:
        owner.close()
    assert reader._reserve(path, 100)
    assert not reader._reserve(path, 101)


def test_restart_reservation(tmp_path):
    path = tmp_path / "local.sqlite"
    assert reader._reserve(path, 100)
    assert not reader._reserve(path, 0)
    assert not reader._reserve(path, 1959)
    assert reader._reserve(path, 1960)


@pytest.mark.parametrize("value", [b"", b"short", TOKEN + b"\n", TOKEN + b"\rX: 1", b"A" * 2561])
def test_credential_format(value):
    with pytest.raises(ValueError):
        reader._validate(value)


def response(body=b"{}", status=200):
    headers = Message()
    headers["Content-Type"] = "application/json; charset=utf-8"
    headers["Content-Length"] = str(len(body))
    return SimpleNamespace(headers=headers, status=status, read=BytesIO(body).read)


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 500])
def test_no_redirects(status):
    with pytest.raises(ValueError):
        reader._body(response(status=status), TOKEN)


@pytest.mark.parametrize("status,code", [(401, 11), (403, 11), (429, 12)])
def test_hard_stop(status, code):
    with pytest.raises(SystemExit) as exc:
        reader._body(response(status=status), TOKEN)
    assert exc.value.code == code


@pytest.mark.parametrize(
    "header,value",
    [
        ("Content-Length", "2"),
        ("Transfer-Encoding", "chunked"),
        ("Content-Type", "application/json"),
        ("Content-Encoding", "gzip"),
    ],
)
def test_ambiguous_response(header, value):
    r = response()
    r.headers[header] = value
    with pytest.raises(ValueError):
        reader._body(r, TOKEN)


def test_response_limits():
    assert reader._body(response(), TOKEN) == b"{}"
    for body in [TOKEN, b"", b"x" * (reader.LIMIT + 1)]:
        with pytest.raises(ValueError):
            reader._body(response(body), TOKEN)
    r = response()
    r.headers.replace_header("Content-Length", "3")
    with pytest.raises(ValueError):
        reader._body(r, TOKEN)
    r = response()
    del r.headers["Content-Length"]
    r.headers["Transfer-Encoding"] = "chunked"
    assert reader._body(r, TOKEN) == b"{}"


def test_handshake_failure_sends_nothing(monkeypatch):
    connection = Mock()
    connection.connect.side_effect = ssl.SSLError()
    ctor = Mock(return_value=connection)
    monkeypatch.setattr(reader.http.client, "HTTPSConnection", ctor)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(ssl.SSLError):
        reader._get("INFY", context, TOKEN)
    ctor.assert_called_once_with("api.upstox.com", timeout=2, context=context)
    connection.request.assert_not_called()
    connection.close.assert_called_once()


def test_helper_fails_closed(monkeypatch):
    monkeypatch.setattr(reader, "_vault", Mock(side_effect=AssertionError))
    assert reader.main() == 10


def test_child_failure_discards_output(monkeypatch, capsys):
    child = Mock(return_value=SimpleNamespace(returncode=11, stdout=TOKEN))
    monkeypatch.setattr(pilot.subprocess, "run", child)
    monkeypatch.setattr(pilot.sys, "argv", ["pilot", "run"])
    monkeypatch.setattr(pilot.sys, "platform", "win32")
    with pytest.raises(SystemExit) as exc:
        pilot.main()
    assert TOKEN.decode() not in str(exc.value)
    assert not capsys.readouterr().out
    assert child.call_args.args[0][1:3] == ["-I", "-S"]
    assert child.call_args.kwargs["timeout"] == 35


@pytest.mark.skipif(
    sys.platform != "win32" or os.getenv("GITHUB_ACTIONS") != "true",
    reason="Disposable hosted Windows runner only",
)
def test_windows_vault_round_trip(monkeypatch):
    monkeypatch.setattr(reader, "TARGET", "IndiaTradingAgent-CI-" + uuid.uuid4().hex)
    console = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, "stdin", console)
    monkeypatch.setattr(sys, "__stdin__", console)
    monkeypatch.setattr(reader.getpass, "getpass", lambda _: TOKEN.decode())
    reader._vault("store")
    try:
        assert reader._vault("read") == TOKEN
    finally:
        reader._vault("forget")
    with pytest.raises(ValueError):
        reader._vault("read")


def test_successful_get_is_fixed(monkeypatch):
    from contextlib import nullcontext

    conn = Mock()
    conn.getresponse.return_value = nullcontext(response())
    monkeypatch.setattr(reader.http.client, "HTTPSConnection", Mock(return_value=conn))
    assert reader._get("TCS", ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), TOKEN) == b"{}"
    assert conn.request.call_args.args == ("GET", reader._path("TCS"))
    assert conn.request.call_args.kwargs["headers"]["Authorization"] == b"Bearer " + TOKEN
    assert not conn.auto_open
    conn.close.assert_called_once()


def test_reader_tls_context():
    context = reader._context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert not context.hostname_checks_common_name
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def run_offline(monkeypatch, root, data, *flags):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return AT.astimezone(tz)

    monkeypatch.setattr(pilot, "datetime", Clock)
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    monkeypatch.setattr(pilot.sys, "argv", ["pilot", "run", *flags])
    monkeypatch.setattr(pilot.sys, "platform", "win32")
    child = Mock(return_value=SimpleNamespace(returncode=0, stdout=data))
    monkeypatch.setattr(pilot.subprocess, "run", child)
    with pytest.raises(SystemExit) as exc:
        pilot.main()
    child.assert_called_once()
    return exc.value.code


@pytest.mark.parametrize("duplicate", [False, True])
def test_local_evidence(monkeypatch, tmp_path, capsys, duplicate):
    lines = payload().splitlines()
    if duplicate:
        name, encoded = lines[1].split()
        body = json.loads(base64.b64decode(encoded))
        rows = body["data"]["candles"]
        rows.append(rows[0])
        body["message"] = TOKEN.decode()
        lines[1] = name + b" " + base64.b64encode(json.dumps(body).encode())
    code = run_offline(monkeypatch, tmp_path, b"\n".join(lines))
    assert code == (2 if duplicate else 1)
    out = capsys.readouterr().out
    status = "BLOCKED" if duplicate else "REVIEW"
    assert status in out.splitlines()[0]
    assert "responses verified" not in out.lower()
    [path] = (tmp_path / "IndiaTradingAgent").iterdir()
    raw = path.read_bytes()
    assert TOKEN not in raw and TOKEN.decode() not in out and b'"candles"' not in raw
    doc = json.loads(raw)
    assert doc["schema_version"] == 4
    assert path.name == f"pilot-{doc['run_id']}.json"
    assert path.name in out and doc["batch_received_utc"] == AT.isoformat()
    assert doc["host"] == reader.HOST and doc["api_version"] == "v3"
    for item, line in zip(doc["responses"], lines, strict=True):
        name, encoded = line.split()
        assert item["instrument"] == name.decode()
        assert item["path"] == reader._path(name.decode())
        assert item["sha256"] == hashlib.sha256(base64.b64decode(encoded)).hexdigest()
        bad = duplicate and name == b"INFY"
        assert item["parse"] == ("INVALID_RESPONSE" if bad else "OK")
        assert item["reason"] == ("DUPLICATE_TIMESTAMP" if bad else None)
        assert item["row_number"] == (1876 if bad else None)
    assert ("Parse failure INFY DUPLICATE_TIMESTAMP row 1876" in out) == duplicate
    summary = doc["quality"]["summary"]
    assert summary["status"] == status
    assert summary["expected_minutes"] == 9375
    assert summary["valid_minutes"] == (7500 if duplicate else 9375)
    assert summary["errors"] == ({"INVALID_RESPONSE": 5} if duplicate else {})
    assert len(doc["quality"]["sessions"]) == 25
    for session in doc["quality"]["sessions"]:
        bad = duplicate and session["instrument_id"] == "INFY"
        assert session["status"] == ("BLOCKED" if bad else "REVIEW")


def test_all_invalid_bodies_are_redacted(monkeypatch, tmp_path, capsys):
    data = b"".join(s.encode() + b" " + base64.b64encode(TOKEN) + b"\n" for s in reader.SAMPLE)
    assert run_offline(monkeypatch, tmp_path, data) == 2
    [path] = tmp_path.rglob("pilot-*.json")
    assert TOKEN not in path.read_bytes()
    assert TOKEN.decode() not in capsys.readouterr().out
    assert json.loads(path.read_bytes())["quality"]["summary"]["session_counts"] == {"BLOCKED": 25}


def test_failed_publish_leaves_no_partial_report(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(pilot.os, "fsync", Mock(side_effect=OSError(TOKEN.decode())))
    assert run_offline(monkeypatch, tmp_path, payload()) == 2
    assert not list((tmp_path / "IndiaTradingAgent").iterdir())
    result = capsys.readouterr()
    assert not result.out and TOKEN.decode() not in result.err
    assert "could not be saved" in result.err


@pytest.mark.parametrize(
    "field,value,reason",
    [
        (0, "2026-12-18T09:15:00Z", "TIMESTAMP_FORMAT"),
        (0, "2026-12-32T09:15:00+05:30", "TIMESTAMP_VALUE"),
        (0, "2026-12-13T09:15:00+05:30", "DATE_RANGE"),
        (0, "2026-12-20T09:15:00+05:30", "UNCLOSED_MINUTE"),
        (1, TOKEN.decode(), "PRICE_TYPE"),
        (2, 1.2345678901234, "PRICE_PRECISION"),
        (2, -1, "PRICE_RANGE"),
        (3, 108, "OHLC_RANGE"),
        (5, 10**18, "VOLUME_RANGE"),
        (5, -1, "VOLUME_RANGE"),
        (5, True, "VOLUME_TYPE"),
        (6, None, "OPEN_INTEREST_TYPE"),
        (6, 1, "OPEN_INTEREST_VALUE"),
    ],
)
def test_first_rejected_row(field, value, reason):
    data = json.loads(base64.b64decode(payload(1).splitlines()[0].split()[1]))
    data["data"]["candles"][1][field] = value
    data["data"]["candles"][2] = [TOKEN.decode()]
    with pytest.raises(assessment.InvalidResponse) as exc:
        assessment._parse(json.dumps(data).encode(), "INFY", AT)
    assert exc.value.reason.name == reason and exc.value.row == 2
    assert str(exc.value) == "INVALID_RESPONSE" and exc.value.__context__ is None


@pytest.mark.parametrize(
    "body,reason",
    [
        (TOKEN, "JSON_FORMAT"),
        (b'{"status":"error","message":"secret"}', "RESPONSE_STATUS"),
        (b'{"status":"success","data":null}', "DATA_SHAPE"),
        (b'{"status":"success","data":{}}', "CANDLES_SHAPE"),
        (b'{"status":"success","data":{"candles":[]}}', "EMPTY_CANDLES"),
        (b'{"status":"success","status":"error"}', "DUPLICATE_KEY"),
        (b'{"status":NaN}', "NONFINITE_NUMBER"),
    ],
)
def test_response_diagnostics(body, reason):
    with pytest.raises(assessment.InvalidResponse) as exc:
        assessment._parse(body, "INFY", AT)
    assert exc.value.reason.name == reason and exc.value.row is None
    assert str(exc.value) == "INVALID_RESPONSE" and exc.value.__context__ is None


def test_distinct_blocked_responses(monkeypatch, tmp_path, capsys):
    lines = []
    for index, symbol in enumerate(reader.SAMPLE, 1):
        doc = json.loads(base64.b64decode(payload(1).splitlines()[0].split()[1]))
        doc["data"]["candles"][index - 1] = [TOKEN.decode()]
        lines.append(symbol.encode() + b" " + base64.b64encode(json.dumps(doc).encode()))
    assert run_offline(monkeypatch, tmp_path, b"\n".join(lines)) == 2
    [path] = tmp_path.rglob("pilot-*.json")
    raw = path.read_bytes()
    result = json.loads(raw)
    output = capsys.readouterr()
    assert TOKEN not in raw and TOKEN.decode() not in output.out + output.err
    assert len({r["sha256"] for r in result["responses"]}) == 5
    for index, item in enumerate(result["responses"], 1):
        assert item["reason"] == "ROW_SHAPE" and item["row_number"] == index
        assert f"Parse failure {item['instrument']} ROW_SHAPE row {index}" in output.out
    assert result["quality"]["summary"]["errors"] == {"INVALID_RESPONSE": 25}
    assert result["quality"]["summary"]["valid_minutes"] == 0


def test_zero_volume_is_blocked_per_minute(monkeypatch, tmp_path, capsys):
    doc = json.loads(base64.b64decode(payload().splitlines()[0].split()[1]))
    rows = doc["data"]["candles"]
    for index in (0, 1, 374):  # 15:29, 15:28 and 09:15 IST
        rows[index][5] = 0
    for stamp in ("09:14", "15:40"):
        rows.append([f"2026-12-18T{stamp}:00+05:30", *rows[0][1:]])
    encoded = base64.b64encode(json.dumps(doc).encode())
    data = b"\n".join(symbol.encode() + b" " + encoded for symbol in reader.SAMPLE)
    assert run_offline(monkeypatch, tmp_path, data) == 2
    [path] = tmp_path.rglob("pilot-*.json")
    evidence = json.loads(path.read_bytes())
    summary = evidence["quality"]["summary"]
    assert summary["valid_minutes"] == 9360
    assert summary["errors"] == {"UNVERIFIED_VOLUME": 15, "OUTSIDE_GRID": 10}
    assert summary["session_counts"] == {"BLOCKED": 5, "REVIEW": 20}
    output = capsys.readouterr().out
    for item in evidence["responses"]:
        assert item["parse"] == "OK"
        assert item["zero_volume_in_session"] == 3
        assert item["zero_volume_outside_session"] == 2
        assert f"Zero volume {item['instrument']} in_session=3 outside_session=2" in output


def test_zero_volume_does_not_mask_duplicate_or_relax_default_decoder():
    doc = json.loads(base64.b64decode(payload(1).splitlines()[0].split()[1]))
    rows = doc["data"]["candles"]
    rows[1][5] = 0
    for dates in (None, (assessment.DAYS[0], assessment.DAYS[-1])):
        with pytest.raises(assessment.InvalidResponse) as exc:
            assessment._minutes({"candles": [rows[1]]}, AT, "INFY", dates)
        assert exc.value.reason.name == "ZERO_VOLUME"
    rows[2] = rows[1].copy()
    encoded = base64.b64encode(json.dumps(doc).encode())
    data = b"\n".join(s.encode() + b" " + encoded for s in reader.SAMPLE)
    quality, responses = assessment._batch(data, AT)
    assert quality.summary()["errors"] == {"INVALID_RESPONSE": 25}
    for item in responses:
        assert item["reason"] == "DUPLICATE_TIMESTAMP" and item["row_number"] == 3
        assert item["zero_volume_in_session"] is item["zero_volume_outside_session"] is None


def with_extra_rows(extra):
    doc = json.loads(base64.b64decode(payload().splitlines()[0].split()[1]))
    doc["data"]["candles"] = extra + doc["data"]["candles"]
    encoded = base64.b64encode(json.dumps(doc).encode())
    return b"\n".join(s.encode() + b" " + encoded for s in reader.SAMPLE)


def test_excluded_rows_are_auditable_but_never_counted(monkeypatch, tmp_path, capsys):
    extra = [
        [f"{day}T15:{minute}:00+05:30", 999, 999, 999, 999, int(minute == 30), 0]
        for day in assessment.DAYS
        for minute in range(30, 39 if day == assessment.DAYS[0] else 40)
    ]
    assert run_offline(monkeypatch, tmp_path, with_extra_rows(extra[::-1])) == 1
    [path] = tmp_path.rglob("pilot-*.json")
    doc = json.loads(path.read_bytes())
    summary = doc["quality"]["summary"]
    assert summary["session_counts"] == {"REVIEW": 25}
    assert summary["expected_minutes"] == summary["valid_minutes"] == 9375
    assert summary["errors"] == {}
    assert summary["warnings"] == {"AFTER_CLOSE_EXCLUDED": 245, "TICK_UNVERIFIED": 25}
    for item in doc["responses"]:
        assert item["zero_volume_outside_session"] == 44
    for session in doc["quality"]["sessions"]:
        excluded = [f for f in session["warnings"] if f["code"] == "AFTER_CLOSE_EXCLUDED"]
        day = session["trade_date"]
        assert len(excluded) == (9 if day == assessment.DAYS[0].isoformat() else 10)
        for index, finding in enumerate(excluded):
            assert finding["start"] == f"{day}T10:0{index}:00+00:00"
            assert finding["fields"] == ["ZERO_VOLUME" if index else "POSITIVE_VOLUME"]
    assert "AFTER_CLOSE_EXCLUDED" in capsys.readouterr().out


@pytest.mark.parametrize("invalid", ["duplicate", "malformed"])
def test_exclusions_cannot_hide_bad_rows(invalid):
    row = ["2026-12-18T15:30:00+05:30", 100, 100, 100, 100, 0, 0]
    extra = [row, row] if invalid == "duplicate" else [row[:-1]]
    quality, responses = assessment._batch(with_extra_rows(extra), AT)
    assert quality.summary()["errors"] == {"INVALID_RESPONSE": 25}
    reason = "DUPLICATE_TIMESTAMP" if invalid == "duplicate" else "ROW_SHAPE"
    assert all(item["reason"] == reason for item in responses)
