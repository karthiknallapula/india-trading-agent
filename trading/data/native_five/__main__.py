"""Check local evidence, explicitly capture five native responses, or compare offline."""

import argparse
import json
import subprocess
import sys
import zlib
from datetime import UTC, datetime
from pathlib import Path

from .. import private_store
from ..analytics_reader import __main__ as reader
from ..connectivity.__main__ import FAILURES
from ..upstox_mock import InvalidResponse
from . import STORE, compare, prepare, store


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("check", "capture", "compare"):
        command = commands.add_parser(action, allow_abbrev=False)
        command.add_argument("report")
        command.add_argument("--history")
        command.add_argument("--snapshot")
        if action == "capture":
            command.add_argument("--retain-private", action="store_true", required=True)
        if action == "compare":
            command.add_argument("--native")
            command.add_argument(
                "--after-close", action="store_true", help="Also reconcile excluded volumes offline"
            )
    args = parser.parse_args()
    stage = "local pilot reconciliation"
    try:
        reference = prepare(args.report, datetime.now(UTC), args.history, args.snapshot)
        if args.action == "check":
            result = dict(
                status="REVIEW",
                expected=len(reference.bars),
                priority_windows=len(reference.priority),
                native_checked=False,
            )
        else:
            if args.action == "capture":
                stage = "Windows private storage preflight"
                if sys.platform != "win32":
                    raise ValueError
                private_store.directory(STORE[0], create=True)
                stage = "native download"
                child = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        str(Path(reader.__file__).resolve()),
                        "history-five",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=35,
                    check=False,
                )
                if child.returncode:
                    print(
                        FAILURES.get(
                            child.returncode, "Native download failed. No automatic retry."
                        ),
                        file=sys.stderr,
                    )
                    return 2
                stage = "native response validation or storage"
                pin = store(child.stdout, reference, datetime.now(UTC))
            else:
                stage = "native archive selection"
                pin = args.native
                if pin is None:
                    (path,) = private_store.directory(STORE[0]).glob(f"*{STORE[1]}")
                    pin = path.stem
            stage = "native verification and comparison"
            result = compare(
                pin,
                reference,
                datetime.now(UTC),
                after_close=args.action == "compare" and args.after_close,
            )
    except InvalidResponse as exc:
        print(f"BLOCKED during {stage}. {exc.reason.name} row {exc.row}.", file=sys.stderr)
        return 2
    except (
        OSError,
        ValueError,
        ArithmeticError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
        EOFError,
        zlib.error,
        subprocess.SubprocessError,
    ):
        print(f"BLOCKED during {stage}. No automatic retry.", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
