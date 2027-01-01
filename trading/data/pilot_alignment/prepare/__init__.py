"""Unsigned private Scope A worksheets. Only aggregate progress may leave the PC."""

import json
from typing import Literal

from trading.domain.common import Model, Sha256
from trading.domain.encoding import canonical_json

from ... import private_store
from ...connectivity import archive
from .. import approvals as a
from .. import preflight as pf

FOLDER = "private-preparation"
LIMIT = 1024 * 1024


class Selection(Model):
    history: Sha256
    snapshot: Sha256
    native: Sha256 | Literal["OMIT"]


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _load(path):
    if not pf._regular(path, LIMIT):
        raise ValueError
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)


def _write(path, value):
    data = (
        canonical_json(value)
        if path.name == "scope-a-pins.json"
        else json.dumps(value, indent=2).encode()
    )
    if len(data) > LIMIT:
        raise ValueError
    with path.open("xb") as stream:
        stream.write(data)


def _available():
    return {key: pf.candidates(*pf.STORES[key]) for key in ("history", "snapshot", "native")}


def _selected(path, name):
    form = _load(path)
    if form["report"] != name:
        raise ValueError
    choice = Selection.model_validate(form["select"])
    available = _available()
    for key in available:
        pin = getattr(choice, key)
        if pin != "OMIT" and (pin not in form["candidates"][key] or pin not in available[key]):
            raise ValueError
    return choice


def _worksheet(choice, baseline):
    pins = dict(baseline=baseline, history=choice.history, snapshot=choice.snapshot)
    if choice.native != "OMIT":
        pins["native"] = choice.native
    if len(set(pins.values())) != len(pins):
        raise ValueError
    return {
        key: {field: None for field in a.InputRights.model_fields if field != "schema_version"}
        | {"input_pin": pin}
        for key, pin in pins.items()
    }


def _finish(report, choice, worksheet, now, gaps):
    output = worksheet.with_name("scope-a-pins.json")
    if output.exists() or output.is_symlink():
        raise FileExistsError
    rows = _load(worksheet)
    baseline = rows["baseline"]["input_pin"]
    expected = _worksheet(choice, baseline)
    if rows.keys() != expected.keys() or any(
        rows[k]["input_pin"] != expected[k]["input_pin"] for k in expected
    ):
        gaps.append("SELECTION_CHANGED")
        return
    rights = a.RightsRecord.model_validate_json(canonical_json({"entries": list(rows.values())}))
    inputs = a.Inputs(
        baseline=baseline,
        snapshot=choice.snapshot,
        native=None if choice.native == "OMIT" else choice.native,
    )
    pf.check_files(report, inputs, choice.history, rights, now, gaps)
    if gaps:
        return
    pins = pf.Pins(
        history=choice.history,
        inputs=a.retain(canonical_json(inputs.model_dump(mode="json"))),
        rights=a.retain(canonical_json(rights.model_dump(mode="json"))),
    )
    _write(output, pins.model_dump())


def run(stage, name, now):
    result = dict(
        status="BLOCKED",
        scope="A",
        historical_acceptance="BLOCKED",
        m3_authorized=False,
        trading_authorized=False,
        signed=False,
        unchecked_prerequisites=list(pf.PENDING),
        gaps=[],
    )
    gaps = result["gaps"]
    error = "INVALID_REQUEST"
    try:
        if stage not in ("draft", "select", "prepare"):
            raise ValueError
        discovery = pf.inspect(name, now)
        result["candidates"] = discovery["candidates"]
        gaps.extend(
            code
            for code in discovery["gaps"]
            if code
            not in {
                "PROOF_MISSING",
                "HISTORY_PIN_REQUIRED",
                "INPUTS_PIN_REQUIRED",
                "RIGHTS_PIN_REQUIRED",
            }
        )
        if gaps:
            return result
        error = "PRIVATE_WORKSPACE_UNAVAILABLE"
        root = private_store.directory(FOLDER, create=stage == "draft")
        selection = root / "scope-a-selection.json"
        worksheet = root / "scope-a-rights.json"
        report = archive.directory().parent / name
        if stage == "draft":
            candidates = _available()
            _write(
                selection,
                dict(
                    report=name,
                    candidates=candidates,
                    select=dict.fromkeys(candidates),
                    verify_per_input=[
                        "provider and source authenticity",
                        "terms revision and entitlement",
                        "retrieval date",
                        "private processing and storage",
                        "retention permission and deletion conditions",
                    ],
                ),
            )
            result["status"] = "DRAFT"
            gaps.extend(["EXPLICIT_SELECTION_REQUIRED", "RIGHTS_REQUIRED"])
        else:
            error = "INVALID_OR_STALE_SELECTION"
            choice = _selected(selection, name)
            if stage == "select":
                error = "BASELINE_OR_WORKSHEET_UNAVAILABLE"
                _write(worksheet, _worksheet(choice, a._file_pin(report)))
                result["status"] = "SELECTED"
                gaps.append("RIGHTS_REQUIRED")
            else:
                error = "INVALID_RIGHTS_OR_FILES"
                _finish(report, choice, worksheet, now, gaps)
                if not gaps:
                    result["status"] = "PREPARED"
    except FileExistsError:
        gaps.append("OUTPUT_EXISTS")
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        gaps.append(error)
    return result
