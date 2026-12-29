"""Closed, in-memory Upstox REST rehearsal. No socket, secret or transport injection."""

import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum, auto

from trading.domain.reference import IST

from .pilot import MINUTE
from .upstox_pilot import Confirmation, ReadBudget, Subscriptions
from .upstox_tls import MAX_BYTES, ORIGIN, OfflineTLS, TransportError

QUOTE = ORIGIN + "/v2/market-quote/quotes?instrument_key="
HISTORY = ORIGIN + "/v3/historical-candle/"


class MockError(ValueError):
    """Static public failure codes. Never include provider messages or input strings."""


class ParseReason(StrEnum):
    """Only these fixed identifiers may leave the decoder."""

    RESPONSE_METADATA = auto()
    JSON_FORMAT = auto()
    DUPLICATE_KEY = auto()
    NONFINITE_NUMBER = auto()
    RESPONSE_STATUS = auto()
    DATA_SHAPE = auto()
    CANDLES_SHAPE = auto()
    EMPTY_CANDLES = auto()
    ROW_SHAPE = auto()
    TIMESTAMP_FORMAT = auto()
    TIMESTAMP_VALUE = auto()
    DUPLICATE_TIMESTAMP = auto()
    UNCLOSED_MINUTE = auto()
    DATE_RANGE = auto()
    PRICE_TYPE = auto()
    PRICE_RANGE = auto()
    PRICE_PRECISION = auto()
    OHLC_RANGE = auto()
    VOLUME_TYPE = auto()
    ZERO_VOLUME = auto()
    VOLUME_RANGE = auto()
    OPEN_INTEREST_TYPE = auto()
    OPEN_INTEREST_VALUE = auto()
    OTHER = auto()


class InvalidResponse(MockError):
    def __init__(self, reason: ParseReason, row: int | None = None):
        super().__init__("INVALID_RESPONSE")
        self.reason = reason
        self.row = row


@dataclass(frozen=True)
class Reply:
    expected_url: str = field(repr=False)
    status: int
    body: bytes = field(repr=False)
    received_at: datetime
    content_type: str = field(default="application/json", repr=False)
    elapsed_ms: int = 0
    connect_ms: int = 0


@dataclass(frozen=True)
class HistoricalMinute:
    instrument_id: str
    start: datetime
    prices: tuple[Decimal, Decimal, Decimal, Decimal]
    volume: int
    retrieved_at: datetime
    payload_sha256: str | None = None
    price_basis: str | None = None
    source_id: str | None = None
    source_sha256: str | None = None
    mapping_version: str | None = None
    edition: int | None = None
    published_at: datetime | None = None
    supersedes: str | None = None


def _key(symbol):
    if type(symbol) is not str or not re.fullmatch(r"syn:[A-Z0-9_-]{1,32}", symbol):
        raise MockError("UNKNOWN_SYNTHETIC_KEY")
    return "NSE_EQ%7CSYN_" + symbol[4:]


def _price(value):
    if type(value) not in (int, Decimal):
        raise InvalidResponse(ParseReason.PRICE_TYPE)
    p = Decimal(value)
    if not p.is_finite() or not 0 < p < 10**12:
        raise InvalidResponse(ParseReason.PRICE_RANGE)
    if p.as_tuple().exponent < -12:
        raise InvalidResponse(ParseReason.PRICE_PRECISION)
    return p


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidResponse(ParseReason.DUPLICATE_KEY)
    return result


def _nonfinite(_):
    raise InvalidResponse(ParseReason.NONFINITE_NUMBER)


