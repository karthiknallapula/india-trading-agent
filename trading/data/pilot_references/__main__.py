"""Review a pinned historical reference bundle offline."""

import argparse
from datetime import UTC, datetime
from pathlib import Path

from trading.domain.encoding import canonical_json

from . import review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        result = review(args.directory, args.sha256, reviewed_at=datetime.now(UTC))
    except (OSError, ValueError, ArithmeticError, RecursionError):
        parser.exit(2, "BLOCKED: check bundle, pin, scope, rights and source files.\n")
    print(canonical_json(result).decode(), end="")
    return 2 if result["status"] == "BLOCKED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
