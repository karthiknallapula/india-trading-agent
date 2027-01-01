"""Create private Scope A worksheets and return redacted progress only."""

import sys
from datetime import UTC, datetime

from trading.domain.encoding import canonical_json

from . import run


def main():
    stage, name = sys.argv[1:] if len(sys.argv) == 3 else ("", "")
    result = run(stage, name, datetime.now(UTC))
    print(canonical_json(result).decode(), end="")
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
