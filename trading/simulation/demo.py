"""Generate a fresh, fully synthetic two-store restart example."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from trading.execution.contracts import AuthorizedOrder, CancelRequest

from .clock import Clock
from .journal import Journal
from .run import cancel_id, client_ref, entry_id, h

T = datetime(2026, 1, 6, 3, 55, tzinfo=UTC)
EXPERIMENT = h("restart-demo")
SIGNAL = h("signal", T)
ENTRY = entry_id(EXPERIMENT, SIGNAL)


def at(sec):
    return T + timedelta(seconds=sec)


def open_demo(root, *, clock=None, **opts):
    return Journal(root, EXPERIMENT, h("fixture", 1), clock or Clock(), T, **opts)


def entry(j):
    return AuthorizedOrder(
        intent_id=ENTRY,
        client_ref=client_ref(ENTRY),
        scope="synthetic",
        instrument_id="syn:ALPHA",
        session_id="extended-6",
        owner_epoch=j.epoch,
        purpose="ENTRY",
        side="BUY",
        order_type="LIMIT",
        quantity=10,
        limit=Decimal("100"),
        child_trigger=Decimal("98.95"),
        child_limit=Decimal("98.85"),
        reserve_id=ENTRY,
        policy="scripted",
        expires_at=at(3600),
    )


def cancel(j):
    c = cancel_id(ENTRY, 1)
    return CancelRequest(
        intent_id=c,
        client_ref=client_ref(c),
        scope="synthetic",
        instrument_id="syn:ALPHA",
        session_id="extended-6",
        owner_epoch=j.epoch,
        target_intent=ENTRY,
        reason="fixture",
    )


def state(j):
    r = j.row(ENTRY)
    return dict(
        second=int((j.now - T).total_seconds()),
        engine=r["filled"],
        reserved=r["reserved"],
        venue=j.venue.db.execute("SELECT filled FROM orders WHERE intent=?", (ENTRY,)).fetchone()[
            0
        ],
        position_children=[r[0] for r in j.db.execute("SELECT qty FROM children ORDER BY rowid")],
    )


def run(root):
    for name in ("economic", "recovery"):
        if (root / f"{name}.jsonl").exists():
            raise FileExistsError(root)
    j = open_demo(root, create=True)
    try:
        j.admit(entry(j), SIGNAL)
        j.dispatch(ENTRY)
        j.advance(at(182))
        j.venue.record_fill(j.epoch, ENTRY, at(120), 4, Decimal("99"), 4)
        j.deliver()
        rows = [state(j)]
        j.advance(at(239))
        j.venue.cancel(cancel(j), j.now, last_end=at(240))
        j.advance(at(242))
        j.venue.record_fill(j.epoch, ENTRY, at(180), 2, Decimal("100"), 2, delay_us=30_000_000)
        rows.append(state(j))
        j.advance(at(250))
    finally:
        j.close()
    j = open_demo(root)
    try:
        rows.append(state(j))
        j.advance(at(272))
        j.deliver()
        rows.append(state(j))
        for name in ("economic", "recovery"):
            with (root / f"{name}.jsonl").open("xb") as f:
                f.writelines(j.stores.lines(name))
        return rows
    finally:
        j.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    print(json.dumps(run(parser.parse_args().root), indent=2))
