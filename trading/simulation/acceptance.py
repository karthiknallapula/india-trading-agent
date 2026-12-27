"""Export local synthetic acceptance evidence from a verified checkout."""

import argparse
import platform
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.research.identity import logical_payload

from .events import canonical
from .provenance import capture
from .replay import Session, paired
from .report import session_bars

CASES = (
    "base",
    "lock",
    "outage",
    "movement",
    "restart",
    "delay",
    "rms",
    "fee-b",
    "exit-data",
    "rms-charge",
    "missing-band",
)


def movement_dataset():
    """Gap both instruments after entry, before the mandatory exit."""
    data = generate_session()
    gap = data.sessions[-1].open_at + timedelta(minutes=11)
    rows = []
    for c in data.candles:
        if c.start_at >= gap:
            price = Decimal(101 if c.instrument_id == "syn:ALPHA" else 152)
            c = c.model_copy(
                update=dict(
                    open=price,
                    high=price + Decimal("0.10"),
                    low=price - Decimal("0.10"),
                    close=price,
                )
            )
        rows.append(c)
    return replace(data, candles=tuple(rows))


def exit_dataset():
    """Remove the first BETA deadline minute during an ALPHA outage run."""
    data = generate_session()
    start = data.sessions[-1].open_at + timedelta(minutes=15)
    return replace(
        data,
        candles=tuple(
            c for c in data.candles if (c.instrument_id, c.start_at) != ("syn:BETA", start)
        ),
    )


def _export_case(folder, feed, source, commit):
    case = folder.name
    if case not in CASES:
        raise ValueError("Unknown acceptance script")
    scenario = paired(
        feed,
        commit,
        case={"exit-data": "outage", "missing-band": "lock"}.get(
            case, case if case in ("lock", "outage") else "base"
        ),
        rms_charge=Decimal("7.25") if case == "rms-charge" else None,
        fees="B" if case == "fee-b" else "A",
    )
    if case == "missing-band":
        market = scenario.market
        until = market.session.close_at - timedelta(minutes=1)
        bands = tuple(
            b.model_copy(update={"until": until}) if b.buy_locked else b for b in market.bands
        )
        scenario = replace(scenario, market=market.model_copy(update={"bands": bands}))
    if case == "delay":
        limits = scenario.limits.model_copy(update={"working_delay_us": 5_000_000})
        scenario = replace(scenario, limits=limits)
        scenario = replace(
            scenario, run=scenario.run.model_copy(update={"risk_profile": scenario.profiles()[0]})
        )
    if case == "restart":
        with closing(Session(folder, feed, scenario)) as first:
            first.play(until=first.session.open_at + timedelta(seconds=182))
    with closing(Session(folder, feed, scenario, resume=case == "restart")) as run:
        if case in ("rms", "rms-charge"):
            run.play(until=run.session.open_at + timedelta(seconds=362))
            run.j.intervene("syn:ALPHA", Decimal(101))
        report = run.play()
        artifacts = {"report.json": canonical(report), "bars.json": session_bars(run)}
        for stream in ("economic", "recovery"):
            artifacts[stream + ".jsonl"] = b"".join(run.j.stores.lines(stream))
        hashes = {}
        for name, data in artifacts.items():
            (folder / name).write_bytes(data)
            hashes[name] = sha256(data).hexdigest()
        audit = dict(
            instance=str(uuid4()),
            script=case,
            stress_fraction=scenario.stress_fraction,
            source=source.model_dump(),
            commit=commit,
            manifest=feed.digest,
            session_payload=logical_payload(
                "sim-v2.session",
                feed.digest,
                run.spec,
                scenario.market,
                scenario.policy,
                scenario.limits,
            ),
            system=platform.system(),
            python=platform.python_version(),
            spec=run.spec.model_dump(mode="json"),
            experiment=run.spec.experiment,
            hashes=hashes,
        )
        (folder / "audit.json").write_bytes(canonical(audit))
        print(case, report["result"], hashes["economic.jsonl"])
        return report


def export(root, commit=None, published_tree=None):
    source = capture(Path(__file__).resolve().parents[2])
    commit = commit or source.head
    source.require(commit, published_tree=published_tree)
    root.mkdir(parents=True, exist_ok=False)
    feed = FrozenFeed(publish_dataset(root / "input", generate_session()))
    moved = FrozenFeed(publish_dataset(root / "movement-input", movement_dataset()))
    missing = FrozenFeed(publish_dataset(root / "exit-input", exit_dataset()))
    for case in CASES:
        _export_case(
            root / case, {"movement": moved, "exit-data": missing}.get(case, feed), source, commit
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    export(parser.parse_args().root)
