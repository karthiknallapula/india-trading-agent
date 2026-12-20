"""Synthetic-only contract tests: nothing here can connect to a broker."""

import unittest
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

from pydantic import ValidationError

from trading.domain import (
    Candle,
    DatasetArtifact,
    DatasetManifest,
    Direction,
    Eligibility,
    EligibilitySnapshot,
    EventKind,
    Instrument,
    InstrumentStatus,
    MarketEvent,
    MarketSession,
    Provenance,
    QualityFlag,
    ReplayContext,
    RightsStatus,
    SegmentKind,
    SessionKind,
    SessionSegment,
    SourceKind,
    SourceRecord,
    VolumeSemantics,
)

START = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
END = START + timedelta(minutes=1)
LATER = END + timedelta(seconds=5)
HASH = "a" * 64
SYNTH = Provenance(
    source_id="synthetic-test",
    source_kind=SourceKind.SYNTHETIC,
    artifact_id="synthetic-input",
    sha256=HASH,
)
CTX = ReplayContext(
    scope_id="synthetic:test",
    run_id="run-1",
    session_id="session-1",
    trace_id="trace-1",
    recorded_at=LATER,
)


def instrument(**changes):
    fields = dict(
        instrument_id="syn:ABC",
        symbol="SYNABC",
        series="EQ",
        tick_size=Decimal("0.05"),
        lot_size=1,
        status=InstrumentStatus.ACTIVE,
        effective_from=START,
        available_at=START,
        provenance=SYNTH,
    )
    return Instrument(**(fields | changes))


def eligibility(**changes):
    fields = dict(
        instrument_id="syn:ABC",
        long=Eligibility.ELIGIBLE,
        short=Eligibility.ELIGIBLE,
        short_research_screen=Eligibility.ELIGIBLE,
        reason="Synthetic fixture",
        effective_from=START,
        effective_to=LATER,
        available_at=END,
        provenance=SYNTH,
    )
    return EligibilitySnapshot(**(fields | changes))


def candle(**changes):
    fields = dict(
        context=CTX,
        instrument_id="syn:ABC",
        interval_sec=60,
        start_at=START,
        end_at=END,
        available_at=END,
        open=Decimal("100.10"),
        high=Decimal("101.30"),
        low=Decimal("99.75"),
        close=Decimal("100.50"),
        volume=200,
        provenance=SYNTH,
        is_complete=True,
    )
    return Candle(**(fields | changes))


def market_event(**changes):
    fields = dict(
        context=CTX,
        instrument_id="syn:ABC",
        kind=EventKind.QUOTE,
        provenance=SYNTH,
        exchange_time=START,
        received_at=START,
        available_at=END,
        bid=Decimal("100.00"),
        ask=Decimal("100.05"),
    )
    return MarketEvent(**(fields | changes))


def session(**changes):
    seg = SessionSegment(kind=SegmentKind.CONTINUOUS, open_at=START, close_at=END)
    fields = dict(
        session_id="session-1",
        trade_date=date(2026, 1, 5),
        kind=SessionKind.REGULAR,
        available_at=START - timedelta(days=1),
        provenance=SYNTH,
        open_at=START,
        close_at=END,
        segments=(seg,),
    )
    return MarketSession(**(fields | changes))


def manifest(**changes):
    source = SourceRecord(
        source_id="generated",
        kind=SourceKind.SYNTHETIC,
        retrieved_at=START,
        source_sha256=HASH,
        generator_id="fixture",
        generator_version="v1",
        seed=0,
        rights_status=RightsStatus.PERMITTED,
        terms_reference="Generated for this test",
    )
    artifact = DatasetArtifact(
        artifact_id="partition-1",
        revision=0,
        relative_path="fixture/part-0.parquet",
        sha256=HASH,
        row_count=2,
    )
    fields = dict(
        dataset_id="fixture",
        artifact_version="v1",
        sources=(source,),
        artifacts=(artifact,),
        coverage_start=START,
        coverage_end=END,
        coverage_note="Synthetic",
        available_at_convention="Completed bar + delay",
        interval_sec=60,
        total_rows=2,
    )
    return DatasetManifest(**(fields | changes))


