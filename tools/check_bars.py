"""Compare both paired exports directly with the manifest's Parquet artifacts."""

import argparse
import json
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pyarrow.parquet as pq

INPUTS = {
    "input": (
        "base",
        "lock",
        "outage",
        "restart",
        "delay",
        "rms",
        "fee-b",
        "rms-charge",
        "missing-band",
    ),
    "movement-input": ("movement",),
    "exit-input": ("exit-data",),
}


def read_rows(folder):
    (manifest,) = folder.rglob("manifest.json")
    raw = manifest.read_bytes()
    rows = {}
    for artifact in json.loads(raw)["artifacts"]:
        path = manifest.parent / artifact["relative_path"]
        if path.suffix != ".parquet":
            continue
        if sha256(path.read_bytes()).hexdigest() != artifact["sha256"]:
            raise ValueError(f"input digest mismatch in {path}")
        for row in pq.ParquetFile(path).read().to_pylist():
            if row["session_id"] != "paired-6":
                continue
            key = row["instrument_id"], row["start_at"]
            if key in rows:
                raise ValueError(f"duplicate input bar {key}")
            rows[key] = row
    if not rows:
        raise ValueError(f"missing paired session in {folder}")
    return sha256(raw).hexdigest(), rows


def compare(folder, manifest, rows):
    if json.loads((folder / "audit.json").read_bytes())["manifest"] != manifest:
        raise ValueError(f"wrong input for {folder}")
    remaining = rows.copy()
    for bar in json.loads((folder / "bars.json").read_bytes()):
        key = bar["instrument"], datetime.fromisoformat(bar["start"])
        row = remaining.pop(key, None)
        if not (
            row
            and all(Decimal(bar[k]) == row[k] for k in ("open", "high", "low", "close"))
            and all(type(bar[k]) is int and bar[k] == row[k] for k in ("revision", "volume"))
            and all(datetime.fromisoformat(bar[k]) == row[k + "_at"] for k in ("end", "available"))
            and bar["quality"] == row["quality_flags"]
            and bar["complete"] is row["is_complete"]
        ):
            raise ValueError(f"bars differ from input in {folder} at {key}")
    if remaining:
        raise ValueError(f"missing exported bars in {folder}")


def verify(root):
    count = 0
    for name, cases in INPUTS.items():
        manifest, rows = read_rows(root / name)
        for case in cases:
            compare(root / case, manifest, rows)
            count += len(rows)
    print(f"{root}: {count} candles matched Parquet")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs=2, type=Path)
    for root in parser.parse_args().roots:
        verify(root)
