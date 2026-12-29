"""Private fixed-sample Upstox cross-interval comparison. Never a trading feed."""

import base64
import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby

from trading.domain.encoding import canonical_json
from trading.domain.reference import IST

from .. import private_store
from ..analytics_reader import __main__ as reader
from ..connectivity import archive
from ..connectivity.assessment import PILOT_EXCLUSION_END
from ..connectivity.scope import CLOSE, DAYS, OPEN
from ..history_quality import MINUTE, OHLCV, ArchiveBar
from ..pilot_review import review
from ..pilot_review.aggregation import WIDTH, session_bars
from ..upstox_mock import Reply, _decode, _minutes
from .after_close import reconcile

STORE = ("private-five", ".ita-five", 16_000_000)
type Key = tuple[str, datetime]


@dataclass(frozen=True)
class Reference:
    history: str
    received: datetime
    bars: dict[Key, ArchiveBar]
    priority: frozenset[Key]
    excluded_minutes: dict[Key, int]


def prepare(report, as_of, history=None, snapshot=None):
    if history is None:
        (path,) = archive.directory().glob(f"*{archive.SUFFIX}")
        history = path.stem
    result = review(snapshot, as_of, history_pin=history, report=report, extremes=True)
    if result["status"] != "REVIEW" or not result["baseline_match"]:
        raise ValueError("Reconciliation failed")
    priority = frozenset(
        (
            s["instrument"],
            datetime.fromisoformat(s["date"] + "T" + w["start_ist"]).replace(tzinfo=IST),
        )
        for s in result["aggregation"]["extremes"]["sessions"]
        for w in s["comparison_windows"]
    )
    received, _, decoded = archive.verified_batch(history)
    bars = {}
    excluded = {}
    for symbol, (_, rows) in decoded.items():
        for row in rows:
            if CLOSE <= row.start.time() < PILOT_EXCLUSION_END:
                excluded[symbol, row.start] = row.volume
        regular = (row for row in rows if OPEN <= row.start.time() < CLOSE)
        for day, group in groupby(regular, key=lambda r: r.start.date()):
            for bar in session_bars(symbol, day, list(group), received):
                bars[symbol, bar.start] = bar
    if len(bars) != 1875 or not priority.issubset(bars):
        raise ValueError("Unexpected reference coverage")
    return Reference(history, received, bars, priority, excluded)


def _parse(symbol, body, received):
    path = reader._path(symbol, WIDTH)
    rows = _decode(
        Reply(path, 200, body, received),
        lambda data, at: _minutes(data, at, symbol, (DAYS[0], DAYS[-1]), audit_zero_volume=True),
    )
    envelope = json.loads(body, parse_float=str)
    if set(envelope) != {"status", "data"} or set(envelope["data"]) != {"candles"}:
        raise ValueError("Unexpected response extension")
    for row in rows:
        if row.start + WIDTH * MINUTE > received or row.start.minute % WIDTH:
            raise ValueError("Unclosed or misaligned bar")
        if not OPEN <= row.start.time() < PILOT_EXCLUSION_END:
            raise ValueError("Unexpected session")
        if row.start.time() < CLOSE and not row.volume:
            raise ValueError("Zero regular volume")
    return rows


def _batch(payload, reference, received):
    if not reference.received < received:
        raise ValueError("Native batch must be later")
    responses = []
    regular = {}
    excluded = {}
    for symbol, line in zip(reader.SAMPLE, payload.splitlines(), strict=True):
        name, encoded = line.split(b" ", 1)
        if name != reader._path(symbol, WIDTH).encode() or len(encoded) > 4 * (
            (reader.LIMIT + 2) // 3
        ):
            raise ValueError("Unexpected response")
        body = base64.b64decode(encoded, validate=True)
        for row in _parse(symbol, body, received):
            if row.start.time() >= CLOSE:
                excluded[symbol, row.start] = row.volume
            else:
                regular[symbol, row.start] = row
        responses.append(
            dict(
                instrument=symbol,
                path=reader._path(symbol, WIDTH),
                sha256=hashlib.sha256(body).hexdigest(),
                raw_base64=base64.b64encode(body).decode("ascii"),
            )
        )
    data = canonical_json(
        dict(
            schema_version=1,
            scope="private-upstox-five",
            host=reader.HOST,
            usage="PRIVATE_RESEARCH_ONLY",
            interval_minutes=WIDTH,
            batch_received_utc=received.astimezone(UTC).isoformat(),
            history_pin=reference.history,
            responses=responses,
        )
    )
    return data, regular, excluded


def store(payload, reference, received):
    data, _, _ = _batch(payload, reference, received)
    return private_store.publish(data, *STORE)


def _compare(reference, regular, excluded):
    if not regular.keys() <= reference.bars.keys():
        raise ValueError("Unexpected native slot")
    counts = Counter()
    fields = Counter()
    priority = []
    examples = []
    for key, expected in sorted(reference.bars.items()):
        symbol, start = key
        actual = regular.get(key)
        changed = []
        if actual is None:
            outcome = "missing"
        else:
            changed = [
                name
                for name, a, b in zip(
                    OHLCV,
                    (*expected.prices, expected.volume),
                    (*actual.prices, actual.volume),
                    strict=True,
                )
                if a != b
            ]
            outcome = "mismatch" if changed else "match"
            fields.update(changed)
        counts[outcome] += 1
        detail = dict(
            instrument=symbol,
            start_ist=start.astimezone(IST).isoformat(),
            outcome=outcome,
            fields=changed,
        )
        if key in reference.priority:
            priority.append(detail)
        if outcome != "match" and len(examples) < 10:
            examples.append(detail)
    return dict(
        status="BLOCKED" if counts["match"] != len(reference.bars) else "REVIEW",
        scope="upstox-cross-interval",
        expected=len(reference.bars),
        compared=len(regular),
        matched=counts["match"],
        missing=counts["missing"],
        mismatched=counts["mismatch"],
        field_mismatches=dict(fields),
        native_after_close_excluded=dict(
            Counter("positive" if v else "zero" for v in excluded.values())
        ),
        priority_windows=priority,
        first_differences=examples,
        independent_bars_compared=0,
        historical_references="UNVERIFIED",
    )


def compare(pin, reference, as_of, *, after_close=False):
    data = private_store.read(pin, *STORE)
    doc = json.loads(data)
    received = datetime.fromisoformat(doc["batch_received_utc"])
    if received > as_of:
        raise ValueError("Future batch")
    payload = b"\n".join(
        reader._path(symbol, WIDTH).encode() + b" " + item["raw_base64"].encode("ascii")
        for symbol, item in zip(reader.SAMPLE, doc["responses"], strict=True)
    )
    rebuilt, regular, excluded = _batch(payload, reference, received)
    if rebuilt != data:
        raise ValueError("Native archive mismatch")
    result = _compare(reference, regular, excluded)
    if after_close:
        result["regular_status"] = result["status"]
        result["after_close"] = reconcile(reference.excluded_minutes, excluded)
        if result["after_close"]["status"] == "BLOCKED":
            result["status"] = "BLOCKED"
    return result