class ReferenceTests(unittest.TestCase):
    def test_nse_cash_only(self):
        self.assertEqual(instrument().exchange, "NSE")
        with self.assertRaises(ValidationError):
            instrument(segment="FNO")

    def test_synthetic_identity(self):
        with self.assertRaises(ValidationError):
            instrument(instrument_id="actual:ABC")
        with self.assertRaises(ValidationError):
            instrument(isin="INE000000001")

    def test_reject_bad_effective_window(self):
        with self.assertRaises(ValidationError):
            instrument(effective_to=START)

    def test_timezone_normalized(self):
        local_time = START.astimezone(timezone(timedelta(hours=5, minutes=30)))
        self.assertEqual(instrument(effective_from=local_time).effective_from.tzinfo, UTC)
        with self.assertRaises(ValidationError):
            instrument(effective_from=START.replace(tzinfo=None))

    def test_fail_closed_eligibility_before_availability(self):
        value = eligibility()
        self.assertFalse(value.permits_research(Direction.LONG, START, START))
        self.assertTrue(value.permits_research(Direction.LONG, START, END))
        self.assertFalse(value.permits_research(Direction.LONG, LATER, LATER))

    def test_unknown_short_screen_blocks(self):
        self.assertFalse(
            eligibility(short_research_screen=Eligibility.UNKNOWN).permits_research(
                Direction.SHORT, END, END
            )
        )

    def test_eligibility_provenance_matches_identity(self):
        with self.assertRaises(ValidationError):
            eligibility(instrument_id="actual:ABC")

    def test_unknown_long_status_blocks(self):
        self.assertFalse(
            eligibility(long=Eligibility.UNKNOWN).permits_research(Direction.LONG, END, END)
        )

    def test_special_session_uses_explicit_calendar(self):
        self.assertEqual(session(kind=SessionKind.SPECIAL).trade_date, date(2026, 1, 5))

    def test_calendar_rejects_overlapping_segments(self):
        a = SessionSegment(kind=SegmentKind.CONTINUOUS, open_at=START, close_at=END)
        b = SessionSegment(
            kind=SegmentKind.CONTINUOUS, open_at=START + timedelta(seconds=1), close_at=LATER
        )
        with self.assertRaises(ValidationError):
            session(segments=(a, b), close_at=LATER)

    def test_calendar_rejects_wrong_ist_trade_date(self):
        with self.assertRaises(ValidationError):
            session(trade_date=date(2026, 1, 4))

    def test_unknown_and_nontrading_are_distinct(self):
        for kind in (SessionKind.UNKNOWN, SessionKind.NON_TRADING):
            with self.subTest(kind=kind):
                empty = session(kind=kind, open_at=None, close_at=None, segments=())
                self.assertEqual(empty.kind, kind)
                with self.assertRaises(ValidationError):
                    session(kind=kind)


