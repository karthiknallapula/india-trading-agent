"""Exercise the fixed download and private review with synthetic inputs only."""

import base64
import hashlib
import json
import subprocess
import sys
from datetime import timedelta
from email.message import Message
from unittest.mock import MagicMock, Mock

import pytest
from test_connectivity import AT, with_extra_rows
from test_instrument_snapshots import capture, equity, pack

from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS
from trading.data.pilot_review import __main__ as cli
from trading.data.pilot_review import public_file, review


@pytest.fixture
def rows(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return [equity(symbol, isin) for symbol, isin in reader.SAMPLE.items()]


def test_current_observation_is_never_dated_proof(rows):
    rows[0].pop("cas_eligible")
    rows[1]["cas_eligible"] = True
    pin = capture(rows, AT)
    result = review(pin, AT)
    assert result["roster_matches"] == 5
    assert result["snapshot_cas"] == dict(unknown=1, eligible=1, ineligible=3)
    assert result["historical_references"] == "UNVERIFIED"
    assert result["price_alignment"] == "NOT_CHECKED"
    assert result["status"] == "REVIEW" and not result["history_checked"]
    with pytest.raises(ValueError):
        review(pin, AT, baseline="0" * 64)


def test_mismatched_roster(rows):
    rows.pop()
    rows[0]["trading_symbol"] = "OLD"
    rows[1]["lot_size"] = 2
    result = review(capture(rows, AT), AT)
    assert result["status"] == "BLOCKED"
    assert result["roster_matches"] == 2
    assert result["findings"] == ["RELIANCE_SYMBOL_CHANGED", "INFY_LOT_CHANGED", "TCS_KEY_ABSENT"]


def test_history_recheck(rows):
    data = with_extra_rows(
        [[f"{day}T15:39:00+05:30", 100, 100, 100, 100, int(day != DAYS[0]), 0] for day in DAYS]
    )
    pin = archive.store(data, AT)
    digest = hashlib.sha256(
        b"".join(
            hashlib.sha256(base64.b64decode(line.split()[1])).digest() for line in data.splitlines()
        )
    ).hexdigest()
    later = AT + timedelta(days=1)
    snapshot = capture(rows, later)
    result = review(snapshot, later, history_pin=pin, baseline=digest)
    assert result["status"] == "REVIEW" and result["baseline_match"]
    assert not result["snapshot_observed_by_receipt"]
    assert result["history"]["valid_minutes"] == 9375
    assert result["excluded_by_volume"] == dict(ZERO_VOLUME=5, POSITIVE_VOLUME=20)
    assert result["sessions_by_positive_excluded_minutes"] == {"0": 5, "1": 20}
    changed = review(snapshot, later, history_pin=pin, baseline="0" * 64)
    assert changed["status"] == "BLOCKED"
    assert changed["findings"] == ["RESPONSE_BYTES_CHANGED"]
    earlier = AT - timedelta(days=1)
    with pytest.raises(ValueError, match="Future receipt"):
        review(capture(rows, earlier), earlier, history_pin=pin)


def response(headers):
    obj = MagicMock(status=200, headers=Message())
    for key, value in headers:
        obj.headers[key] = value
    obj.read.return_value = b"\x1f\x8btest"
    return obj


def test_public_get(monkeypatch):
    for name in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF"):
        monkeypatch.delenv(name, raising=False)
    ctor = MagicMock()
    conn = ctor.return_value
    conn.getresponse.return_value.__enter__.return_value = response(
        [("Content-Length", "6"), ("Content-Encoding", "gzip")]
    )
    monkeypatch.setattr(public_file.http.client, "HTTPSConnection", ctor)
    assert public_file._get() == b"\x1f\x8btest"
    assert ctor.call_args.args == ("assets.upstox.com",)
    assert ctor.call_args.kwargs["context"].check_hostname
    conn.request.assert_called_once_with(
        "GET",
        "/market-quote/instruments/exchange/NSE.json.gz",
        headers={"User-Agent": "IndiaTradingAgent/1.0", "Connection": "close"},
    )
    conn.close.assert_called_once()
    monkeypatch.setenv("SSLKEYLOGFILE", "example")
    with pytest.raises(ValueError):
        public_file._get()
    ctor.assert_called_once()


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [("Content-Length", "7")],
        [("Content-Length", "6")] * 2,
        [("Content-Length", "999999999")],
        [("Transfer-Encoding", "chunked"), ("Content-Length", "6")],
        [("Transfer-Encoding", "chunked"), ("Content-Encoding", "br")],
    ],
)
def test_bad_response(headers):
    with pytest.raises(ValueError):
        public_file._body(response(headers))


