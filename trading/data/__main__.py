"""Offline synthetic data CLI; no external data ingestion or trading."""

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .storage import load_dataset, publish_dataset, query_as_of
from .synthetic import generate_synthetic
from .validation import validate_dataset


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    gen = cmds.add_parser("generate", help="Publish immutable synthetic dataset")
    gen.add_argument("--root", type=Path, default=Path("data"))
    gen.add_argument("--seed", type=int, default=42)
    gen.add_argument("--extended", action="store_true", help="Generate Sprint 2 indicator fixtures")
    inspect = cmds.add_parser("inspect", help="Verify manifest and summarize coverage")
    inspect.add_argument("path", type=Path)
    query = cmds.add_parser("query", help="Query known completed usable candles as of time")
    query.add_argument("path", type=Path)
    query.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    query.add_argument("--instrument")
    args = parser.parse_args()
    if args.command == "generate":
        print(publish_dataset(args.root, generate_synthetic(args.seed, extended=args.extended)))
    elif args.command == "inspect":
        dataset, manifest = load_dataset(args.path)
        print(
            json.dumps(
                {
                    "dataset_id": manifest.dataset_id,
                    "artifact_version": manifest.artifact_version,
                    **asdict(validate_dataset(dataset)),
                },
                default=str,
                indent=2,
            )
        )
    else:
        candles = query_as_of(args.path, args.as_of, args.instrument)
        print(json.dumps([c.model_dump(mode="json") for c in candles], indent=2))


if __name__ == "__main__":
    main()
