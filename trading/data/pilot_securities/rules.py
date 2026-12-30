"""NSE CM ordinary EQ stocks only. All ticks are expressed in whole paise."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class Rule:
    circular: str
    effective: date
    initial_close: date
    # Inclusive upper bounds from INR 250 onwards, followed by the final rate.
    bands: tuple[tuple[int, int], ...]
    top: int

    def tick(self, close: Decimal) -> int:
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            raise ValueError("Invalid close")
        if close < 250:
            return 1
        for upper, tick in self.bands:
            if close <= upper:
                return tick
        return self.top


# Last pilot session cross-checked against dated NSE security files.
# Extending this ceiling requires a review of intervening exchange notices.
REVIEWED_THROUGH = date(2026, 12, 18)
RULES = (
    Rule("NSE/CMTR/62174", date(2024, 6, 10), date(2024, 5, 31), (), 5),
    Rule(
        "NSE/CMTR/67133",
        date(2025, 4, 15),
        date(2025, 3, 28),
        ((1000, 5), (5000, 10), (10000, 50), (20000, 100)),
        500,
    ),
)


def resolve(day: date, month_end: date) -> Rule:
    """The caller supplies the reviewed final trading date, never a candle price."""
    if type(day) is not date or type(month_end) is not date:
        raise ValueError("Expected trading dates")
    if not RULES[0].effective <= day <= REVIEWED_THROUGH:
        raise ValueError("Outside reviewed tick rule dates")
    last = day.replace(day=1) - timedelta(days=1)
    if month_end.replace(day=1) != last.replace(day=1):
        raise ValueError("Expected previous trading month")
    # The transition circular documents the reference close for that month,
    # including the period before the new bands take effect in April.
    for rule in reversed(RULES):
        if day.replace(day=1) == rule.effective.replace(day=1) and month_end != rule.initial_close:
            raise ValueError("Wrong transition close")
        if day >= rule.effective:
            return rule
    raise ValueError("No reviewed tick rule")
