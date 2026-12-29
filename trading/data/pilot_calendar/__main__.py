"""Inspect the fixed NSE schedule or verify local copies of its public sources."""

import argparse
from pathlib import Path

from trading.domain.encoding import canonical_json

from . import SOURCES, schedule


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    try:
        result = schedule(args.evidence)
    except (OSError, ValueError):
        parser.exit(2, "BLOCKED. Check schedule scope and source snapshots.\n")
    result["sources"] = {
        name: dict(url=url, sha256=digest) for name, (url, digest) in SOURCES.items()
    }
    print(canonical_json(result).decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