def test_redirect_and_size(monkeypatch):
    obj = response([("Transfer-Encoding", "chunked")])
    obj.status = 302
    with pytest.raises(ValueError):
        public_file._body(obj)
    obj.read.assert_not_called()
    obj.status = 200
    monkeypatch.setattr(public_file, "LIMIT", 5)
    with pytest.raises(ValueError):
        public_file._body(obj)
    obj.read.assert_called_once_with(6)


def test_fetch_and_offline_check(monkeypatch, rows, capsys, tmp_path):
    child = Mock()
    child.return_value.stdout = pack(rows)
    monkeypatch.setattr(cli.subprocess, "run", child)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["pilot_review", "fetch"])
    assert cli.main() == 0
    result = json.loads(capsys.readouterr().out)
    pin = result.pop("snapshot_pin")
    assert child.call_args.args[0][1:3] == ["-I", "-S"]
    assert child.call_args.kwargs["timeout"] == 45
    monkeypatch.setattr(sys, "argv", ["pilot_review", "check", pin])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == result
    next(tmp_path.rglob("*.ita-instruments")).write_bytes(b"private")
    assert cli.main() == 2
    output = capsys.readouterr()
    assert not output.out and "private" not in output.err
    child.assert_called_once()


def test_fetch_preflight_and_timeout(monkeypatch, rows, capsys):
    child = Mock(side_effect=subprocess.TimeoutExpired("private", 45))
    monkeypatch.setattr(cli.subprocess, "run", child)
    monkeypatch.setattr(sys, "argv", ["pilot_review", "fetch"])
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main() == 2
    monkeypatch.setattr(sys, "platform", "win32")
    with monkeypatch.context() as env:
        env.delenv("LOCALAPPDATA")
        assert cli.main() == 2
    child.assert_not_called()
    assert cli.main() == 2
    child.assert_called_once()
    assert "private" not in capsys.readouterr().err


def test_mixed_bundle_summary(monkeypatch, rows, capsys, tmp_path):
    child = Mock()
    child.return_value.stdout = pack([{"segment": "NCD_FO"}, *rows])
    monkeypatch.setattr(cli.subprocess, "run", child)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["pilot_review", "fetch", "--summary-only"])
    assert cli.main() == 0
    result = json.loads(capsys.readouterr().out)
    (path,) = tmp_path.rglob("*.ita-instruments")
    assert "snapshot_pin" not in result and path.stem not in str(result)
    assert result["roster_matches"] == 5 and result["status"] == "REVIEW"
    assert len(json.loads(path.read_bytes())["equities"]) == 5
    child.assert_called_once()


@pytest.mark.parametrize(
    "stage", ["instrument file validation", "snapshot storage", "snapshot verification"]
)
def test_redacted_failure_stage(monkeypatch, rows, capsys, stage):
    child = Mock()
    child.return_value.stdout = pack(rows)
    if stage == "instrument file validation":
        child.return_value.stdout = pack([*rows, {"segment": "NCD_FO_other"}])
    else:
        method = "publish" if stage == "snapshot storage" else "read"
        monkeypatch.setattr(cli.private_store, method, Mock(side_effect=OSError("sensitive")))
    monkeypatch.setattr(cli.subprocess, "run", child)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["pilot_review", "fetch", "--summary-only"])
    assert cli.main() == 2
    output = capsys.readouterr()
    assert stage in output.err and "sensitive" not in output.err and not output.out
    child.assert_called_once()
