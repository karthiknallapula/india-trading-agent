"""Inspect the fixed review or reproduce it from local NSE and community snapshots."""

import argparse
import sys
from pathlib import Path

from trading.domain.encoding import canonical_json

from . import reviewed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    try:
        result = reviewed(args.evidence)
    except (OSError, ValueError, KeyError, ArithmeticError, RecursionError):
        parser.exit(2, "BLOCKED. Check source snapshots, dates and roster.\n")
    if args.evidence is None:
        print("Stored retrospective review. Local sources were not rechecked.", file=sys.stderr)
    sys.stdout.buffer.write(canonical_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