def _decode(reply, parse):
    reason = ParseReason.RESPONSE_METADATA
    row = None
    try:
        if (
            type(reply.received_at) is not datetime
            or reply.received_at.utcoffset() is None
            or reply.content_type != "application/json"
            or type(reply.body) is not bytes
            or len(reply.body) > MAX_BYTES
        ):
            raise ValueError
        reason = ParseReason.JSON_FORMAT
        payload = json.loads(
            reply.body.decode("utf-8"),
            parse_float=Decimal,
            object_pairs_hook=_object,
            parse_constant=_nonfinite,
        )
        reason = ParseReason.RESPONSE_STATUS
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ValueError
        reason = ParseReason.DATA_SHAPE
        if not isinstance(payload.get("data"), dict):
            raise ValueError
        reason = ParseReason.OTHER
        return parse(payload["data"], reply.received_at)
    except InvalidResponse as failure:
        reason, row = failure.reason, failure.row
    except (ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        pass
    # Outside the handler so even chained exceptions cannot expose the body.
    raise InvalidResponse(reason, row)


def _minutes(data, received, symbol, dates, *, audit_zero_volume=False):
    rows = data.get("candles")
    if not isinstance(rows, list):
        raise InvalidResponse(ParseReason.CANDLES_SHAPE)
    if not rows:
        raise InvalidResponse(ParseReason.EMPTY_CANDLES)
    result = {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, list) or len(row) != 7:
            raise InvalidResponse(ParseReason.ROW_SHAPE, index)
        stamp, opening, high, low, close, volume, oi = row
        if type(stamp) is not str or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00[+]05:30", stamp
        ):
            raise InvalidResponse(ParseReason.TIMESTAMP_FORMAT, index)
        try:
            start = datetime.fromisoformat(stamp)
        except ValueError:
            raise InvalidResponse(ParseReason.TIMESTAMP_VALUE, index) from None
        if start in result:
            raise InvalidResponse(ParseReason.DUPLICATE_TIMESTAMP, index)
        if start + MINUTE > received:
            raise InvalidResponse(ParseReason.UNCLOSED_MINUTE, index)
        try:
            opening, high, low, close = map(_price, (opening, high, low, close))
        except InvalidResponse as failure:
            raise InvalidResponse(failure.reason, index) from None
        if not low <= min(opening, close) <= max(opening, close) <= high:
            raise InvalidResponse(ParseReason.OHLC_RANGE, index)
        if type(volume) is not int:
            raise InvalidResponse(ParseReason.VOLUME_TYPE, index)
        if volume == 0 and (dates is None or not audit_zero_volume):
            raise InvalidResponse(ParseReason.ZERO_VOLUME, index)
        if not 0 <= volume < 10**18:
            raise InvalidResponse(ParseReason.VOLUME_RANGE, index)
        if type(oi) is not int:
            raise InvalidResponse(ParseReason.OPEN_INTEREST_TYPE, index)
        if oi != 0:
            raise InvalidResponse(ParseReason.OPEN_INTEREST_VALUE, index)
        if dates is None:
            if start.date() != received.astimezone(IST).date():
                raise InvalidResponse(ParseReason.DATE_RANGE, index)
            result[start] = Confirmation(
                instrument_id=symbol,
                start=start,
                received_at=received,
                open=opening,
                high=high,
                low=low,
                close=close,
                volume=volume,
            )
        else:
            if not dates[0] <= start.date() <= dates[1] <= received.astimezone(IST).date():
                raise InvalidResponse(ParseReason.DATE_RANGE, index)
            result[start] = HistoricalMinute(
                symbol, start, (opening, high, low, close), volume, received
            )
    return tuple(result[t] for t in sorted(result))


