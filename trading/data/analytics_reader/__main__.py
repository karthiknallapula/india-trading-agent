"""Isolated Windows helper. Launch with -I -S. No imports from the research package."""

import base64
import ctypes as ct
import getpass
import http.client
import os
import re
import sqlite3
import ssl
import sys
import threading
import time
from pathlib import Path

HOST = "api.upstox.com"
TARGET = "IndiaTradingAgent/UpstoxAnalytics/M243"
SAMPLE = {
    "RELIANCE": "INE002A01018",
    "INFY": "INE009A01021",
    "HDFCBANK": "INE040A01034",
    "ICICIBANK": "INE090A01021",
    "TCS": "INE467B01029",
}
FIRST, LAST = "2026-12-14", "2026-12-18"
LIMIT = 2_000_000


class Credential(ct.Structure):
    # CREDENTIALW. FILETIME consists of two DWORDs, with DWORD alignment.
    _fields_ = [
        ("flags", ct.c_uint32),
        ("type", ct.c_uint32),
        ("target", ct.c_wchar_p),
        ("comment", ct.c_wchar_p),
        ("written", ct.c_uint32 * 2),
        ("size", ct.c_uint32),
        ("blob", ct.c_void_p),
        ("persist", ct.c_uint32),
        ("count", ct.c_uint32),
        ("attributes", ct.c_void_p),
        ("alias", ct.c_wchar_p),
        ("user", ct.c_wchar_p),
    ]


def _validate(token):
    if not re.fullmatch(rb"[A-Za-z0-9._~+/=-]{20,2560}", token):
        raise ValueError


def _vault(command):
    api = ct.WinDLL("advapi32.dll", winmode=0x800)
    pointer = ct.POINTER(Credential)
    api.CredWriteW.argtypes = [pointer, ct.c_uint32]
    api.CredReadW.argtypes = [ct.c_wchar_p, ct.c_uint32, ct.c_uint32, ct.POINTER(pointer)]
    api.CredDeleteW.argtypes = [ct.c_wchar_p, ct.c_uint32, ct.c_uint32]
    api.CredFree.argtypes = [ct.c_void_p]
    api.CredFree.restype = None
    if command == "forget":
        if not api.CredDeleteW(TARGET, 1, 0):
            raise ValueError
        return
    if command == "store":
        if not sys.stdin.isatty() or sys.stdin is not sys.__stdin__:
            raise ValueError
        token = getpass.getpass("Analytics Token (hidden): ").encode("ascii")
        _validate(token)
        buf = ct.create_string_buffer(token)
        record = Credential(
            type=1,
            target=TARGET,
            size=len(token),
            blob=ct.addressof(buf),
            persist=2,
            user="Analytics",
        )
        try:
            if not api.CredWriteW(ct.byref(record), 0):
                raise ValueError
        finally:
            ct.memset(buf, 0, len(token))
        return
    ptr = pointer()
    if not api.CredReadW(TARGET, 1, 0, ct.byref(ptr)):
        raise ValueError
    try:
        token = ct.string_at(ptr.contents.blob, ptr.contents.size)
        _validate(token)
        return token
    finally:
        ct.memset(ptr.contents.blob, 0, ptr.contents.size)
        api.CredFree(ptr)


def _reserve(path, now):
    """Reserve the whole five-call batch before the first connection, even on failure."""
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS quota (id INTEGER PRIMARY KEY, until_s INTEGER)")
        row = db.execute("SELECT until_s FROM quota WHERE id=1").fetchone()
        if row and now < row[0]:
            return False
        db.execute("INSERT OR REPLACE INTO quota VALUES(1, ?)", (now + 1860,))
        db.commit()
        return True
    finally:
        db.close()


def _path(symbol, minutes=1):
    if type(minutes) is not int or minutes not in (1, 5):
        raise ValueError
    return f"/v3/historical-candle/NSE_EQ%7C{SAMPLE[symbol]}/minutes/{minutes}/{LAST}/{FIRST}"


def _body(response, token):
    if response.status in (401, 403):
        raise SystemExit(11)
    if response.status == 429:
        raise SystemExit(12)
    headers = response.headers
    if (
        response.status != 200
        or headers.get_content_type() != "application/json"
        or len(headers.get_all("Content-Type", [])) != 1
        or headers.get("Content-Encoding", "identity").lower() != "identity"
    ):
        raise ValueError
    lengths = headers.get_all("Content-Length", [])
    transfer = headers.get_all("Transfer-Encoding", [])
    if transfer:
        if lengths or len(transfer) != 1 or transfer[0].lower() != "chunked":
            raise ValueError
    elif len(lengths) != 1 or not re.fullmatch("[0-9]{1,7}", lengths[0]) or int(lengths[0]) > LIMIT:
        raise ValueError
    data = response.read(LIMIT + 1)
    if not 0 < len(data) <= LIMIT or token in data or (lengths and len(data) != int(lengths[0])):
        raise ValueError
    return data


def _watchdog(seconds):
    timer = threading.Timer(seconds, os._exit, args=(13,))
    timer.daemon = True
    timer.start()
    return timer


def _get(symbol, context, token, minutes=1):
    path = _path(symbol, minutes)
    conn = http.client.HTTPSConnection(HOST, timeout=2, context=context)
    total = _watchdog(5)
    connect = _watchdog(2)
    try:
        conn.connect()
        connect.cancel()
        conn.auto_open = False
        conn.request(
            "GET",
            path,
            headers={
                "Authorization": b"Bearer " + token,
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        with conn.getresponse() as response:
            return _body(response, token)
    finally:
        conn.close()
        connect.cancel()
        total.cancel()


def _context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.hostname_checks_common_name = False
    context.load_default_certs()
    return context


def main():
    if (
        sys.platform != "win32"
        or not sys.flags.isolated
        or not sys.flags.no_site
        or len(sys.argv) != 2
    ):
        return 10
    command = sys.argv[1]
    if command in ("store", "forget"):
        _vault(command)
        return 0
    if (
        command not in ("history", "history-five")
        or sys.stdout.isatty()
        or any(
            os.environ.get(k)
            for k in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF")
        )
    ):
        return 10
    context = _context()
    token = _vault("read")
    directory = Path(os.environ["LOCALAPPDATA"]) / "IndiaTradingAgent"
    if not directory.is_absolute() or directory.is_symlink() or directory.is_junction():
        return 10
    directory.mkdir(exist_ok=True)
    path = directory / "pilot.sqlite"
    if path.is_symlink() or not _reserve(path, int(time.time())):
        return 14
    deadline = _watchdog(35)
    minutes = 5 if command == "history-five" else 1
    for symbol in SAMPLE:
        data = _get(symbol, context, token, minutes)
        label = _path(symbol, minutes) if minutes == 5 else symbol
        print(label, base64.b64encode(data).decode("ascii"), flush=True)
    deadline.cancel()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(15)
