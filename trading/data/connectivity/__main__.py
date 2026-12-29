"""Run the authorized five-request Upstox pilot on Windows. No order or account routes."""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from trading.domain.encoding import canonical_json
from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..history_quality import MINUTE, Audit, Finding, _audit_grid
from ..quality_report import QualityReport, SessionReport
from ..upstox_mock import InvalidResponse, Reply, _decode, _minutes

DAYS = tuple(date.fromisoformat(reader.FIRST) + timedelta(days=i) for i in range(5))
OPEN = time(9, 15)
CLOSE = time(15, 30)
PILOT_EXCLUSION_END = time(15, 40)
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
    return _decode(
        reply,
        lambda data, at: _minutes(data, at, symbol, (DAYS[0], DAYS[-1]), audit_zero_volume=True),
    )


def report(payload: bytes, cutoff: datetime):
    return _batch(payload, cutoff)[0]


def _batch(payload: bytes, cutoff: datetime):
    """The batch completion time is a conservative retrieval bound, never publication."""
    if cutoff.utcoffset() is None or cutoff <= datetime.combine(DAYS[-1], CLOSE, IST):
        raise ValueError("Invalid cutoff")
    sessions = []
    responses = []
    digest = hashlib.sha256()
    for symbol, line in zip(reader.SAMPLE, payload.splitlines(), strict=True):
        name, encoded = line.split(b" ", 1)
        if name != symbol.encode():
            raise ValueError("Unexpected sample")
        body = base64.b64decode(encoded, validate=True)
        fingerprint = hashlib.sha256(body)
        digest.update(fingerprint.digest())
        reason = row_number = None
        try:
            rows = _parse(body, symbol, cutoff)
        except InvalidResponse as failure:
            rows = None
            reason, row_number = failure.reason.name, failure.row
        inside = outside = None
        if rows is not None:
            # Decoder timestamps have a fixed IST offset. Count only fully parsed bodies.
            zero_times = [r.start.time() for r in rows if r.volume == 0]
            inside = sum(OPEN <= t < CLOSE for t in zero_times)
            outside = len(zero_times) - inside
        responses.append(
            dict(
                instrument=symbol,
                path=reader._path(symbol),
                sha256=fingerprint.hexdigest(),
                parse="INVALID_RESPONSE" if rows is None else "OK",
                reason=reason,
                row_number=row_number,
                zero_volume_in_session=inside,
                zero_volume_outside_session=outside,
            )
        )
        for day in DAYS:
            opening = datetime.combine(day, OPEN, IST).astimezone(UTC)
            if rows is None:
                # Keep the expected denominator without claiming individual slots were missing.
                audit = Audit(
                    symbol,
                    day.isoformat(),
                    cutoff,
                    (1,),
                    375,
                    0,
                    0,
                    (Finding(opening, 375, "INVALID_RESPONSE"),),
                    (),
                )
            else:
                slots = tuple(opening + i * MINUTE for i in range(375))
                # Only this fixed pilot separates the observed interval after close.
                # All rows already passed structural and duplicate validation.
                daily = []
                excluded = []
                for row in rows:
                    if row.start.date() != day:
                        continue
                    if CLOSE <= row.start.time() < PILOT_EXCLUSION_END:
                        volume = "ZERO_VOLUME" if row.volume == 0 else "POSITIVE_VOLUME"
                        excluded.append(
                            Finding(row.start.astimezone(UTC), 1, "AFTER_CLOSE_EXCLUDED", (volume,))
                        )
                    else:
                        daily.append(row)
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
                if excluded:
                    audit = replace(audit, warnings=(*audit.warnings, *excluded))
            key = reader._path(symbol) + "#" + day.isoformat()
            sessions.append(SessionReport(day, 1, hashlib.sha256(key.encode()).hexdigest(), audit))
    quality = QualityReport(
        "upstox-history-v3", digest.hexdigest(), None, "upstox-connectivity", tuple(sessions)
    )
    return quality, responses


def _save(quality, responses, cutoff):
    directory = Path(os.environ.get("LOCALAPPDATA", "")) / "IndiaTradingAgent"
    if not directory.is_absolute() or directory.is_symlink() or directory.is_junction():
        raise ValueError("Unsafe evidence directory")
    directory.mkdir(exist_ok=True)
    run_id = uuid4().hex
    target = directory / f"pilot-{run_id}.json"
    evidence = canonical_json(
        dict(
            schema_version=4,
            run_id=run_id,
            batch_received_utc=cutoff.astimezone(UTC).isoformat(),
            host=reader.HOST,
            api_version="v3",
            responses=responses,
            quality=json.loads(quality.json_bytes()),
        )
    )
    with NamedTemporaryFile(dir=directory, delete_on_close=False) as temp:
        temp.write(evidence)
        temp.flush()
        os.fsync(temp.fileno())
        temp.close()
        Path(temp.name).replace(target)
    return target.name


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
            print(
                FAILURES.get(result.returncode, "Helper stopped. No automatic retry."),
                file=sys.stderr,
            )
            sys.exit(2)
        if not run:
            print(
                "Local credential updated." if command == "store" else "Local credential removed."
            )
            return
        cutoff = datetime.now(UTC)
        quality, responses = _batch(result.stdout, cutoff)
    except (OSError, subprocess.SubprocessError, ValueError, ArithmeticError):
        print(
            "Pilot stopped. No report. Check transport and response format locally.",
            file=sys.stderr,
        )
        sys.exit(2)
    try:
        filename = _save(quality, responses, cutoff)
    except (OSError, ValueError):
        print(
            "Pilot stopped. Evidence could not be saved. Do not retry automatically.",
            file=sys.stderr,
        )
        sys.exit(2)
    print(quality.markdown())
    for item in responses:
        if item["reason"]:
            location = f" row {item['row_number']}" if item["row_number"] else ""
            print(f"Parse failure {item['instrument']} {item['reason']}{location}")
        elif item["zero_volume_in_session"] or item["zero_volume_outside_session"]:
            print(
                f"Zero volume {item['instrument']} "
                f"in_session={item['zero_volume_in_session']} "
                f"outside_session={item['zero_volume_outside_session']}"
            )
    print("Local evidence", filename)
    print("Assumed regular sessions. Dated tick checks unavailable. No trading approval.")
    sys.exit({"CLEAN": 0, "REVIEW": 1, "BLOCKED": 2}[quality.status])


if __name__ == "__main__":
    main()
