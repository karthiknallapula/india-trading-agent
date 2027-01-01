"""Unsigned private Scope A worksheets. Only aggregate progress may leave the PC."""

import json
from typing import Literal

from trading.domain.common import Model, Sha256
from trading.domain.encoding import canonical_json

from ... import private_store
from ...connectivity import archive
from .. import approvals as a
from .. import decision
from .. import preflight as pf
from . import provenance
from . import rights as assistance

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


class Cancelled(Exception):
    """No explicit confirmation."""


def _snapshot(selection, report):
    form = _load(selection)
    available = _available()
    if (
        form["report"] != report.name
        or form["select"] != dict.fromkeys(available)
        or form["candidates"] != available
        or not pf._regular(report, pf.LIMIT)
    ):
        raise ValueError
    # Check for changes during the prompt without opening any market archive.
    paths = [report]
    for key, pins in available.items():
        folder, suffix, _ = pf.STORES[key]
        paths.extend(private_store.directory(folder) / (pin + suffix) for pin in pins)
    stats = [path.stat() for path in paths]
    return form, [(st.st_size, st.st_mtime_ns, st.st_ino) for st in stats]


def _assist(selection, report, worksheet, ask):
    if (
        worksheet.exists()
        or worksheet.is_symlink()
        or (worksheet.parent / "scope-a-pins.json").exists()
    ):
        raise FileExistsError
    form, stats = _snapshot(selection, report)
    selected = {}
    summary = []
    for key in ("history", "snapshot", "native"):
        pins = form["candidates"][key]
        options = {str(i): pin for i, pin in enumerate(pins, 1)}
        if key == "native":
            options["OMIT"] = "OMIT"
        menu = "\n".join(f"  {number}  {pin}" for number, pin in options.items())
        answer = ask(
            f"Private {key} candidates (filename digests, unverified)\n{menu}\n"
            f"Choose {key} or press Enter to cancel > "
        )
        if answer not in options:
            raise Cancelled
        selected[key] = options[answer]
        summary.append(f"{key} {answer}")
    choice = Selection.model_validate(selected)
    if (
        ask(
            ", ".join(summary) + "\nType SELECT to hash the baseline and create the private "
            "rights worksheet, or Enter to cancel > "
        )
        != "SELECT"
    ):
        raise Cancelled
    if _snapshot(selection, report) != (form, stats):
        raise ValueError
    baseline = a._file_pin(report)
    if _snapshot(selection, report) != (form, stats):
        raise ValueError
    _write(
        worksheet,
        dict(draft=decision.digest(form), selected=selected, rows=_worksheet(choice, baseline)),
    )


def _prepared_selection(selection, report, document):
    if "selected" not in document:
        return _selected(selection, report.name), document
    form, _ = _snapshot(selection, report)
    if set(document) != {"draft", "selected", "rows"} or document["draft"] != decision.digest(form):
        raise ValueError
    choice = Selection.model_validate(document["selected"])
    for key, pins in form["candidates"].items():
        pin = getattr(choice, key)
        if pin != "OMIT" and pin not in pins:
            raise ValueError
    return choice, document["rows"]


def _reconcile(stage, report, target, document, now, result, ask):
    gaps = result["gaps"]
    output = target.with_name(provenance.OUTPUT)
    if stage == "provenance" and (output.exists() or output.is_symlink()):
        raise FileExistsError
    issues = assistance.check(document["rows"], now)
    if any(
        code in ("POLICY_FIELDS_CHANGED", "TERMS_UNAVAILABLE")
        for codes in issues.values()
        for code in codes
    ):
        gaps.append("POLICY_PROOF_INVALID")
        return None
    if stage == "provenance":
        method = ask(
            "Snapshot from pilot_review fetch? Type FETCH if confirmed, "
            "OBSERVED if imported or uncertain (Enter cancels) > "
        )
        if method not in ("FETCH", "OBSERVED"):
            raise Cancelled
    else:
        saved = _load(output)
        method = saved["method"]
    try:
        expected = provenance.reconcile(report, document, now, method)
        if stage == "provenance":
            rows = expected["rows"]
            _write(output, expected)
        else:
            rows = provenance.validate(saved, expected)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
        AttributeError,
    ):
        gaps.append("PROVENANCE_CONFLICT")
        return None
    result["timestamp_sources"] = expected["kinds"]
    return rows


