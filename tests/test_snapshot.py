from datetime import UTC, datetime, timedelta

import pytest

from trading.data.storage import publish_dataset
from trading.data.synthetic import generate_synthetic
from trading.research.snapshot import FeatureSnapshot, FeatureSpec, build_snapshot

SMA = FeatureSpec(minutes=5, name="sma", period=3)
RSI = FeatureSpec(minutes=15, name="rsi", period=2, required=False)
VWAP = FeatureSpec(minutes=1, name="vwap_proxy")


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    return publish_dataset(tmp_path_factory.mktemp("snapshot"), generate_synthetic(extended=True))


def snap(path, day, seconds, specs=(SMA,), symbol="ALPHA", **kwargs):
    t = datetime(2026, 1, day, 3, 45, tzinfo=UTC) + timedelta(seconds=seconds)
    return build_snapshot(path, "syn:" + symbol, f"extended-{day}", t, specs, **kwargs)


def test_identity_and_readiness(path):
    s = snap(path, 5, 902, (RSI, SMA, VWAP))
    assert s == snap(path, 5, 902, (VWAP, SMA, RSI))
    assert s.required_intervals == (1, 5) and s.ready_at(s.as_of)
    assert s.features[-1].reason == "WARMUP"
    assert len(s.inputs) == 15 and s.watermark == s.as_of
    assert s.expires_at == s.as_of + timedelta(seconds=58)
    assert not s.ready_at(s.as_of + timedelta(seconds=1))
    assert not s.ready_at(s.expires_at)
    assert s.snapshot_id != snap(path, 5, 902, (RSI, SMA, VWAP), config_version="v2").snapshot_id
    assert FeatureSnapshot.model_validate_json(s.model_dump_json()) == s
    with pytest.raises(ValueError):
        s.features[0].value = 0
    with pytest.raises(ValueError, match="digest"):
        FeatureSnapshot.model_validate(s.model_dump() | {"config_version": "changed"})


def test_break_and_new_segment(path):
    for seconds in (47 * 60, 59 * 60, 98 * 60):
        with pytest.raises(ValueError, match="active"):
            snap(path, 6, seconds)
    s = snap(path, 6, 3601)
    assert s.features[0].window_end is None and not s.inputs and s.watermark is None
    assert s.quality == "BLOCKED" and s.features[0].reason == "WARMUP"


def test_gap_no_fallback(path):
    s = snap(path, 7, 989)
    assert s.quality == "BLOCKED" and s.features[0].reason == "INPUT_GAP"
    assert s.features[0].window_end == s.segment_open + timedelta(minutes=15)
    assert snap(path, 7, 990).quality == "READY"
    assert snap(path, 7, 2102).quality == "BLOCKED"


def test_revisions(path):
    a = snap(path, 7, 1379, symbol="BETA")
    b = snap(path, 7, 1380, symbol="BETA")
    assert a.inputs[-1].revision == 0 and b.inputs[-1].revision == 1
    assert a.features[0].value != b.features[0].value
    assert a.inputs[-1].digest != b.inputs[-1].digest
    assert snap(path, 7, 3180, symbol="BETA").quality == "BLOCKED"
    assert snap(path, 7, 1379, symbol="BETA") == a


def test_config(path):
    assert not FeatureSpec(minutes=30, name="rsi", period=14).feasible(375)
    assert SMA.feasible(375)
    for specs in ((), (RSI,), (SMA, SMA)):
        with pytest.raises(ValueError):
            snap(path, 5, 100, specs)
    for name, period in (("unknown", 1), ("vwap_proxy", 2), ("ema", None), ("ema", True)):
        with pytest.raises(ValueError):
            FeatureSpec(minutes=5, name=name, period=period)


def test_all_six_and_impossible_period(path):
    impossible = FeatureSpec(minutes=30, name="rsi", period=14, required=False)
    specs = tuple(
        FeatureSpec(minutes=5, period=3, name=name)
        for name in ("sma", "ema", "atr", "rsi", "volume_ratio")
    ) + (VWAP, impossible)
    result = snap(path, 5, 1802, specs)
    assert result.infeasible_specs == (impossible,)
    assert result.quality == "READY"
    assert sum(f.value is not None for f in result.features) == 6
    assert FeatureSnapshot.model_validate_json(result.model_dump_json()) == result
