"""Reproduce the private review from exact copies of the eight NSE files."""

import argparse
import csv
import sys
import zipfile
from pathlib import Path

from trading.domain.encoding import canonical_json

from . import review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        report = review(args.directory)
    except (ValueError, OSError, ArithmeticError, KeyError, csv.Error, zipfile.BadZipFile):
        parser.exit(2, "BLOCKED. Check dated security files, circulars and month-end evidence.\n")
    sys.stdout.buffer.write(canonical_json(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
