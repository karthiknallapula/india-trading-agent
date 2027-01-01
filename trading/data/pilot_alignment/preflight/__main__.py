"""Inspect local Scope A prerequisites. Optional private pins arrive on stdin."""

import sys
from datetime import UTC, datetime

from trading.domain.encoding import canonical_json

from . import Pins, inspect


def main():
    args = sys.argv[1:]
    try:
        if len(args) == 1:
            pins = None
        elif len(args) == 2 and args[1] == "--pinned":
            raw = sys.stdin.buffer.read(1025)
            pins = Pins.model_validate_json(raw)
            if len(raw) > 1024 or canonical_json(pins.model_dump()).rstrip() != raw.strip():
                raise ValueError
        else:
            raise ValueError
        result = inspect(args[0], datetime.now(UTC), pins)
    except (ValueError, OSError, OverflowError):
        print('{"status":"BLOCKED","gaps":["INVALID_PREFLIGHT_REQUEST"]}')
        return 2
    print(canonical_json(result).decode(), end="")
    return 2 if result["gaps"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
