"""Reproduce the private reference from five pinned NSE final files."""

import argparse
import csv
import zipfile
from pathlib import Path

from trading.domain.encoding import canonical_json

from . import build
from .volume import build_volume


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--volume", action="store_true")
    args = parser.parse_args()
    try:
        raw = canonical_json((build_volume if args.volume else build)(args.directory))
        with args.output.open("xb") as stream:
            stream.write(raw)
    except (OSError, ValueError, KeyError, ArithmeticError, csv.Error, zipfile.BadZipFile):
        parser.exit(2, "BLOCKED. Check daily source files and choose an unused output path.\n")
    print("Private daily reference created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
