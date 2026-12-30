"""Check local pilot coverage and, with pinned evidence, historical tick alignment."""

import argparse
import zlib
from datetime import UTC, datetime
from pathlib import Path

from trading.domain.encoding import canonical_json

from . import review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report")
    parser.add_argument("--history")
    parser.add_argument("--snapshot")
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--basis-sha256")
    parser.add_argument("--nse-summary", type=Path)
    parser.add_argument("--daily-reference", type=Path)
    parser.add_argument("--volume-reference", type=Path)
    parser.add_argument("--session-evidence", type=Path)
    parser.add_argument("--session-sha256")
    parser.add_argument("--readiness", action="store_true", help="Aggregate-only acceptance gaps")
    parser.add_argument("--native", help="Five-minute pin or auto for exactly one archive")
    parser.add_argument("--intraday", type=Path, help="Local minute reference manifest")
    parser.add_argument("--intraday-sha256", help="Expected SHA-256 of the manifest")
    args = parser.parse_args()
    try:
        result = review(reviewed_at=datetime.now(UTC), **vars(args))
    except (
        EOFError,
        zlib.error,
        AttributeError,
        OSError,
        ValueError,
        ArithmeticError,
        RecursionError,
        KeyError,
        TypeError,
    ):
        parser.exit(
            2, "BLOCKED. Check prior report, archive selection, evidence, pins and dates.\n"
        )
    print(canonical_json(result).decode())
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
