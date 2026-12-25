import base64
import json
import os
import ssl
import sys
import uuid
from datetime import UTC, datetime
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.domain.reference import IST

TOKEN = b"dummy-credential-for-tests"
AT = datetime(2026, 12, 19, tzinfo=UTC)


def payload(count=375):
    rows = []
    for day in pilot.DAYS:
        opening = datetime.combine(day, pilot.time(9, 15), IST)
        for i in range(count):
            rows.append([(opening + i * pilot.MINUTE).isoformat(), 100, 101, 99, 100, 400 + i, 0])
    body = json.dumps({"status": "success", "data": {"candles": rows[::-1]}}).encode()
    return b"".join(s.encode() + b" " + base64.b64encode(body) + b"\n" for s in reader.SAMPLE)


def test_complete_pilot():
    report = pilot.report(payload(), AT)
    assert report.summary()["expected_minutes"] == report.summary()["valid_minutes"] == 9375
    assert report.status == "REVIEW"
    assert report.summary()["warnings"] == {"TICK_UNVERIFIED": 25}
    assert "Synthetic" not in report.markdown()
    assert "2026-12-14" in report.markdown()
    assert report.sessions[0].audit.instrument_id == "RELIANCE"


def test_missing_slots():
    report = pilot.report(payload(1), AT)
    assert report.status == "BLOCKED"
    assert report.summary()["errors"] == {"MISSING": 9350}


@pytest.mark.parametrize("bad", [b"", b"RELIANCE abcd", b"OTHER 123", payload(1).splitlines()[0]])
def test_incomplete_response(bad):
    with pytest.raises(ValueError):
        pilot.report(bad, AT)


def test_reject_unclosed_sample():
    with pytest.raises(ValueError):
        pilot.report(payload(1), AT - pilot.timedelta(days=1))


def test_fixed_routes():
    assert len(reader.SAMPLE) == 5
    for s, isin in reader.SAMPLE.items():
        assert (
            reader._path(s)
            == f"/v3/historical-candle/NSE_EQ%7C{isin}/minutes/1/2026-12-18/2026-12-14"
        )
    with pytest.raises(KeyError):
        reader._path("/v2/orders")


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