def _rights_stage(stage, selection, report, worksheet, now, result, ask):
    gaps = result["gaps"]
    if stage in provenance.STAGES:
        if ask is None:
            gaps.append("INTERACTIVE_TERMINAL_REQUIRED")
            return
        if (
            ask(
                "Only if authorized to read all selected local files for provenance, "
                "type INSPECT (Enter cancels) > "
            )
            != "INSPECT"
        ):
            raise Cancelled
    original = _load(worksheet)
    if not isinstance(original, dict) or "selected" not in original:
        gaps.append("ASSISTED_SELECTION_REQUIRED")
        return
    choice, blank = _prepared_selection(selection, report, original)
    expected = _worksheet(choice, a._file_pin(report))
    if blank != expected:
        gaps.append("BASELINE_OR_WORKSHEET_CHANGED")
        return
    target = worksheet.with_name(assistance.ASSISTED)
    try:
        content = assistance.article(target.with_name(assistance.POLICY_FILE))
    except (ValueError, OSError):
        gaps.append("POLICY_MISSING_OR_CHANGED")
        return
    if stage == "rights":
        if target.exists() or target.is_symlink() or (target.parent / "scope-a-pins.json").exists():
            raise FileExistsError
        a.retain(content)
        result["candidates"]["proof"] = len(pf.candidates(*a.STORE))
        rows = expected
        assistance.suggest(rows)
        _write(target, dict(source=decision.digest(original), rows=rows))
    else:
        document = _load(target)
        if set(document) != {"source", "rows"} or document["source"] != decision.digest(original):
            gaps.append("SELECTION_CHANGED")
            return
        rows = document["rows"]
        if (
            not isinstance(rows, dict)
            or rows.keys() != expected.keys()
            or any(
                not isinstance(rows[key], dict)
                or rows[key].get("input_pin") != expected[key]["input_pin"]
                for key in expected
            )
        ):
            gaps.append("SELECTION_CHANGED")
            return
        if stage in provenance.STAGES:
            rows = _reconcile(stage, report, target, document, now, result, ask)
            if rows is None:
                return
    result["rights_gaps"] = assistance.check(rows, now)
    if stage in provenance.STAGES:
        result["provenance"] = provenance.summary(
            result.pop("timestamp_sources"), result["rights_gaps"]
        )
    if result["rights_gaps"]:
        gaps.append("RIGHTS_REQUIRED")
        if stage == "rights":
            result["status"] = "RIGHTS_DRAFT"
        elif stage == "provenance":
            result["status"] = "PROVENANCE_DRAFT"
    elif stage in ("check-rights", "check-provenance", "provenance"):
        result["status"] = "REVIEW"
    elif stage in ("prepare-assisted", "prepare-provenance"):
        _finish(report, choice, worksheet, rows, now, gaps)
        if not gaps:
            result["status"] = "PREPARED"


def _finish(report, choice, worksheet, rows, now, gaps):
    output = worksheet.with_name("scope-a-pins.json")
    if output.exists() or output.is_symlink():
        raise FileExistsError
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


def run(stage, name, now, *, ask=None):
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
        rights_stages = ("rights", "check-rights", "prepare-assisted", *provenance.STAGES)
        if stage not in ("draft", "select", "assist", "prepare", *rights_stages):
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
            if stage in rights_stages:
                error = "INVALID_WORKSHEET_OR_FILES"
                _rights_stage(stage, selection, report, worksheet, now, result, ask)
            elif stage == "prepare":
                choice, rows = _prepared_selection(selection, report, _load(worksheet))
                error = "INVALID_RIGHTS_OR_FILES"
                _finish(report, choice, worksheet, rows, now, gaps)
                if not gaps:
                    result["status"] = "PREPARED"
            else:
                if stage == "assist":
                    if ask is None:
                        gaps.append("INTERACTIVE_TERMINAL_REQUIRED")
                        return result
                    _assist(selection, report, worksheet, ask)
                else:
                    choice = _selected(selection, name)
                    error = "BASELINE_OR_WORKSHEET_UNAVAILABLE"
                    _write(worksheet, _worksheet(choice, a._file_pin(report)))
                result["status"] = "SELECTED"
                gaps.append("RIGHTS_REQUIRED")
    except (Cancelled, EOFError, KeyboardInterrupt):
        gaps.append("SELECTION_CANCELLED")
    except FileExistsError:
        gaps.append("OUTPUT_EXISTS")
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        gaps.append(error)
    return result
