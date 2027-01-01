"""SYN-16. Matched candle ranges with a joint close-only intervention."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256

from . import execution_costs as costs
from .accounting import exact
from .events import canonical

STUDY = costs.STUDY.with_name("syn16.json")
PIN = "2ef73acc9451b12042086c2deb680ea633ee7c39817170d5906cf1db320010ef"
REGISTRATION = "95de5bcfd3b05bccd0000fcdf817e3e9ea05790b"
MINUTE = timedelta(minutes=1)


def _load(path, pin):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != pin:
        raise ValueError("Changed execution registration")
    return json.loads(raw)


def _verify_pair(base, shifted):
    start = base.sessions[-1].open_at
    expected = {(symbol, start + i * MINUTE) for symbol in costs.SYMBOLS for i in (4, 5)}
    changed = []
    if replace(shifted, candles=base.candles) != base:
        raise ValueError("Unmatched metadata")
    for a, b in zip(base.candles, shifted.candles, strict=True):
        if a == b:
            continue
        if a.model_copy(update={"close": b.close}) != b or not a.low <= b.close <= a.high:
            raise ValueError("Unmatched range or non-close change")
        if (a.instrument_id, a.start_at) not in expected:
            raise ValueError("Unexpected close intervention")
        expected.remove((a.instrument_id, a.start_at))
        changed.append(
            dict(
                symbol=a.instrument_id,
                start=a.start_at,
                available=a.available_at,
                restored=a.close,
                shifted=b.close,
            )
        )
    if expected:
        raise ValueError("Missing close intervention")
    return changed


def _observe(row, symbol, start, cutoff):
    signals = [s for s in row["signals"] if s["symbol"] == symbol]
    fills = [f for f in row["executions"] if f["symbol"] == symbol]
    entries = [f for f in fills if f["purpose"] == "ENTRY"]
    orders = list(dict.fromkeys(f["order"] for f in entries))
    initial = [
        (f["start"], f["side"], f["quantity"], f["price"])
        for f in entries
        if f["order"] == orders[0]
    ]
    closes = [s["at"] for s in signals if s["action"].startswith("CLOSE_")]
    exits = [datetime.fromisoformat(f["start"]) for f in fills if f["purpose"] != "ENTRY"]
    return dict(
        initial=initial,
        orders=len(orders),
        prior=[s for s in signals if s["at"] < cutoff],
        close_signal=min(closes, default=None),
        exit_minute=(min(exits) - start) // MINUTE if exits else None,
    )


def _compare(base, shifted, start, cutoff):
    cap = base["cap"]
    repeat = cap in (2, 4)
    flags = []
    observations = {}
    pair = dict(
        cap=cap,
        offset_ticks=base["offset_ticks"],
        findings=flags,
        symbols=observations,
        restored=base,
        shifted=shifted,
    )
    if (cap, base["offset_ticks"]) != (shifted["cap"], shifted["offset_ticks"]):
        flags.append("UNMATCHED_CASE")
    if "metrics" not in base or "metrics" not in shifted:
        flags.append("INCOMPLETE_PAIR")
        return pair
    for arm, row in (("RESTORED", base), ("SHIFTED", shifted)):
        flags.extend(f"{arm}_{flag}" for flag in costs._incident_flags(row))
    if base["metrics"]["episodes"] != 2 or shifted["metrics"]["episodes"] != (4 if repeat else 2):
        flags.append("EPISODES")
    for symbol in costs.SYMBOLS:
        a, b = [_observe(r, symbol, start, cutoff) for r in (base, shifted)]
        observations[symbol] = dict(restored=a, shifted=b)
        if a["prior"] != b["prior"] or not a["prior"]:
            flags.append(f"PRIOR_SIGNALS_{symbol}")
        if a["initial"] != b["initial"] or sum(f[2] for f in a["initial"]) != cap:
            flags.append(f"INITIAL_ENTRY_{symbol}")
        if costs._entry_total(base, symbol) != cap or costs._entry_total(shifted, symbol) != cap * (
            1 + repeat
        ):
            flags.append(f"ENTRY_TOTAL_{symbol}")
        if a["orders"] != 1 or b["orders"] != 1 + repeat:
            flags.append(f"ENTRY_COUNT_{symbol}")
        if (
            (a["close_signal"] is not None and a["close_signal"] < start + 11 * MINUTE)
            or a["exit_minute"] is None
            or a["exit_minute"] < 11
        ):
            flags.append(f"RESTORED_EXIT_{symbol}")
        minute = b["exit_minute"]
        if (
            minute is None
            or minute >= 11
            or b["close_signal"] is None
            or not cutoff <= b["close_signal"] <= start + minute * MINUTE
        ):
            flags.append(f"SHIFTED_EXIT_{symbol}")
    return pair


def _feeds():
    spec = _load(STUDY, PIN)
    parent = _load(costs.CONTROL, spec["parent_sha256"])
    study = _load(costs.STUDY, parent["parent_sha256"])
    base = costs._fixture(study, restore_close=True)
    source = costs._fixture(study)
    shifted = replace(
        base,
        candles=tuple(
            a.model_copy(update={"close": b.close})
            for a, b in zip(base.candles, source.candles, strict=True)
        ),
    )
    changes = _verify_pair(base, shifted)
    return spec, study, base, shifted, changes


@exact
def run(commit):
    spec, study, base, shifted, changes = _feeds()
    cutoff = min(c["available"] for c in changes)
    left, m1 = costs._grid(study, base, commit)
    right, m2 = costs._grid(study, shifted, commit)
    cases = [
        _compare(a, b, base.sessions[-1].open_at, cutoff) for a, b in zip(left, right, strict=True)
    ]
    issues = []
    # RunSpec.experiment identifies configuration, shared across the paired feeds.
    if m1 == m2 or len({r["run_id"] for r in left + right if "run_id" in r}) != 18:
        issues.append("REPLAY_IDENTITY")
    if len({r["experiment"] for r in left if "experiment" in r}) != 9 or any(
        a.get("experiment") != b.get("experiment") for a, b in zip(left, right, strict=True)
    ):
        issues.append("UNMATCHED_CONFIGURATION")
    passed = not issues and not any(c["findings"] for c in cases)
    return json.loads(
        canonical(
            dict(
                study=spec["study"],
                registration_sha256=PIN,
                registration_commit=REGISTRATION,
                commit=commit,
                mode=spec["mode"],
                selection="NONE",
                trading_authorized=False,
                changes=changes,
                manifests=dict(restored=m1, shifted=m2),
                findings=issues,
                cases=cases,
                status="RECONCILED" if passed else "REVIEW",
            )
        )
    )
