"""Read-only Scope A file inventory. No comparison, signature or decision."""

import re
from datetime import datetime

from trading.domain.common import Model, Sha256

from ... import instrument_snapshots, native_five, private_store
from ...connectivity import archive
from ...pilot_review.baseline import LIMIT
from .. import approvals as a

STORES = {
    "history": (archive.FOLDER, archive.SUFFIX, archive.MAX_CAPTURE),
    "snapshot": instrument_snapshots.STORE,
    "native": native_five.STORE,
    "proof": a.STORE,
}
PENDING = [
    "CURRENT_ENTITLEMENT_AND_TERMS",
    "SOURCE_AUTHENTICITY",
    "OWNER_TRUST_AND_REVOCATION",
    "SIGNED_POLICY",
    "FROZEN_PLAN",
    "REPRODUCTION_AND_DISPOSITIONS",
    "OWNER_SIGNOFF",
]


class Pins(Model):
    history: Sha256
    inputs: Sha256
    rights: Sha256


def _regular(path, limit):
    return (
        not path.is_symlink()
        and not path.is_junction()
        and path.is_file()
        and 0 < path.stat().st_size <= limit
    )


def candidates(folder, suffix, limit):
    root = private_store.directory(folder)
    if not root.exists():
        return []
    return sorted(
        path.stem
        for path in root.iterdir()
        if path.suffix == suffix
        and re.fullmatch("[a-f0-9]{64}", path.stem)
        and _regular(path, limit)
    )


def _pinned(report, pins, now, gaps):
    inputs = a._read(pins.inputs, a.Inputs)
    rights = a._read(pins.rights, a.RightsRecord)
    check_files(report, inputs, pins.history, rights, now, gaps)


def check_files(report, inputs, history, rights, now, gaps):
    selected = {"history": history, "snapshot": inputs.snapshot}
    if inputs.native is not None:
        selected["native"] = inputs.native
    if inputs != a.Inputs(baseline=inputs.baseline, snapshot=inputs.snapshot, native=inputs.native):
        gaps.append("UNSUPPORTED_REFERENCE_INPUTS")
        return
    expected = a.input_pins(inputs, history)
    if len(expected) != len(selected) + 1:
        gaps.append("DUPLICATE_INPUT")
        return
    if len(rights.entries) != len(expected) or {r.input_pin for r in rights.entries} != expected:
        gaps.append("RIGHTS_COVERAGE")
        return
    for row in rights.entries:
        if not a.current_right(row, now, now, "A"):
            gaps.append("RIGHTS_DATES")
            return
    for pin in sorted({r.terms_digest for r in rights.entries}):
        try:
            if not private_store.read(pin, *a.STORE):
                raise ValueError
        except (OSError, ValueError):
            gaps.append("TERMS_UNAVAILABLE")
            return
    # Check byte identity only, leaving semantic validation to the frozen assessment.
    if a._file_pin(report) != inputs.baseline:
        gaps.append("BASELINE_CHANGED")
    for key, pin in selected.items():
        try:
            if not private_store.read(pin, *STORES[key]):
                raise ValueError
        except (OSError, ValueError):
            gaps.append(f"{key.upper()}_UNAVAILABLE")


def inspect(report_name: str, now: datetime, pins: Pins | None = None):
    gaps = []
    counts = {}
    try:
        if not re.fullmatch(r"pilot-[0-9a-f]{32}\.json", report_name) or now.utcoffset() is None:
            raise ValueError
        report = archive.directory().parent / report_name
        counts["baseline"] = int(_regular(report, LIMIT))
        for key, store in STORES.items():
            counts[key] = len(candidates(*store))
        for key in ("baseline", "history", "snapshot", "proof"):
            if not counts[key]:
                gaps.append(f"{key.upper()}_MISSING")
        if pins is None:
            gaps.extend(["HISTORY_PIN_REQUIRED", "INPUTS_PIN_REQUIRED", "RIGHTS_PIN_REQUIRED"])
        elif not gaps:
            try:
                _pinned(report, pins, now, gaps)
            except (ValueError, OSError, OverflowError):
                gaps.append("INVALID_PINNED_EVIDENCE")
    except (ValueError, OSError, OverflowError):
        gaps.append("INVALID_REPORT_TIME_OR_STORE")
    return dict(
        scope="A",
        status="BLOCKED" if gaps else "REVIEW",
        candidates=counts,
        selected_bytes_verified=not gaps,
        gaps=gaps,
        unchecked_prerequisites=list(PENDING),
        historical_acceptance="BLOCKED",
        m3_authorized=False,
        trading_authorized=False,
    )
