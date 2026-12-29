"""Isolated Windows reader for the public NSE instrument file. No credentials."""

import http.client
import os
import ssl
import sys

HOST = "assets.upstox.com"
PATH = "/market-quote/instruments/exchange/NSE.json.gz"
LIMIT = 32 * 1024**2


def _body(response):
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    transfers = headers.get_all("Transfer-Encoding", [])
    if response.status != 200 or headers.get_all("Content-Encoding", []) not in (
        [],
        ["identity"],
        ["gzip"],
    ):
        raise ValueError
    if transfers:
        if lengths or transfers != ["chunked"]:
            raise ValueError
    elif (
        len(lengths) != 1
        or not lengths[0].isascii()
        or not lengths[0].isdigit()
        or not 0 < int(lengths[0]) <= LIMIT
    ):
        raise ValueError
    data = response.read(LIMIT + 1)
    if (
        not data.startswith(b"\x1f\x8b")
        or len(data) > LIMIT
        or (lengths and len(data) != int(lengths[0]))
    ):
        raise ValueError
    return data


def _get():
    if any(
        os.environ.get(key)
        for key in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF")
    ):
        raise ValueError
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.hostname_checks_common_name = False
    context.load_default_certs()
    conn = http.client.HTTPSConnection(HOST, timeout=10, context=context)
    try:
        conn.request(
            "GET", PATH, headers={"User-Agent": "IndiaTradingAgent/1.0", "Connection": "close"}
        )
        with conn.getresponse() as response:
            return _body(response)
    finally:
        conn.close()


if __name__ == "__main__":
    if (
        sys.platform != "win32"
        or not sys.flags.isolated
        or not sys.flags.no_site
        or len(sys.argv) != 1
        or sys.stdout.isatty()
    ):
        sys.exit(2)
    try:
        sys.stdout.buffer.write(_get())
    except (ValueError, OSError, http.client.HTTPException):
        sys.exit(2)
