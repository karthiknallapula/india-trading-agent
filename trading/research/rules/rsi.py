"""Pure RSI direction fixture for trusted offline research."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal
from typing import TYPE_CHECKING

from trading.domain.reference import Direction

if TYPE_CHECKING:
    from trading.research.snapshot import Feature


def rsi_fixture(features: tuple[Feature, ...]) -> Direction | None:
    """Synthetic branch-coverage rule. Exact ties or disagreement abstain."""
    if not features or any(
        f.spec.name != "rsi" or f.value is None or not 0 <= f.value <= 100 for f in features
    ):
        raise ValueError("Reference rule requires RSI")
    context = Context(prec=34, rounding=ROUND_HALF_EVEN)
    scores = [f.value.quantize(Decimal("1e-18"), context=context) for f in features]
    if all(score > 50 for score in scores):
        return Direction.LONG
    if all(score < 50 for score in scores):
        return Direction.SHORT
    return None
