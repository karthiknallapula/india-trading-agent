"""Scope A source metadata inspection. Never infer permissions from file possession."""

import json
from copy import deepcopy
from datetime import UTC, datetime

from trading.domain.encoding import canonical_json
from trading.domain.reference import IST

from ... import instrument_snapshots, private_store
from ...analytics_reader import __main__ as reader
from ...pilot_review import baseline
from .. import approvals as a
from .. import decision
from .. import preflight as pf
from . import rights

OUTPUT = "scope-a-provenance.json"
STAGES = ("provenance", "check-provenance", "prepare-provenance")


def _require(condition):
    if not condition:
        raise ValueError("Unverified capture metadata")


def _header(key, pin, scope):
    raw = private_store.read(pin, *pf.STORES[key])
    doc = json.loads(raw)
    _require(canonical_json(doc) == raw)
    _require(type(doc["schema_version"]) is int and doc["schema_version"] == 1)
    _require(doc["scope"] == scope and doc["usage"] == "PRIVATE_RESEARCH_ONLY")
    return doc


def _time(text, now):
    stamp = datetime.fromisoformat(text)
    _require(
        stamp.utcoffset() is not None and stamp.astimezone(UTC).isoformat() == text and stamp <= now
    )
    return stamp


def _batch(key, pin, prior, now, history):
    minute = key == "history"
    scope = "private-upstox-history-pilot" if minute else "private-upstox-five"
    doc = _header(key, pin, scope)
    width = 1 if minute else 5
    _require(doc["host"] == reader.HOST and type(doc["interval_minutes"]) is int)
    _require(doc["interval_minutes"] == width)
    if minute:
        _require(doc["instrument_isins"] == reader.SAMPLE)
        _require(doc["terms"] == rights.URL.rstrip("/"))
    else:
        _require(doc["history_pin"] == history)
    for symbol, row in zip(reader.SAMPLE, doc["responses"], strict=True):
        _require(row["instrument"] == symbol and row["path"] == reader._path(symbol, width))
        if minute:
            _require(row["sha256"] == prior.hashes[symbol])
    return _time(doc["batch_received_utc"], now)


def _observed(pin, now):
    doc = _header("snapshot", pin, "upstox-nse-eq-observation")
    _require(doc["expected_source"] == instrument_snapshots.SOURCE)
    _require(doc["source_authenticity"] == "NOT_CHECKED")
    stamp = _time(doc["observed_utc"], now)
    _require(doc["observation_date_ist"] == stamp.astimezone(IST).date().isoformat())
    for symbol, isin in reader.SAMPLE.items():
        _require(doc["equities"]["NSE_EQ|" + isin]["symbol"] == symbol)
    return stamp


def _merge(row, field, value):
    if row.get(field) is not None:
        if field == "retrieved_at":
            _require(datetime.fromisoformat(row[field]) == datetime.fromisoformat(value))
        else:
            _require(row[field] == value)
    else:
        row[field] = value


def reconcile(report, source, now, method):
    """Use capture records only after the operator authorizes local header inspection."""
    _require(method in ("FETCH", "OBSERVED"))
    rows = deepcopy(source["rows"])
    prior = baseline.load(report.name, now)
    _require(a._file_pin(report) == rows["baseline"]["input_pin"])
    history = rows["history"]["input_pin"]
    stamps = {
        "baseline": prior.received,
        "history": _batch("history", history, prior, now, history),
    }
    _require(prior.received < stamps["history"])
    kinds = {"baseline": "LOCAL_DIAGNOSTIC_SOURCE_RECEIPT", "history": "BATCH_RECEIPT"}
    if "native" in rows:
        stamps["native"] = _batch("native", rows["native"]["input_pin"], prior, now, history)
        _require(stamps["history"] < stamps["native"])
        kinds["native"] = "BATCH_RECEIPT"
    observation = _observed(rows["snapshot"]["input_pin"], now)
    kinds["snapshot"] = "OBSERVATION_ONLY"
    if method == "FETCH":
        stamps["snapshot"] = observation
        kinds["snapshot"] = "OPERATOR_CONFIRMED_FETCH_OBSERVATION"
    for key, row in rows.items():
        _merge(
            row, "provider", "ITA local diagnostic from Upstox" if key == "baseline" else "Upstox"
        )
        if key in stamps:
            _merge(row, "retrieved_at", stamps[key].isoformat())
    retrieved = rows["snapshot"].get("retrieved_at")
    if retrieved is not None:
        _require(datetime.fromisoformat(retrieved) <= observation)
    return dict(
        source=decision.digest(source),
        method=method,
        kinds=kinds,
        snapshot_observed_utc=observation.isoformat(),
        rows=rows,
    )


def validate(saved, expected):
    _require(isinstance(saved, dict) and saved.keys() == expected.keys())
    for key in expected.keys() - {"rows"}:
        _require(saved[key] == expected[key])
    rows = saved["rows"]
    _require(isinstance(rows, dict) and rows.keys() == expected["rows"].keys())
    for key, original in expected["rows"].items():
        _require(isinstance(rows[key], dict))
        for field, value in original.items():
            if value is not None:
                _require(rows[key].get(field) == value)
    retrieved = rows["snapshot"].get("retrieved_at")
    if retrieved is not None:
        _require(
            datetime.fromisoformat(retrieved)
            <= datetime.fromisoformat(expected["snapshot_observed_utc"])
        )
    return rows


def summary(kinds, findings):
    return dict(
        timestamp_sources=kinds,
        source_authenticity="UNVERIFIED",
        private_store_location="LOCAL_PATH_CHECKED",
        unresolved_permissions={
            key: [code for code in codes if code != "RETRIEVED_AT_REQUIRED"]
            for key, codes in findings.items()
            if any(code != "RETRIEVED_AT_REQUIRED" for code in codes)
        },
        missing_receipts=[
            key for key, codes in findings.items() if "RETRIEVED_AT_REQUIRED" in codes
        ],
    )
