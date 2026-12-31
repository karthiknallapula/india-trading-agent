"""Private synthetic experiment history. Keep each printed head outside the checkout."""

import argparse
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from trading.simulation import history


def _clock():
    return datetime.now(UTC)


def _commit(repo):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)

    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Expected clean checkout")
    return git("rev-parse", "HEAD").decode().strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status")
    commands.add_parser("verify").add_argument("--head", required=True)
    receipt = commands.add_parser("verify-holdout")
    receipt.add_argument("--opening", required=True)
    receipt.add_argument("--completion", required=True)
    for action in ("run", "abandon"):
        command = commands.add_parser(action)
        command.add_argument("--actor", required=True)
        if action == "run":
            command.add_argument("study", choices=history.PINS)
            group = command.add_mutually_exclusive_group(required=True)
            group.add_argument("--first", action="store_true")
            group.add_argument("--head")
        else:
            command.add_argument("--head", required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    root = repo / "runs" / "syn13"
    try:
        if args.action == "verify-holdout":
            result = history.holdout(repo, opening=args.opening, completion=args.completion)
        else:
            if args.action == "run":
                head = history.attempt(
                    repo,
                    args.study,
                    history.ZERO if args.first else args.head,
                    args.actor,
                    _commit(repo),
                    _clock,
                )
            elif args.action == "abandon":
                head = history.abandon(root, args.head, args.actor, _commit(repo), _clock)
            else:
                head = getattr(args, "head", None)
            result = history.summary(root, head)
            result["checkpoint_checked"] = args.action == "verify"
        print(json.dumps(result, sort_keys=True))
        return int(result.get("last_state") == "REVIEW" or result.get("pending", False))
    except (Exception, KeyboardInterrupt) as exc:
        parser.exit(2, f"Blocked ({type(exc).__name__}). Inspect history with status.\n")


if __name__ == "__main__":
    raise SystemExit(main())
