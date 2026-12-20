"""Synthetic data pipeline tests, including real Parquet/DuckDB integration."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading.data.storage import (
    CANDLE_SCHEMA,
    exact_price,
    load_dataset,
    publish_dataset,
    query_as_of,
)
from trading.data.synthetic import generate_synthetic
from trading.data.validation import candle_key, select_as_of, validate_dataset
from trading.domain import Candle, QualityFlag, RightsStatus

END = datetime(2026, 1, 9, tzinfo=UTC)


def _rebuild(candle: Candle, **changes) -> Candle:
    return Candle.model_validate(candle.model_dump() | changes)


def _regular_row(dataset, instrument, minute, revision=0):
    start = datetime(2026, 1, 5, 3, 45, tzinfo=UTC) + timedelta(minutes=minute)
    return next(
        candle
        for candle in dataset.candles
        if candle.instrument_id == instrument
        and candle.start_at == start
        and candle.revision == revision
    )


@pytest.fixture
def published(tmp_path):
    dataset = generate_synthetic(42)
    return dataset, publish_dataset(tmp_path, dataset)


def test_deterministic_fixture_and_coverage():
    left = generate_synthetic()
    assert left == generate_synthetic()
    assert left != generate_synthetic(43)
    coverage = validate_dataset(left)
    assert coverage.expected_slots == 26
    assert coverage.observed_slots == 25
    assert coverage.candle_rows == 27
    assert len(coverage.missing) == len(coverage.incomplete) == len(coverage.suspect) == 1
    assert len(select_as_of(left.candles, END)) == 23


@given(seed=st.integers(min_value=0, max_value=2**32 - 1))
@settings(max_examples=16, deadline=None)
def test_generated_prices_and_coverage_across_seeds(seed):
    dataset = generate_synthetic(seed)
    assert dataset == generate_synthetic(seed)
    assert validate_dataset(dataset).candle_rows == 27
    for candle in dataset.candles:
        assert all(
            price % Decimal("0.05") == 0
            for price in (
                candle.open,
                candle.high,
                candle.low,
                candle.close,
            )
        )


@pytest.mark.parametrize("seed", [-1, True, 2**32, 1.2])
def test_invalid_seed(seed):
    with pytest.raises(ValueError):
        generate_synthetic(seed)


def test_fail_closed_source_hash_and_rights():
    dataset = generate_synthetic()
    with pytest.raises(ValueError):
        validate_dataset(replace(dataset, source_spec=b"tampered"))
    source = type(dataset.source).model_validate(
        dataset.source.model_dump() | {"rights_status": RightsStatus.UNCLEAR}
    )
    with pytest.raises(ValueError):
        validate_dataset(replace(dataset, source=source))


def test_reject_duplicate_and_revision_gap():
    d = generate_synthetic()
    with pytest.raises(ValueError):
        validate_dataset(replace(d, candles=d.candles + (d.candles[0],)))
    bad = _regular_row(d, "syn:ALPHA", 4, 1)
    changed = tuple(_rebuild(c, revision=3) if c == bad else c for c in d.candles)
    with pytest.raises(ValueError, match="revisions"):
        validate_dataset(replace(d, candles=changed))


def test_reject_misaligned_or_unknown_candle():
    d = generate_synthetic()
    first = d.candles[0]
    bad = _rebuild(first, instrument_id="syn:UNKNOWN")
    with pytest.raises(ValueError, match="calendar"):
        validate_dataset(replace(d, candles=(bad,) + d.candles[1:]))


def test_reject_duplicate_reference_and_off_tick():
    d = generate_synthetic()
    with pytest.raises(ValueError, match="Duplicate"):
        validate_dataset(replace(d, instruments=d.instruments + (d.instruments[0],)))
    first = d.candles[0]
    bad = _rebuild(first, high=first.high + Decimal("0.01"))
    with pytest.raises(ValueError, match="tick"):
        validate_dataset(replace(d, candles=(bad,) + d.candles[1:]))


def test_late_and_corrected_candle_as_of():
    d = generate_synthetic()
    late = _regular_row(d, "syn:ALPHA", 1)
    assert late not in select_as_of(d.candles, late.end_at + timedelta(seconds=1))
    assert late in select_as_of(d.candles, late.available_at)
    first = _regular_row(d, "syn:ALPHA", 4)
    revised = _regular_row(d, "syn:ALPHA", 4, 1)
    assert first in select_as_of(d.candles, first.available_at)
    assert revised not in select_as_of(d.candles, revised.available_at - timedelta(microseconds=1))
    assert revised in select_as_of(d.candles, revised.available_at)
    assert first not in select_as_of(d.candles, revised.available_at)


def test_bad_correction_never_resurrects_old_row():
    d = generate_synthetic()
    original = _regular_row(d, "syn:BETA", 5)
    invalidation = _regular_row(d, "syn:BETA", 5, 1)
    assert QualityFlag.SUSPECT in invalidation.quality_flags
    assert original in select_as_of(d.candles, original.available_at)
    assert not any(
        candle_key(c) == candle_key(original)
        for c in select_as_of(
            d.candles,
            invalidation.available_at,
        )
    )


def test_storage_roundtrip_and_manifest_counts(published):
    dataset, path = published
    restored, manifest = load_dataset(path)
    assert restored.source == dataset.source
    assert restored.instruments == dataset.instruments
    assert restored.eligibility == dataset.eligibility
    assert restored.sessions == dataset.sessions
    assert set(restored.candles) == set(dataset.candles)
    assert manifest.total_rows == 36
    assert manifest.rights_permit_use
    parquets = sorted(path.glob("normalized/**/*.parquet"))
    assert len(parquets) == 2
    assert all(pq.ParquetFile(p).schema_arrow.equals(CANDLE_SCHEMA) for p in parquets)


def test_same_seed_reproduces_binary_artifacts(tmp_path):
    dataset = generate_synthetic(42)
    left = publish_dataset(tmp_path / "a", dataset)
    right = publish_dataset(tmp_path / "b", dataset)
    assert (left / "manifest.json").read_bytes() == (right / "manifest.json").read_bytes()
    for file in left.rglob("*"):
        if file.is_file():
            assert file.read_bytes() == (right / file.relative_to(left)).read_bytes()


def test_immutable_existing_version(published, tmp_path):
    dataset, path = published
    old_manifest = (path / "manifest.json").read_bytes()
    with pytest.raises(FileExistsError):
        publish_dataset(tmp_path, dataset)
    assert old_manifest == (path / "manifest.json").read_bytes()


def test_query_matches_pure_oracle_at_all_critical_boundaries(published):
    dataset, path = published
    cutoffs = [datetime(2026, 1, 5, 3, 45, tzinfo=UTC), END]
    for instrument, index, rev in (("syn:ALPHA", 1, 0), ("syn:ALPHA", 4, 1), ("syn:BETA", 5, 1)):
        candle = _regular_row(dataset, instrument, index, rev)
        cutoffs.extend([candle.available_at - timedelta(microseconds=1), candle.available_at])
    for cutoff in cutoffs:
        assert query_as_of(path, cutoff) == select_as_of(dataset.candles, cutoff)
        assert query_as_of(path, cutoff, "syn:ALPHA") == select_as_of(
            dataset.candles,
            cutoff,
            "syn:ALPHA",
        )


def test_parameterized_start_and_instrument(published):
    dataset, path = published
    start = datetime(2026, 1, 6, 4, 30, tzinfo=UTC)
    assert query_as_of(path, END, "syn:BETA", start_at=start) == tuple(
        c for c in select_as_of(dataset.candles, END, "syn:BETA") if c.start_at >= start
    )
    assert query_as_of(path, END, "' OR 1=1 --") == ()
    with pytest.raises(ValueError, match="aware"):
        query_as_of(path, END.replace(tzinfo=None))


def test_corrupt_artifact_rejected(published):
    _, path = published
    file = next(path.glob("normalized/**/*.parquet"))
    file.write_bytes(file.read_bytes() + b"tamper")
    with pytest.raises(ValueError, match="hash"):
        load_dataset(path)
    with pytest.raises(ValueError, match="hash"):
        query_as_of(path, END)


def test_manifest_row_count_tamper_rejected(published):
    _, path = published
    file = path / "manifest.json"
    content = json.loads(file.read_bytes())
    partition = next(a for a in content["artifacts"] if a["artifact_id"].startswith("candles-"))
    partition["row_count"] += 1
    content["total_rows"] += 1
    file.write_text(json.dumps(content))
    with pytest.raises(ValueError, match="row count"):
        load_dataset(path)


def test_failed_validation_leaves_no_published_version(tmp_path):
    d = generate_synthetic()
    with pytest.raises(ValueError):
        publish_dataset(tmp_path, replace(d, candles=d.candles + (d.candles[0],)))
    assert not any(tmp_path.rglob("manifest.json"))


def test_exact_storage_price():
    assert exact_price(Decimal("42.05")) == Decimal("42.0500")
    for invalid in (Decimal("42.00001"), Decimal("100000000000000"), Decimal("0")):
        with pytest.raises(ValueError):
            exact_price(invalid)


def test_missing_manifest_and_artifact_fail_closed(published):
    _, path = published
    (path / "raw/generator.json").unlink()
    with pytest.raises(ValueError, match="missing"):
        load_dataset(path)
    (path / "manifest.json").unlink()
    with pytest.raises(ValueError, match="missing"):
        load_dataset(path)


def test_symlink_artifact_rejected(published, tmp_path):
    _, path = published
    source = path / "raw/generator.json"
    other = tmp_path / "external.json"
    other.write_bytes(source.read_bytes())
    source.unlink()
    try:
        source.symlink_to(other)
    except OSError:
        pytest.skip("Symlink privileges unavailable")
    with pytest.raises(ValueError, match="Symlinks"):
        load_dataset(path)


def test_cli_smoke(tmp_path):
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "trading.data", "generate", "--root", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    path = Path(result.stdout.strip())
    assert path.is_dir()
    result = subprocess.run(
        [sys.executable, "-m", "trading.data", "inspect", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout)["candle_rows"] == 27
