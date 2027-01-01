"""Create private Scope A worksheets and return redacted progress only."""

import sys
from datetime import UTC, datetime

from trading.domain.encoding import canonical_json

from . import provenance, run


def _ask(prompt):
    print(prompt, file=sys.stderr, end="", flush=True)
    return input().strip()


def main():
    stage, name = sys.argv[1:] if len(sys.argv) == 3 else ("", "")
    ask = (
        _ask
        if stage in ("assist", *provenance.STAGES) and sys.stdin.isatty() and sys.stderr.isatty()
        else None
    )
    result = run(stage, name, datetime.now(UTC), ask=ask)
    print(canonical_json(result).decode(), end="")
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