class MockClient:
    """One script per simulated user. The caller supplies monotonic time, never a URL."""

    def __init__(
        self, replies: tuple[Reply, ...], *, budget: ReadBudget, tls: OfflineTLS | None = None
    ):
        if tls is not None and type(tls) is not OfflineTLS:
            raise MockError("FIXTURES_ONLY")
        self._tls = tls
        if type(replies) is not tuple or any(type(r) is not Reply for r in replies):
            raise MockError("FIXTURES_ONLY")
        if type(budget) is not ReadBudget:
            raise MockError("BUDGET_REQUIRED")
        self._budget = budget
        self._replies = deque(replies)
        self._blocked_until = 0
        self._closed = False
        self._last_ms = -1

    def _advance(self, now_ms: int):
        if type(now_ms) is not int or now_ms < 0 or now_ms < self._last_ms:
            raise MockError("INVALID_CLOCK")
        self._last_ms = now_ms

    def restart(self, now_ms: int):
        """Quarantine a simulated restart for the longest rolling window."""
        self._advance(now_ms)
        self._blocked_until = max(self._blocked_until, now_ms + 1_800_000)

    def _read(self, operation, keys, now_ms, parse, dates=None):
        count = len(keys)
        encoded = tuple(_key(s) for s in keys)
        if operation == "full_quote":
            url = QUOTE + ",".join(encoded)
        elif operation == "minute_intraday":
            url = HISTORY + "intraday/" + encoded[0] + "/minutes/1"
        elif operation == "minute_history" and dates and all(type(d) is date for d in dates):
            first, last = dates
            url = f"{HISTORY}{encoded[0]}/minutes/1/{last}/{first}"
        else:
            raise MockError("OUTSIDE_READ_SCOPE")
        if self._closed:
            raise MockError("CLOSED")
        self._advance(now_ms)
        if now_ms < self._blocked_until:
            raise MockError("DEFER")
        if not self._budget.reserve("GET", operation, count, now_ms):
            raise MockError("DEFER")
        if not self._replies or self._replies[0].expected_url != url:
            raise MockError("UNEXPECTED_REQUEST")
        reply = self._replies.popleft()
        if (
            type(reply.elapsed_ms) is not int
            or reply.elapsed_ms < 0
            or type(reply.status) is not int
        ):
            raise MockError("INVALID_REPLY")
        if self._tls is not None:
            try:
                body = self._tls.exchange(
                    url,
                    now_ms=now_ms,
                    connect_ms=reply.connect_ms,
                    total_ms=reply.elapsed_ms,
                    status=reply.status,
                    body=reply.body,
                )
                reply = replace(reply, body=body)
            except TransportError as exc:
                if str(exc) == "TIMEOUT" and reply.status not in (401, 403, 429):
                    self._blocked_until = now_ms + reply.elapsed_ms + 1000
                    raise MockError("TRANSIENT") from None
                self._closed = True
                self._tls.close()
                raise MockError("TRANSPORT_STOPPED") from None
        if reply.status in (401, 403, 429):
            self._closed = True
            raise MockError("SESSION_STOPPED")
        if reply.elapsed_ms > 5000 or 500 <= reply.status <= 599:
            self._blocked_until = now_ms + reply.elapsed_ms + 1000
            raise MockError("TRANSIENT")
        if reply.status != 200:
            raise MockError("HTTP_REJECTED")
        result = _decode(reply, parse)
        if operation == "minute_history":
            digest = hashlib.sha256(reply.body).hexdigest()
            return tuple(replace(row, payload_sha256=digest) for row in result)
        return result

    def quotes(self, symbols: tuple[str, ...], now_ms: int):
        if type(symbols) is not tuple or not 1 <= len(symbols) <= 500:
            raise MockError("BAD_BATCH")
        keys = tuple(_key(s) for s in symbols)
        if len(set(keys)) != len(keys):
            raise MockError("DUPLICATE_KEY")

        def parse(data, received):
            prices = {}
            for row in data.values():
                key = row["instrument_token"]
                if key in prices:
                    raise ValueError
                prices[key] = _price(row["last_price"])
            if len(prices) != len(keys):
                raise ValueError
            return tuple(
                (s, prices[k.replace("%7C", "|")], received)
                for s, k in zip(symbols, keys, strict=True)
            )

        return self._read("full_quote", symbols, now_ms, parse)

    def intraday(self, symbol: str, now_ms: int) -> tuple[Confirmation, ...]:
        return self._read(
            "minute_intraday", (symbol,), now_ms, lambda d, t: _minutes(d, t, symbol, None)
        )

    def history(
        self, symbol: str, first: date, last: date, now_ms: int
    ) -> tuple[HistoricalMinute, ...]:
        if (
            type(first) is not date
            or type(last) is not date
            or first < date(2022, 1, 1)
            or not 0 <= (last - first).days < 28
        ):
            raise MockError("INVALID_DATE_RANGE")
        return self._read(
            "minute_history",
            (symbol,),
            now_ms,
            lambda d, t: _minutes(d, t, symbol, (first, last)),
            (first, last),
        )


class MockFeed:
    """Validate an inert one-use authorization fixture. Never return signed URLs."""

    def __init__(self):
        self._used = set()

    def accept(self, uri: str, plan: Subscriptions) -> Subscriptions:
        if type(uri) is not str or not (
            match := re.fullmatch(
                r"wss://feed[.]invalid/market-data-feeder/v3/upstox-developer-api/feeds"
                r"[?]requestId=fixture-[0-9]{1,8}&code=(fixture-[0-9]{1,8})",
                uri,
            )
        ):
            raise MockError("FEED_DESTINATION_REJECTED")
        code = match[1]
        if code in self._used:
            raise MockError("FEED_GRANT_SPENT")
        self._used.add(code)
        return Subscriptions.model_validate(plan)
