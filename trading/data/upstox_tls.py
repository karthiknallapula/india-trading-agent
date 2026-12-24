"""Socket-free HTTPS rehearsal. Trust only the supplied test certificate on a reserved host."""

import re
import secrets
import ssl
from datetime import date

HOST = "market-data.invalid"
ORIGIN = "https://api.upstox.com"
MAX_BYTES = 2_000_000
KEY = r"NSE_EQ%7CSYN_[A-Z0-9_-]{1,32}"
QUOTE_PATH = "/v2/market-quote/quotes?instrument_key="
INTRADAY = re.compile(rf"/v3/historical-candle/intraday/{KEY}/minutes/1")
HISTORY = re.compile(rf"/v3/historical-candle/{KEY}/minutes/1/([0-9-]{{10}})/([0-9-]{{10}})")


class TransportError(ValueError):
    """Fixed messages only. No raw URI, headers, body or underlying TLS errors."""


def _target(url: str) -> str:
    if type(url) is not str or not url.startswith(ORIGIN + "/") or len(url) > 25000:
        raise TransportError("DESTINATION_DENIED")
    path = url[len(ORIGIN) :]
    if path.startswith(QUOTE_PATH):
        keys = path[len(QUOTE_PATH) :].split(",")
        if (
            len(keys) <= 500
            and len(set(keys)) == len(keys)
            and all(re.fullmatch(KEY, k) for k in keys)
        ):
            return path
    if INTRADAY.fullmatch(path):
        return path
    match = HISTORY.fullmatch(path)
    if match:
        try:
            last, first = map(date.fromisoformat, match.groups())
            if first >= date(2022, 1, 1) and 0 <= (last - first).days < 28:
                return path
        except ValueError:
            pass
    raise TransportError("ROUTE_DENIED")


def _pair(trust_pem: str, peer: ssl.SSLContext):
    # An empty client trust store avoids ambient proxies, CA overrides and SSLKEYLOGFILE.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.hostname_checks_common_name = False
    ctx.load_verify_locations(cadata=trust_pem)
    outgoing, incoming = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = ctx.wrap_bio(incoming, outgoing, server_hostname=HOST)
    server = peer.wrap_bio(outgoing, incoming, server_side=True)
    pending = [client, server]
    for _ in range(12):
        for side in pending.copy():
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                continue
            pending.remove(side)
        if not pending:
            return client, server
    raise TransportError("HANDSHAKE_INCOMPLETE")


def _transfer(sender, receiver, message):
    if sender.write(message) != len(message):
        raise TransportError("PARTIAL_WRITE")
    result = bytearray()
    while len(result) < len(message):
        block = receiver.read(min(16384, len(message) - len(result)))
        if not block:
            raise TransportError("PARTIAL_READ")
        result.extend(block)
    return bytes(result)


class OfflineTLS:
    """Single-owner synthetic bearer lifetime. Each GET uses fresh in-memory TLS state."""

    __slots__ = ("_peer", "_trust", "_expires", "_token", "_last")

    def __init__(self, trust_pem: str, peer: ssl.SSLContext, *, expires_ms: int):
        if (
            type(peer) is not ssl.SSLContext
            or peer.protocol != ssl.PROTOCOL_TLS_SERVER
            or peer.keylog_filename is not None
            or type(trust_pem) is not str
            or type(expires_ms) is not int
            or expires_ms <= 0
        ):
            raise TransportError("INVALID_FIXTURE")
        self._peer = peer
        self._trust = trust_pem
        self._expires = expires_ms
        self._last = -1
        self._token = bytearray(b"fixture-" + secrets.token_hex(16).encode("ascii"))

    def __getstate__(self):
        raise TypeError("SESSION_NOT_SERIALIZABLE")

    def close(self):
        self._token[:] = b"\0" * len(self._token)
        self._token.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def exchange(self, url, *, now_ms, connect_ms, total_ms, status, body):
        target = _target(url)
        if not self._token:
            raise TransportError("SESSION_CLOSED")
        if (
            any(type(x) is not int for x in (now_ms, connect_ms, total_ms, status))
            or now_ms < 0
            or now_ms < self._last
            or not 0 <= connect_ms <= total_ms
            or not 100 <= status <= 599
            or type(body) is not bytes
            or len(body) > MAX_BYTES
        ):
            raise TransportError("INVALID_EXCHANGE")
        self._last = now_ms
        if now_ms + total_ms >= self._expires:
            self.close()
            raise TransportError("SESSION_EXPIRED")
        if connect_ms > 2000 or total_ms > 5000:
            raise TransportError("TIMEOUT")
        if self._peer.keylog_filename is not None:
            self.close()
            raise TransportError("KEYLOG_DENIED")
        try:
            client, server = _pair(self._trust, self._peer)
            # Build the authorization field only after the peer's identity has been verified.
            request = (
                f"GET {target} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n"
                "Accept: application/json\r\nAuthorization: Bearer "
            ).encode("ascii")
            wire = request + self._token + b"\r\n\r\n"
            if _transfer(client, server, wire) != wire:
                raise TransportError("REQUEST_MISMATCH")
            header = (
                f"HTTP/1.1 {status} Fixture\r\nContent-Length: {len(body)}\r\n"
                "Content-Type: application/json\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            response = _transfer(server, client, header + body)
            if response == header + body and self._token not in body:
                if status in (401, 403, 429):
                    self.close()
                return response[len(header) :]
        except (OSError, ValueError, RuntimeError, OverflowError):
            pass
        self.close()
        raise TransportError("TLS_EXCHANGE_FAILED")
