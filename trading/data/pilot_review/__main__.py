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


def fetch():
    if sys.platform != "win32":
        raise ValueError("Windows only")
    private_store.directory(instrument_snapshots.STORE[0], create=True)
    child = subprocess.run(
        [sys.executable, "-I", "-S", str(Path(public_file.__file__).resolve())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=45,
        check=True,
    )
    raw = child.stdout
    return instrument_snapshots.capture(raw, hashlib.sha256(raw).hexdigest(), datetime.now(UTC))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch")
    check = commands.add_parser("check", allow_abbrev=False)
    check.add_argument("snapshot")
    check.add_argument("--history")
    check.add_argument("--baseline")
    args = parser.parse_args()
    stage = "offline verification"
    try:
        if args.command == "fetch":
            stage = "snapshot acquisition or storage"
            pin = fetch()
            stage = "snapshot verification"
            result = review(pin, datetime.now(UTC))
            result["snapshot_pin"] = pin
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
            f"BLOCKED during {stage}. Check source, storage, pins and timestamps.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
