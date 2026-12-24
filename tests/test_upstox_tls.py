"""Real TLS over memory buffers and disposable test certificates only."""

import pickle
import shutil
import socket
import ssl
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading.data import upstox_tls
from trading.data.upstox_mock import MockClient, MockError, Reply
from trading.data.upstox_pilot import ReadBudget
from trading.data.upstox_tls import OfflineTLS, TransportError, _target

BASE = "https://api.upstox.com"
URL = BASE + "/v3/historical-candle/intraday/NSE_EQ%7CSYN_ALPHA/minutes/1"
OK = Reply(
    URL,
    200,
    b'{"status":"success","data":{"candles":[["2026-01-05T09:15:00+05:30",100,101,99,100,1,0]]}}',
    datetime(2026, 1, 5, 3, 46, 2, tzinfo=UTC),
)


@pytest.fixture(scope="module")
def peers(tmp_path_factory):
    openssl = shutil.which("openssl")
    if not openssl and (git := shutil.which("git")):
        bundled = Path(git).resolve().parents[1] / "usr/bin/openssl.exe"
        if bundled.is_file():
            openssl = str(bundled)
    if not openssl:
        pytest.fail("Install the OpenSSL CLI to generate disposable offline test certificates")

    def make(host):
        root = tmp_path_factory.mktemp("offline")
        certificate = root / "peer.pem"
        key = root / "test.key"
        config = root / "test.cnf"
        config.write_text(
            f"""[req]
distinguished_name=dn
prompt=no
x509_extensions=ext
[dn]
CN=market-data.invalid
[ext]
subjectAltName=DNS:{host}
basicConstraints=critical,CA:FALSE
extendedKeyUsage=serverAuth
""",
            encoding="ascii",
        )
        try:
            subprocess.run(
                [
                    openssl,
                    "req",
                    "-config",
                    str(config),
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-x509",
                    "-days",
                    "1",
                    "-sha256",
                    "-out",
                    str(certificate),
                    "-keyout",
                    str(key),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certificate, key)
            return certificate.read_text(encoding="ascii"), ctx
        finally:
            key.unlink(missing_ok=True)

    return make("market-data.invalid"), make("other.invalid")


@pytest.fixture
def tls(peers):
    with OfflineTLS(*peers[0], expires_ms=10_000) as session:
        yield session


def send(tls, url=URL, **changes):
    args = dict(now_ms=0, connect_ms=0, total_ms=0, status=200, body=b"{}")
    return tls.exchange(url, **(args | changes))


def client(tls, *replies):
    return MockClient(replies, budget=ReadBudget(), tls=tls)


def test_verified_handshake_without_network(tls, monkeypatch, tmp_path):
    def denied(*args, **kwargs):
        pytest.fail("No network permitted")

    for name in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, denied)
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys"))
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "unused")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing"))
    (proof,) = client(tls, OK).intraday("syn:ALPHA", 0)
    assert proof.volume == 1
    assert send(tls, body=b"x" * 65536) == b"x" * 65536
    assert not (tmp_path / "keys").exists()


@pytest.mark.parametrize("idx,server", [(0, 1), (1, 1), (1, 0)])
def test_untrusted_or_wrong_san(peers, idx, server):
    tls = OfflineTLS(peers[idx][0], peers[server][1], expires_ms=5000)
    with pytest.raises(TransportError, match="TLS_EXCHANGE_FAILED") as err:
        send(tls)
    assert err.value.__context__ is None
    with pytest.raises(TransportError, match="SESSION_CLOSED"):
        send(tls)


@pytest.mark.parametrize(
    "target",
    [
        URL.replace("https:", "http:"),
        URL.replace(".com", ".com.invalid"),
        URL.replace(".com", ".com:443"),
        URL.replace("api.", "user@api."),
        URL.replace(".com", ".com@other.invalid"),
        URL + "#a",
        URL + "?x",
        URL + "\r\n",
        URL.replace("SYN_ALPHA", "../orders"),
        URL.replace("NSE_EQ", "NSE_FO"),
        URL.replace("SYN_ALPHA", "SYN_%2F"),
        BASE + "/v2/order/place",
        BASE + "/v2/user/get-funds-and-margin",
        BASE + "/v2/portfolio/holdings",
        BASE + "/v3/feed/market-data-feed/authorize",
        BASE + "/v2/market-quote/quotes?instrument_key=NSE_EQ%7CSYN_A,NSE_EQ%7CSYN_A",
        BASE + "/v3/historical-candle/NSE_EQ%7CSYN_A/minutes/1/2026-02-01/2026-01-01",
    ],
)
def test_target_rejected_before_tls(target, tls):
    with pytest.raises(TransportError, match="DENIED"):
        send(tls, target)


