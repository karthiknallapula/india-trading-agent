"""Verify the streamed screen identity against canonical whole-payload encoding."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from trading.research.identity import logical_key, logical_key_with_rows
from trading.research.snapshot import FeatureSpec


@pytest.mark.parametrize("count", [0, 1, 2, 500])
def test_final_sequence_keeps_exact_identity(count):
    header = ({"empty": [], "text": '[]"]]]]', "unicode": "₹"}, (None, True, -2))
    rows = [
        (
            f"syn:ROW{i}",
            {"when": datetime(2026, 1, 1, tzinfo=UTC), "price": Decimal("1.2300")},
            FeatureSpec(minutes=1, name="sma", period=3),
            [None, [], (i,)],
        )
        for i in range(count)
    ]
    assert logical_key_with_rows("screen", *header, rows=iter(rows)) == logical_key(
        "screen", *header, rows
    )


def test_rows_are_encoded_before_advancing_the_iterator():
    def rows():
        row = {}
        for i in range(10):
            row["rank"] = i
            yield row

    expected = logical_key("screen", [{"rank": i} for i in range(10)])
    assert logical_key_with_rows("screen", rows=rows()) == expected


def test_malformed_late_input_fails_closed():
    with pytest.raises(TypeError, match="Unsupported"):
        logical_key_with_rows("screen", rows=iter([None, object()]))
