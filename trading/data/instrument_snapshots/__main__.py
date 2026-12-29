"""Capture, verify or compare private NSE instrument files offline."""

import argparse
import json
import sys
import zlib
from datetime import UTC, datetime
from pathlib import Path

from . import MAX_INPUT, capture, compare, verify


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("capture", allow_abbrev=False)
    ingest.add_argument("file", type=Path)
    ingest.add_argument("--sha256", required=True)
    commands.add_parser("verify").add_argument("pin")
    diff = commands.add_parser("compare")
    diff.add_argument("before")
    diff.add_argument("after")
    args = parser.parse_args()
    try:
        if args.command == "compare":
            result = compare(args.before, args.after, datetime.now(UTC))
        else:
            if args.command == "capture":
                if args.file.is_symlink() or not args.file.is_file():
                    raise ValueError("Expected regular file")
                with args.file.open("rb") as stream:
                    raw = stream.read(MAX_INPUT + 1)
                pin = capture(raw, args.sha256.lower(), datetime.now(UTC))
            else:
                pin = args.pin
            doc = verify(pin, datetime.now(UTC))
            result = dict(
                status=doc["status"],
                pin=pin,
                observed_utc=doc["observed_utc"],
                observation_date_ist=doc["observation_date_ist"],
                equities=len(doc["equities"]),
                cas_unknown=sum(r["cas_eligible"] is None for r in doc["equities"].values()),
            )
    except (
        ValueError,
        TypeError,
        KeyError,
        ArithmeticError,
        OSError,
        EOFError,
        zlib.error,
        RecursionError,
    ):
        print("BLOCKED. Check file, pins, observation order and private storage.", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