def test_other_market_data_routes():
    for path in (
        "/v2/market-quote/quotes?instrument_key=NSE_EQ%7CSYN_A,NSE_EQ%7CSYN_B",
        "/v3/historical-candle/NSE_EQ%7CSYN_A/minutes/1/2026-01-28/2026-01-01",
    ):
        assert _target(BASE + path) == path


@pytest.mark.parametrize("connect,total", [(2001, 2001), (1, 5001)])
def test_timeouts_count_and_delay(tls, connect, total):
    api = client(tls, replace(OK, connect_ms=connect, elapsed_ms=total), OK)
    with pytest.raises(MockError, match="TRANSIENT"):
        api.intraday("syn:ALPHA", 0)
    with pytest.raises(MockError, match="DEFER"):
        api.intraday("syn:ALPHA", total + 999)
    assert api.intraday("syn:ALPHA", total + 1000)


def test_time_bounds_and_expiry(tls):
    assert send(tls, connect_ms=2000, total_ms=5000) == b"{}"
    with pytest.raises(TransportError, match="EXPIRED"):
        send(tls, now_ms=5000, total_ms=5000)
    assert not tls._token


@pytest.mark.parametrize(
    "change",
    [
        {"connect_ms": True},
        {"total_ms": -1},
        {"total_ms": 1, "connect_ms": 2},
        {"status": True},
        {"body": b"x" * 2_000_001},
    ],
    ids=["bool", "negative", "inverted", "status", "size"],
)
def test_bad_metadata(tls, change):
    with pytest.raises(TransportError, match="INVALID_EXCHANGE"):
        send(tls, **change)


def test_session_and_response_redaction(tls, capsys, caplog):
    marker = bytes(tls._token)
    assert marker.decode() not in repr(tls)
    with pytest.raises(TypeError):
        pickle.dumps(tls)
    with pytest.raises(TransportError) as error:
        send(tls, body=b"echo " + marker)
    assert not tls._token
    assert marker.decode() not in str(error.value) + str(capsys.readouterr()) + caplog.text


@pytest.mark.parametrize("status", [401, 403, 429])
def test_session_failure_stops_further_requests(tls, status):
    api = client(tls, replace(OK, status=status), OK)
    with pytest.raises(MockError, match="SESSION_STOPPED"):
        api.intraday("syn:ALPHA", 0)
    assert not tls._token
    with pytest.raises(MockError, match="CLOSED"):
        api.intraday("syn:ALPHA", 50)


def test_no_follow_and_close(tls):
    api = client(tls, replace(OK, status=302, body=b"https://other.invalid"), OK)
    with pytest.raises(MockError, match="HTTP_REJECTED"):
        api.intraday("syn:ALPHA", 0)
    tls.close()
    with pytest.raises(MockError, match="TRANSPORT_STOPPED"):
        api.intraday("syn:ALPHA", 1)


def test_no_callback():
    with pytest.raises(MockError):
        client(lambda: None, OK)


def test_no_authorization_before_verified_peer(peers, monkeypatch):
    def unexpected(*args):
        pytest.fail("Application data sent before handshake verification")

    monkeypatch.setattr(upstox_tls, "_transfer", unexpected)
    session = OfflineTLS(*peers[1], expires_ms=100)
    with pytest.raises(TransportError, match="TLS_EXCHANGE_FAILED"):
        send(session)
    assert not session._token


def test_each_exchange_uses_fresh_tls_and_only_one_bearer(tls, monkeypatch):
    original = upstox_tls._transfer
    observed = []

    def inspect(sender, receiver, message):
        if message.startswith(b"GET "):
            assert message.count(b"Authorization: Bearer ") == 1
            assert message.count(tls._token) == 1
            assert b"Connection: close\r\n" in message
            assert sender.server_hostname == "market-data.invalid"
            assert sender.context.verify_mode == ssl.CERT_REQUIRED
            assert sender.context.check_hostname
            assert sender.context.minimum_version >= ssl.TLSVersion.TLSv1_2
            observed.append(sender)
        return original(sender, receiver, message)

    monkeypatch.setattr(upstox_tls, "_transfer", inspect)
    send(tls)
    send(tls, now_ms=1)
    assert len(observed) == 2 and observed[0] is not observed[1]


def test_closed_on_context_exit(peers):
    with OfflineTLS(*peers[0], expires_ms=100) as session:
        reference = session._token
        assert reference
    assert not reference
    with pytest.raises(TransportError, match="SESSION_CLOSED"):
        send(session)


def test_transport_clock_rollback(tls):
    send(tls, now_ms=100)
    with pytest.raises(TransportError, match="INVALID_EXCHANGE"):
        send(tls, now_ms=99)
