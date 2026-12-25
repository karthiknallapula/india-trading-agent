"""Run the authorized five-request Upstox pilot on Windows. No order or account routes."""

import argparse
import base64
import hashlib
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..history_quality import MINUTE, _audit_grid
from ..quality_report import QualityReport, SessionReport
from ..upstox_mock import Reply, _decode, _minutes

DAYS = tuple(date.fromisoformat(reader.FIRST) + timedelta(days=i) for i in range(5))
FAILURES = {
    10: "Use Windows with standard trust settings and no TLS debug overrides.",
    11: "Authorization denied. Check the Analytics Token locally.",
    12: "Rate limited. Stop and check other API activity.",
    13: "Connection or response deadline exceeded.",
    14: "Pilot cooldown active. Wait 31 minutes from the previous attempt.",
    15: "Check the stored credential, local quota file and HTTPS connection.",
}


def _parse(body, symbol, cutoff):
    reply = Reply(reader._path(symbol), 200, body, cutoff)
    return _decode(reply, lambda data, at: _minutes(data, at, symbol, (DAYS[0], DAYS[-1])))


def report(payload: bytes, cutoff: datetime):
    """The batch completion time is a conservative retrieval bound, never publication."""
    if cutoff.utcoffset() is None or cutoff <= datetime.combine(DAYS[-1], time(15, 30), IST):
        raise ValueError("Invalid cutoff")
    sessions = []
    digest = hashlib.sha256()
    for symbol, line in zip(reader.SAMPLE, payload.splitlines(), strict=True):
        name, encoded = line.split(b" ", 1)
        if name != symbol.encode():
            raise ValueError("Unexpected sample")
        body = base64.b64decode(encoded, validate=True)
        digest.update(hashlib.sha256(body).digest())
        rows = _parse(body, symbol, cutoff)
        for day in DAYS:
            opening = datetime.combine(day, time(9, 15), IST).astimezone(UTC)
            slots = tuple(opening + i * MINUTE for i in range(375))
            daily = tuple(row for row in rows if row.start.date() == day)
            audit = _audit_grid(
                daily,
                symbol,
                day.isoformat(),
                opening,
                cutoff,
                (slots,),
                {(slot, 1) for slot in slots},
                (1,),
                None,
                None,
            )
            key = reader._path(symbol) + "#" + day.isoformat()
            sessions.append(SessionReport(day, 1, hashlib.sha256(key.encode()).hexdigest(), audit))
    return QualityReport(
        "upstox-history-v3", digest.hexdigest(), None, "upstox-connectivity", tuple(sessions)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["store", "forget", "run"])
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This helper requires a local Windows terminal.")
    run = args.command == "run"
    command = "history" if run else args.command
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(Path(reader.__file__).resolve()), command],
            stdin=subprocess.DEVNULL if run else None,
            stdout=subprocess.PIPE if run else None,
            stderr=subprocess.DEVNULL if run else None,
            timeout=35 if run else None,
            check=False,
        )
        if result.returncode:
            sys.exit(FAILURES.get(result.returncode, "Helper stopped. No automatic retry."))
        if not run:
            print(
                "Local credential updated." if command == "store" else "Local credential removed."
            )
            return
        quality = report(result.stdout, datetime.now(UTC))
    except (OSError, subprocess.SubprocessError, ValueError, ArithmeticError):
        sys.exit("Pilot stopped. No report. Check transport and response format locally.")
    print(quality.markdown())
    print("Five history responses verified. Dated tick sizes remain unverified.")
    if quality.status == "BLOCKED":
        sys.exit(2)


if __name__ == "__main__":
    main()
