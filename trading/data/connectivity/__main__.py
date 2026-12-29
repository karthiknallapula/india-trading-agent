"""Run the authorized five-request Upstox pilot on Windows. No order or account routes."""

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from trading.domain.encoding import canonical_json

from ..analytics_reader import __main__ as reader
from . import archive
from .assessment import _batch
from .assessment import report as report

FAILURES = {
    10: "Use Windows with standard trust settings and no TLS debug overrides.",
    11: "Authorization denied. Check the Analytics Token locally.",
    12: "Rate limited. Stop and check other API activity.",
    13: "Connection or response deadline exceeded.",
    14: "Pilot cooldown active. Wait 31 minutes from the previous attempt.",
    15: "Check the stored credential, local quota file and HTTPS connection.",
}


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
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=["store", "forget", "run", "verify"])
    parser.add_argument("--retain-private", action="store_true")
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if args.retain_private and args.command != "run":
        parser.error("--retain-private is only for run")
    if (args.sha256 is not None) != (args.command == "verify"):
        parser.error("verify requires --sha256 and only verify accepts it")
    if sys.platform != "win32":
        parser.error("This helper requires a local Windows terminal.")
    if args.command == "verify":
        try:
            status = archive.verify(args.sha256)
        except (OSError, ValueError, ArithmeticError, RecursionError, KeyError, TypeError):
            print(
                "Private archive verification failed. Check the pin and local files.",
                file=sys.stderr,
            )
            sys.exit(2)
        print("Private archive verified.", status, "No trading approval.")
        return
    run = args.command == "run"
    command = "history" if run else args.command
    try:
        if args.retain_private:
            archive.directory(create=True)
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
    if args.retain_private:
        if quality.status == "BLOCKED":
            print("Blocked batch. Only diagnostic evidence saved.")
        else:
            try:
                pin = archive.store(result.stdout, cutoff)
            except (OSError, ValueError, ArithmeticError, RecursionError):
                print("Private archive failed. No automatic retry.", file=sys.stderr)
                sys.exit(2)
            print("Private archive SHA-256", pin)
    print("Assumed regular sessions. Dated tick checks unavailable. No trading approval.")
    sys.exit({"CLEAN": 0, "REVIEW": 1, "BLOCKED": 2}[quality.status])


if __name__ == "__main__":
    main()
