"""Single-owner synthetic request budget. No network or general-purpose route API."""

from collections import deque


class SnapshotBudget:
    """Count every admitted attempt, including retries, in shared (t-window, t] windows."""

    def __init__(self):
        self._times: deque[int] = deque()
        self._last = -1

    def reserve(self, operation: str, symbols: int, now_ms: int) -> bool:
        if type(now_ms) is not int or now_ms < 0 or now_ms < self._last:
            raise ValueError("Expected nondecreasing monotonic milliseconds")
        self._last = now_ms
        if type(operation) is not str or operation not in ("quote", "ltp", "ohlc"):
            raise ValueError("Operation outside synthetic snapshot scope")
        if type(symbols) is not int or not 1 <= symbols <= (1 if operation == "quote" else 50):
            raise ValueError("Invalid snapshot batch")
        while self._times and self._times[0] <= now_ms - 60_000:
            self._times.popleft()
        if len(self._times) >= 240 or (len(self._times) >= 8 and self._times[-8] > now_ms - 1000):
            return False
        self._times.append(now_ms)
        return True
