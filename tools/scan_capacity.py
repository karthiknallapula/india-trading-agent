"""M2.5.15 offline scanner benchmark."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from trading.simulation.scan_load import benchmark


def main():
    stages = []
    for size in (50, 500, 2048):
        with TemporaryDirectory() as folder:
            stages.append(benchmark(Path(folder), size, cycles=34))
    print(json.dumps(dict(schema_version=1, synthetic_only=True, stages=stages), sort_keys=True))


if __name__ == "__main__":
    main()
