"""Fetch a public instrument snapshot once or review local pilot evidence offline."""

import argparse
import hashlib
import json
import subprocess
import sys
import zlib
from datetime import UTC, datetime
from pathlib import Path

from .. import instrument_snapshots, private_store
from . import public_file, review


def _download():
    child = subprocess.run(
        [sys.executable, "-I", "-S", str(Path(public_file.__file__).resolve())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=45,
        check=True,
    )
    return child.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", allow_abbrev=False)
    fetch.add_argument("--summary-only", action="store_true", help="Omit the private snapshot pin")
    check = commands.add_parser("check", allow_abbrev=False)
    check.add_argument("snapshot")
    check.add_argument("--history")
    check.add_argument("--baseline")
    reconcile = commands.add_parser("reconcile", allow_abbrev=False)
    reconcile.add_argument("report", help="Prior local schema-4 pilot report filename")
    reconcile.add_argument("--snapshot", help="Required when multiple observations exist")
    reconcile.add_argument("--history", help="Pin of a later private capture")
    reconcile.add_argument(
        "--five-minute",
        action="store_true",
        help="Verify derived bars from a single or explicitly pinned history capture",
    )
    reconcile.add_argument(
        "--extremes",
        action="store_true",
        help="Include five-minute checks and 100x volume diagnostics",
    )
    args = parser.parse_args()
    stage = "offline verification"
    try:
        if args.command == "fetch":
            stage = "Windows storage preflight"
            if sys.platform != "win32":
                raise ValueError("Windows only")
            private_store.directory(instrument_snapshots.STORE[0], create=True)
            stage = "public download"
            raw = _download()
            stage = "instrument file validation"
            data = instrument_snapshots.encode_snapshot(
                raw, hashlib.sha256(raw).hexdigest(), datetime.now(UTC)
            )
            stage = "snapshot storage"
            pin = private_store.publish(data, *instrument_snapshots.STORE)
            stage = "snapshot verification"
            result = review(pin, datetime.now(UTC))
            if not args.summary_only:
                result["snapshot_pin"] = pin
        elif args.command == "reconcile":
            stage = (
                "offline five-minute checks"
                if args.five_minute or args.extremes
                else "offline report and capture reconciliation"
            )
            result = review(
                args.snapshot,
                datetime.now(UTC),
                history_pin=args.history,
                report=args.report,
                aggregate=args.five_minute,
                extremes=args.extremes,
            )
        else:
            result = review(
                args.snapshot, datetime.now(UTC), history_pin=args.history, baseline=args.baseline
            )
    except subprocess.SubprocessError:
        print("BLOCKED. Public download failed. No automatic retry.", file=sys.stderr)
        return 2
    except (
        OSError,
        ValueError,
        ArithmeticError,
        KeyError,
        TypeError,
        RecursionError,
        EOFError,
        zlib.error,
    ):
        print(
            f"BLOCKED during {stage}. No automatic retry.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
