from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.domain.reference import Direction
from trading.research.identity import decimal_text, logical_key
from trading.research.scanner import ScanConfig, scan
from trading.research.snapshot import FeatureSpec, build_snapshot
from trading.research.strategy import (
    Candidate,
    EntryAttempts,
    StrategyRegistry,
    StrategyState,
    StrategyVersion,
    rsi_fixture,
)


def test_exact_encoding():
    with localcontext() as ctx:
        ctx.prec = 2
        for text, want in [
            ("-0", "0"),
            ("0E-8", "0"),
            ("1E+2", "100"),
            ("12.0", "12"),
            ("1234.500", "1234.5"),
        ]:
            assert decimal_text(Decimal(text)) == want
            assert logical_key("test", Decimal(text)) == logical_key("test", Decimal(want))
    assert logical_key("test", Decimal(1)) != logical_key("test", "1")
    with pytest.raises(TypeError):
        logical_key("test", 1.0)


def test_single_entry_per_window_and_scope(tmp_path):
    path = publish_dataset(tmp_path, generate_synthetic(extended=True))
    specs = (FeatureSpec(minutes=5, name="rsi", period=1),)
    config = ScanConfig(
        version="screen-v1",
        min_volume=1,
        min_turnover=Decimal(0),
        min_range_fraction=Decimal(0),
        capacity=2,
        specs=specs,
    )
    registry = StrategyRegistry()
    registry.register(
        StrategyVersion(
            name="fixture", version="v1", source_commit="b" * 40, features=specs, ttl_seconds=5
        ),
        rsi_fixture,
    )

    def get(seconds, position=None):
        at = datetime(2026, 1, 7, 3, 45, tzinfo=UTC) + timedelta(seconds=seconds)
        key = "syn:ALPHA"
        scan_result = scan(path, "extended-7", at, config, held=(key,) if position else ())
        held = (
            build_snapshot(path, key, "extended-7", at, specs, config_version=config.version)
            if position
            else None
        )
        state = StrategyState(instrument_id=key, position=position, state_version="flat-or-held")
        (signal,) = registry.evaluate(scan_result, state, at, held_snapshot=held)
        return signal

    first = get(602)
    second = get(662)
    assert first.valid_until < second.created_at
    assert first.decision_key != second.decision_key
    assert first.signal_key == second.signal_key
    attempts = EntryAttempts()
    assert attempts.claim("experiment-A", first)
    assert not attempts.claim(
        "experiment-A", Candidate.model_validate_json(second.model_dump_json())
    )
    assert attempts.claim("experiment-B", second)
    later = get(990)
    assert later.signal_key != first.signal_key
    assert attempts.claim("experiment-A", later)
    with pytest.raises(ValueError, match="exits"):
        attempts.claim("experiment-A", get(602, Direction.SHORT))
    for field in ("decision_key", "signal_key"):
        with pytest.raises(ValueError, match="key mismatch"):
            Candidate.model_validate(first.model_dump() | {field: "0" * 64})