class MarketTests(unittest.TestCase):
    def test_decimal_and_json_roundtrip(self):
        original = candle()
        self.assertEqual(original.open, Decimal("100.10"))
        self.assertEqual(Candle.model_validate_json(original.model_dump_json()), original)
        self.assertIn('"100.10"', original.model_dump_json())

    def test_reject_float_and_nonfinite_money(self):
        for invalid in (100.10, 100, True, "NaN", Decimal("Infinity"), "-1", "0"):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                candle(open=invalid)

    def test_reject_invalid_ohlc(self):
        with self.assertRaises(ValidationError):
            candle(high=Decimal("100.00"))

    def test_reject_bad_volume(self):
        for invalid in (-1, 1.5, "2", True):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                candle(volume=invalid)

    def test_reject_invalid_bar_duration(self):
        with self.assertRaises(ValidationError):
            candle(interval_sec=120)

    def test_completed_bar_cannot_be_known_early(self):
        with self.assertRaises(ValidationError):
            candle(available_at=START)

    def test_unavailable_or_incomplete_bar_hidden(self):
        value = candle(available_at=LATER)
        self.assertFalse(value.visible_as_of(END))
        self.assertTrue(value.visible_as_of(LATER))
        self.assertFalse(candle(is_complete=False, available_at=START).visible_as_of(LATER))

    def test_late_correction_cannot_be_seen_early(self):
        value = candle(
            revision=1,
            available_at=LATER,
            quality_flags=(QualityFlag.CORRECTED,),
        )
        self.assertFalse(value.visible_as_of(END))
        self.assertTrue(value.visible_as_of(LATER))
        self.assertEqual(candle().revision, 0)

    def test_invalid_naive_decision(self):
        with self.assertRaises(ValueError):
            candle().visible_as_of(END.replace(tzinfo=None))

    def test_model_frozen_and_extra_fields_forbidden(self):
        value = candle()
        with self.assertRaises(ValidationError):
            value.volume = 1
        with self.assertRaises(ValidationError):
            candle(secret="not allowed")

    def test_replay_context_rejects_live_mode_unsynthetic_scope(self):
        for changes in ({"mode": "LIVE"}, {"scope_id": "actual-account"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ReplayContext.model_validate(CTX.model_dump() | changes)

    def test_reject_real_intraday_data(self):
        real = Provenance(
            source_id="public-reference",
            source_kind=SourceKind.PUBLIC_REFERENCE,
            artifact_id="source",
            sha256=HASH,
        )
        with self.assertRaises(ValidationError):
            candle(provenance=real)
        with self.assertRaises(ValidationError):
            market_event(provenance=real)

    def test_nullable_exchange_time_preserved(self):
        value = market_event(exchange_time=None)
        self.assertIsNone(value.exchange_time)
        self.assertEqual(value.volume_semantics, VolumeSemantics.UNKNOWN)

    def test_reject_out_of_order_event_times(self):
        with self.assertRaises(ValidationError):
            market_event(exchange_time=LATER)
        with self.assertRaises(ValidationError):
            market_event(received_at=LATER)

    def test_quote_bid_ask_order(self):
        with self.assertRaises(ValidationError):
            market_event(bid=Decimal("101"))

    def test_trade_requires_last_price(self):
        with self.assertRaises(ValidationError):
            market_event(kind=EventKind.TRADE, last=None)

    def test_volume_semantics_require_volume(self):
        with self.assertRaises(ValidationError):
            market_event(volume_semantics=VolumeSemantics.CUMULATIVE)


class ManifestTests(unittest.TestCase):
    def test_synthetic_manifest_json_roundtrip(self):
        value = manifest()
        self.assertTrue(value.rights_permit_use)
        self.assertEqual(DatasetManifest.model_validate_json(value.model_dump_json()), value)

    def test_unapproved_rights_fail_closed(self):
        source = manifest().sources[0]
        unknown = SourceRecord.model_validate(
            source.model_dump() | {"rights_status": RightsStatus.UNCLEAR}
        )
        self.assertFalse(manifest(sources=(unknown,)).rights_permit_use)

    def test_seed_is_required(self):
        source = manifest().sources[0]
        with self.assertRaises(ValidationError):
            SourceRecord.model_validate(source.model_dump() | {"seed": None})

    def test_reject_duplicate_source_artifact(self):
        value = manifest()
        with self.assertRaises(ValidationError):
            manifest(sources=value.sources * 2)
        with self.assertRaises(ValidationError):
            manifest(artifacts=value.artifacts * 2, total_rows=4)

    def test_row_counts_reconcile(self):
        with self.assertRaises(ValidationError):
            manifest(total_rows=10)

    def test_reject_bad_paths_and_hash(self):
        value = manifest().artifacts[0]
        for path in ("../bad", "/abs", "C:evil", "data\\bad", "data//bad", "data/./bad"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                DatasetArtifact.model_validate(value.model_dump() | {"relative_path": path})
        with self.assertRaises(ValidationError):
            DatasetArtifact.model_validate(value.model_dump() | {"sha256": "not-a-hash"})

    def test_public_reference_requires_source_url(self):
        source = manifest().sources[0]
        data = source.model_dump() | {
            "kind": SourceKind.PUBLIC_REFERENCE,
            "generator_id": None,
            "generator_version": None,
            "seed": None,
        }
        for url in (None, "http://example.com/a", "https://u:p@example.com/a"):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                SourceRecord.model_validate(data | {"source_url": url})


if __name__ == "__main__":
    unittest.main()
