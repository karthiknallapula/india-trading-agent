"""Export local synthetic acceptance evidence from a verified checkout."""

import argparse
import platform
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session

from .events import canonical
from .provenance import capture
from .replay import Session, paired


def export(root, commit=None, published_tree=None):
    source = capture(Path(__file__).resolve().parents[2])
    commit = commit or source.head
    source.require(commit, published_tree=published_tree)
    root.mkdir(parents=True, exist_ok=False)
    feed = FrozenFeed(publish_dataset(root / "input", generate_session()))
    for case in ("base", "lock", "outage"):
        folder = root / case
        run = Session(folder, feed, paired(feed, commit, case=case))
        try:
            report = run.play()
            artifacts = {"report.json": canonical(report)}
            for stream in ("economic", "recovery"):
                artifacts[stream + ".jsonl"] = b"".join(run.j.stores.lines(stream))
            hashes = {}
            for name, data in artifacts.items():
                (folder / name).write_bytes(data)
                hashes[name] = sha256(data).hexdigest()
            audit = dict(
                instance=str(uuid4()),
                source=source.model_dump(),
                commit=commit,
                manifest=feed.digest,
                system=platform.system(),
                python=platform.python_version(),
                spec=run.spec.model_dump(mode="json"),
                experiment=run.spec.experiment,
                hashes=hashes,
            )
            (folder / "audit.json").write_bytes(canonical(audit))
            print(case, report["result"], hashes["economic.jsonl"])
        finally:
            run.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    export(parser.parse_args().root)
