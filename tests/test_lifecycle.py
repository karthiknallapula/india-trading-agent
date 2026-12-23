"""R12: point-in-time identity, raw split prices and delisting coverage."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from trading.data.storage import FrozenFeed, publish_dataset, query_as_of
from trading.data.synthetic import generate_lifecycle
from trading.data.validation import instruments_as_of, validate_dataset
from trading.domain.reference import InstrumentStatus
from trading.research.aggregation import aggregate_as_of
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec
from trading.simulation.replay import paired

A, B, C = "syn:ALPHA", "syn:BETA", "syn:GAMMA"
CONFIG = ScanConfig(
    version="screen-v1",
    capacity=3,
    min_volume=1,
    min_turnover=Decimal(0),
    min_range_fraction=Decimal(0),
    specs=(FeatureSpec(minutes=1, name="sma", period=3),),
)


@pytest.fixture(scope="module")
def feed(tmp_path_factory):
    return FrozenFeed(publish_dataset(tmp_path_factory.mktemp("life"), generate_lifecycle()))


def screen(feed, day, held=()):
    session = feed.dataset.sessions[day - 5]
    return scan(
        feed,
        session.session_id,
        session.open_at + timedelta(minutes=4, seconds=2),
        CONFIG,
        held=held,
    )


def test_announcement_and_effective_boundaries(feed):
    d = feed.dataset
    assert d == generate_lifecycle()
    report = validate_dataset(d)
    assert report.expected_slots == report.observed_slots == 64 and not report.missing
    rename, split = (s.open_at for s in d.sessions[1:3])
    us = timedelta(microseconds=1)

    def at(t, known):
        return instruments_as_of(reversed(d.instruments), t, known)

    assert at(rename, rename - timedelta(hours=1) - us)[A].symbol == "SYNALPHA"
    assert at(rename - us, rename)[A].symbol == "SYNALPHA"
    assert at(rename, rename)[A].symbol == "SYNGROW"
    old, new = at(split - us, split), at(split, split)
    assert old[A].split_factor is None and new[A].split_factor == 2
    assert C not in old and old[B].status == InstrumentStatus.ACTIVE
    assert new[B].status == InstrumentStatus.INACTIVE
    assert old[B].symbol == new[C].symbol and old[B].instrument_id != new[C].instrument_id


def test_no_survivor_filter_or_future_leak(feed, tmp_path):
    d = feed.dataset
    prefix = replace(
        d,
        instruments=d.instruments[:3],
        eligibility=d.eligibility[:2],
        sessions=d.sessions[:2],
        candles=tuple(c for c in d.candles if c.context.session_id in ("life-5", "life-6")),
    )
    early = FrozenFeed(publish_dataset(tmp_path, prefix))
    before, full = screen(early, 6), screen(feed, 6)
    assert before.manifest_hash != full.manifest_hash
    assert before.screen_key == full.screen_key
    assert before.watchlist == full.watchlist == (A, B)
    assert [r.instrument_id for r in full.rows] == [A, B]
    for a, b in zip(before.rows, full.rows, strict=True):
        assert a.snapshot.snapshot_key == b.snapshot.snapshot_key
        assert a.candidates == b.candidates and b.candidates
    assert full.rows[0].metrics.turnover == sum(
        c.volume * 200
        for c in d.candles
        if c.instrument_id == A and c.context.session_id == "life-5"
    )


def test_split_and_reused_symbol(feed):
    transition = screen(feed, 7)
    assert transition.watchlist == ()
    a, b, c = transition.rows
    assert "SPLIT_BOUNDARY" in a.reasons and not a.directions
    assert "INSTRUMENT_UNAVAILABLE" in b.reasons
    assert "PRIOR_GAP" in c.reasons and c.metrics is None
    held = screen(feed, 7, (A, B))
    assert held.watchlist == (A, B)
    assert all(r.monitor_only and not r.candidates for r in held.rows[:2])
    next_day = screen(feed, 8)
    assert next_day.watchlist == (A, C)
    assert next_day.rows[0].snapshot.features[0].value == 100
    assert next_day.rows[2].snapshot.features[0].value == 35
    for row, price in ((next_day.rows[0], 100), (next_day.rows[2], 35)):
        assert row.metrics.turnover == price * row.metrics.volume
    with pytest.raises(ValueError, match="paired session"):
        paired(feed, "a" * 40)


def test_raw_series_and_delisting(feed):
    end = feed.dataset.sessions[-1].close_at + timedelta(minutes=1)
    assert [c.close for c in query_as_of(feed, end, A)] == [200] * 16 + [100] * 16
    assert [c.close for c in query_as_of(feed, end, B)] == [80] * 16
    assert [c.close for c in query_as_of(feed, end, C)] == [35] * 16
    assert len(aggregate_as_of(feed, B, "life-6", end, (1,))[1]) == 8
    for key, sid in ((B, "life-7"), (C, "life-6")):
        with pytest.raises(ValueError, match="unavailable instrument"):
            aggregate_as_of(feed, key, sid, end, (1,))


def test_reject_ambiguous_history():
    d = generate_lifecycle()
    a, b, rename, split, retired, new = d.instruments
    for extra, reason in (
        (rename, "Duplicate"),
        (new.model_copy(update={"instrument_id": "syn:OTHER"}), "Ambiguous active symbol"),
        (b.model_copy(update={"effective_from": d.sessions[-1].open_at}), "Delisted"),
        (
            a.model_copy(update={"effective_from": d.sessions[-1].open_at + timedelta(seconds=1)}),
            "open-aligned",
        ),
    ):
        with pytest.raises(ValueError, match=reason):
            validate_dataset(replace(d, instruments=(*d.instruments, extra)))
    invalid = d.candles[-1].model_copy(update={"instrument_id": retired.instrument_id})
    with pytest.raises(ValueError, match="outside aligned"):
        validate_dataset(replace(d, candles=(*d.candles[:-1], invalid)))


def test_new_listing_waits_for_open_eligibility(tmp_path):
    d = generate_lifecycle()
    # The only publication for GAMMA arrives just after its second open.
    fact = d.eligibility[-1].model_copy(
        update={"available_at": d.sessions[-1].open_at + timedelta(seconds=1)}
    )
    delayed = replace(d, eligibility=(*d.eligibility[:-1], fact))
    report = screen(FrozenFeed(publish_dataset(tmp_path, delayed)), 8)
    assert report.watchlist == (A,)
    assert "LONG_NOT_ELIGIBLE" in report.rows[2].reasons


def test_release_boundary_after_rename(feed):
    session = feed.dataset.sessions[1]
    at = session.open_at + timedelta(minutes=4)
    early = scan(feed, session.session_id, at, CONFIG)
    assert all("INPUT_GAP" in row.reasons and not row.candidates for row in early.rows)
    assert all(row.candidates for row in screen(feed, 6).rows)
