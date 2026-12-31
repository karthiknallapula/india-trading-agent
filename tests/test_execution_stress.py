"""SYN-11. Exercise scarce liquidity while real synthetic orders are due."""

from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from trading.data.storage import FrozenFeed, publish_dataset
from trading.data.synthetic import generate_session
from trading.simulation.events import Fill, Slot, parse_line
from trading.simulation.multisession import _reconcile
from trading.simulation.replay import Session, paired

MINUTE = timedelta(minutes=1)
POSITIONS = {"syn:ALPHA": -4, "syn:BETA": 4}


def _fixture(block_exit):
    data = generate_session()
    start = data.sessions[-1].open_at

    def adjust(candle):
        if candle.start_at == start + 4 * MINUTE:
            # The paired market permits 10% participation, or two shares here.
            return candle.model_copy(update={"volume": 20})
        if block_exit and candle.start_at == start + 15 * MINUTE:
            return candle.model_copy(update={"volume": 0})
        return candle

    return replace(data, candles=tuple(map(adjust, data.candles)))


@pytest.mark.parametrize("block_exit", [False, True], ids=["liquid-exit", "blocked-exit"])
def test_partial_entries_and_deadline_recovery(tmp_path, block_exit):
    feed = FrozenFeed(publish_dataset(tmp_path / "data", _fixture(block_exit)))
    scenario = paired(feed, "d" * 40)
    with closing(Session(tmp_path / "ledger", feed, scenario)) as replay:
        start = replay.session.open_at
        journal = replay.j
        first_exit = start + 15 * MINUTE
        replay.play(until=replay.clock.cutoff(start + 5 * MINUTE))
        for symbol, quantity in POSITIONS.items():
            assert journal.position(symbol) == quantity // 2

        # Inspect the working order before the venue sees the exit bar.
        replay.play(until=first_exit + MINUTE)
        for symbol, quantity in POSITIONS.items():
            assert journal.position(symbol) == quantity
            assert journal.state_for(symbol)["reason"] == "DEADLINE"
            due = [o for t, _, o in journal.venue.due(symbol) if t == first_exit]
            assert len(due) == 1
            assert due[0].purpose == "REDUCE" and due[0].quantity == 4

        replay.play(until=replay.clock.cutoff(first_exit + MINUTE))
        for symbol, quantity in POSITIONS.items():
            assert journal.position(symbol) == (quantity if block_exit else 0)

        report = replay.play()
        stream = b"".join(journal.stores.lines())
        metrics = _reconcile(report, stream, scenario.policy, replay.session)
        assert metrics["episodes"] == 2 and metrics["fills"] == 6
        assert metrics["gross"] == 0
        assert metrics["fees"] == -metrics["net"] == Decimal("23.96")
        assert report["balance"]["cash"] == Decimal("9976.04")
        assert not report["open"]
        events = list(map(parse_line, stream.splitlines(keepends=True)))
        assert not events[-1].payload.missed_exits
        for symbol, quantity in POSITIONS.items():
            assert journal.position(symbol) == 0
            records = [e for e in events if e.instrument == symbol]
            fills = [e for e in records if isinstance(e.payload, Fill)]
            assert fills[0].order == fills[1].order != fills[2].order
            assert [(e.payload.quantity, e.payload.cumulative) for e in fills] == [
                (quantity // 2, 2),
                (quantity // 2, 4),
                (-quantity, 4),
            ]
            slots = {
                (e.payload.start - start) // MINUTE: (e.payload.quality, e.payload.used)
                for e in records
                if isinstance(e.payload, Slot)
            }
            assert slots[15] == (("ZERO_VOLUME", 0) if block_exit else ("VALID", 4))
            assert {i: n for i, (_, n) in slots.items() if n} == {
                4: 2,
                5: 2,
                (17 if block_exit else 15): 4,
            }
