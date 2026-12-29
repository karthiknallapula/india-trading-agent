"""Fixed sample dates and assumed regular hours shared by the pilot checks."""

from datetime import date, time, timedelta

from ..analytics_reader import __main__ as reader

DAYS = tuple(date.fromisoformat(reader.FIRST) + timedelta(days=i) for i in range(5))
OPEN = time(9, 15)
CLOSE = time(15, 30)
