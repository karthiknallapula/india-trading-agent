"""Offline corporate action observations and historical candle revision checks."""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import compare, events


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("capture", allow_abbrev=False)
    ingest.add_argument("file", type=Path)
    ingest.add_argument("--isin", required=True)
    ingest.add_argument("--sha256", required=True)
    commands.add_parser("verify").add_argument("pin")
    for command in ("events", "history"):
        diff = commands.add_parser(command, allow_abbrev=False)
        diff.add_argument("before")
        diff.add_argument("after")
        if command == "history":
            diff.add_argument("--action", action="append", default=[])
    args = parser.parse_args()
    try:
        if args.command == "history":
            result = compare(args.before, args.after, datetime.now(UTC), args.action)
        elif args.command == "events":
            result = events.compare(args.before, args.after, datetime.now(UTC))
        else:
            if args.command == "capture":
                if args.file.is_symlink() or not args.file.is_file():
                    raise ValueError("Expected file")
                with args.file.open("rb") as stream:
                    raw = stream.read(events.MAX_INPUT + 1)
                pin = events.capture(raw, args.isin, args.sha256.lower(), datetime.now(UTC))
            else:
                pin = args.pin
            doc = events.verify(pin, datetime.now(UTC))
            result = dict(
                status="REVIEW",
                pin=pin,
                isin=doc["isin"],
                observed_utc=doc["observed_utc"],
                event_count=len(doc["events"]),
                identity=doc["identity"],
            )
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        print(
            "BLOCKED. Check private files, pins, ISIN, format and observation order.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
