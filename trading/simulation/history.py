"""SYN-13. Single-writer synthetic attempt history and offline receipt checks."""

import json
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field

from trading.domain.common import Identifier, Model, PositiveCount, Sha256, UtcTimestamp

from . import (
    calibration,
    cancel_boundary,
    close_intervention,
    evaluation,
    execution_costs,
    reentry,
    walkforward,
)
from .events import canonical
from .walkforward import _append, _digest

Study = Literal["SYN12", "SYN3_AUDIT", "SYN14", "SYN15", "SYN16", "SYN17", "SYN18"]
PINS = {
    "SYN12": calibration.PIN,
    "SYN3_AUDIT": walkforward.PIN,
    "SYN14": execution_costs.PIN,
    "SYN15": execution_costs.CONTROL_PIN,
    "SYN16": close_intervention.PIN,
    "SYN17": reentry.PIN,
    "SYN18": cancel_boundary.PIN,
}
ZERO = "0" * 64


class Record(Model):
    sequence: PositiveCount
    previous: Sha256
    actor: Identifier
    at: UtcTimestamp
    commit: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    # Only present on a terminal event if the local clock regressed.
    observed_at: UtcTimestamp | None = Field(default=None, exclude_if=lambda v: v is None)
    study: Study
    registration: Sha256
    state: Literal["STARTED", "COMPLETED", "REVIEW", "FAILED", "ABANDONED"]
    # JSON text preserves the exact calibration output, including all trial counts.
    evidence: str | None = None
    reason: Literal["ERROR", "INTERRUPTED", "RECOVERED"] | None = None


def _check(record, start):
    if record.observed_at is not None and (
        start is None or record.at != start.at or record.observed_at >= record.at
    ):
        raise ValueError("Invalid clock correction")
    if record.registration != PINS[record.study]:
        raise ValueError("Wrong registration")
    if start is None:
        if record.state != "STARTED" or record.evidence is not None or record.reason is not None:
            raise ValueError("Expected attempt start")
        return
    if record.study != start.study or record.state == "STARTED":
        raise ValueError("Unexpected attempt transition")
    if record.reason != "RECOVERED" and (record.actor, record.commit) != (
        start.actor,
        start.commit,
    ):
        raise ValueError("Attempt identity changed")
    if record.state in ("FAILED", "ABANDONED"):
        reasons = ("ERROR",) if record.state == "FAILED" else ("INTERRUPTED", "RECOVERED")
        if record.reason not in reasons or record.evidence is not None:
            raise ValueError("Invalid failure record")
        return
    if record.reason is not None or not record.evidence:
        raise ValueError("Missing outcome")
    result = json.loads(record.evidence)
    if not isinstance(result, dict) or result.get("registration_sha256") != record.registration:
        raise ValueError("Unexpected evidence")
    if record.study == "SYN12":
        status = "CALIBRATED" if record.state == "COMPLETED" else "REVIEW"
        if result.get("status") != status or result.get("trading_authorized") is not False:
            raise ValueError("Unexpected calibration outcome")
    elif record.study in ("SYN14", "SYN15", "SYN16", "SYN17", "SYN18"):
        status = "RECONCILED" if record.state == "COMPLETED" else "REVIEW"
        if (
            result.get("status") != status
            or result.get("commit") != record.commit
            or result.get("trading_authorized") is not False
            or len(result.get("cases", [])) != 9
        ):
            raise ValueError("Unexpected execution study outcome")
    elif record.state != "COMPLETED" or result.get("completion") != evaluation.COMPLETE:
        raise ValueError("Unexpected audit outcome")


def _local(path):
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ValueError("Redirected history")


def read(root, expected=None):
    _local(root)
    records = []
    head = ZERO
    for number, path in enumerate(sorted(root.iterdir()), 1):
        _local(path)
        if path.name != f"{number:08d}.json" or not path.is_file():
            raise ValueError("Unexpected history entry or gap")
        raw = path.read_bytes()
        record = Record.model_validate_json(raw)
        if (
            record.sequence != number
            or record.previous != head
            or canonical(record.model_dump()) != raw
            or (records and record.at < records[-1].at)
        ):
            raise ValueError("Invalid history link or chronology")
        _check(record, records[-1] if len(records) % 2 else None)
        records.append(record)
        head = _digest(raw)
    if expected is not None and head != expected:
        raise ValueError("Checkpoint mismatch")
    return records, head


def _store(root, records, head, actor, commit, clock, study, state, **fields):
    number = len(records) + 1
    record = Record(
        sequence=number,
        previous=head,
        actor=actor,
        commit=commit,
        at=clock(),
        study=study,
        registration=PINS[study],
        state=state,
        **fields,
    )
    if records and record.at < records[-1].at:
        if state == "STARTED":
            raise ValueError("Clock moved backwards")
        record = record.model_copy(update={"observed_at": record.at, "at": records[-1].at})
    _check(record, records[-1] if len(records) % 2 else None)
    if number == 1:
        root.mkdir(parents=True, exist_ok=False)
    # Exclusive file creation arbitrates competing writers at the same sequence.
    try:
        return _append(root / f"{number:08d}.json", record.model_dump())
    except FileExistsError:
        if record.evidence is not None:
            # Concurrent abandonment won. Keep the losing outcome outside the chain.
            recovery = root.parent / "syn13-conflicts"
            _local(recovery)
            recovery.mkdir(exist_ok=True)
            _append(recovery / f"{head}.json", record.model_dump())
        raise


def holdout(repo, *, opening, completion):
    """Compare separately retained pins with the original linked registry, read-only."""
    if completion != evaluation.COMPLETE:
        raise ValueError("Unexpected completion anchor")
    root = repo / "runs" / "syn3" / walkforward.PIN
    final = json.loads(evaluation._checked(root / "03-complete.json", completion))
    claim = json.loads(evaluation._checked(root / "02-opened.json", opening))
    if (
        final.get("previous") != opening
        or final.get("event") != "COMPLETE"
        or claim.get("event") != "OPENED"
        or claim.get("mode") != "SYNTHETIC_ONLY"
        or final.get("mode") != "SYNTHETIC_ONLY"
    ):
        raise ValueError("Invalid opening chain")
    result = evaluation.evaluate(repo)
    if result["status"] != "DESCRIPTIVE_ONLY":
        raise ValueError("Holdout evidence blocked")
    return dict(
        registration_sha256=walkforward.PIN,
        opening=opening,
        completion=completion,
        source_commit=result["source_commit"],
        evaluation_sha256=_digest(canonical(result)),
    )


def attempt(repo, study, expected, actor, commit, clock):
    root = repo / "runs" / "syn13"
    _local(root)
    if expected == ZERO:
        records, head = [], ZERO
    elif expected:
        records, head = read(root, expected)
    else:
        raise ValueError("Checkpoint required")
    if len(records) % 2:
        raise ValueError("Unfinished attempt")
    head = _store(root, records, head, actor, commit, clock, study, "STARTED")
    records, head = read(root, head)
    try:
        if study == "SYN12":
            result = calibration.run()
            state = "COMPLETED" if result["status"] == "CALIBRATED" else "REVIEW"
        elif study in ("SYN14", "SYN15", "SYN16", "SYN17", "SYN18"):
            if study == "SYN18":
                result = cancel_boundary.run(commit)
            elif study == "SYN17":
                result = reentry.run(commit)
            elif study == "SYN16":
                result = close_intervention.run(commit)
            else:
                result = execution_costs.run(commit, control=study == "SYN15")
            state = "COMPLETED" if result["status"] == "RECONCILED" else "REVIEW"
        else:
            final = repo / "runs" / "syn3" / walkforward.PIN / "03-complete.json"
            opening = json.loads(evaluation._checked(final, evaluation.COMPLETE))["previous"]
            result = holdout(repo, opening=opening, completion=evaluation.COMPLETE)
            state = "COMPLETED"
        evidence = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (KeyboardInterrupt, Exception) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt)
        _store(
            root,
            records,
            head,
            actor,
            commit,
            clock,
            study,
            "ABANDONED" if interrupted else "FAILED",
            reason="INTERRUPTED" if interrupted else "ERROR",
        )
        raise
    return _store(root, records, head, actor, commit, clock, study, state, evidence=evidence)


def abandon(root, expected, actor, commit, clock):
    records, head = read(root, expected)
    if not expected or not len(records) % 2:
        raise ValueError("No unfinished attempt")
    return _store(
        root,
        records,
        head,
        actor,
        commit,
        clock,
        records[-1].study,
        "ABANDONED",
        reason="RECOVERED",
    )


def summary(root, expected=None):
    records, head = read(root, expected)
    if not records:
        raise ValueError("Empty history")
    return dict(
        head=head,
        events=len(records),
        attempts=(len(records) + 1) // 2,
        outcomes=dict(Counter(r.state for r in records[1::2])),
        last_state=records[-1].state,
        before_last_attempt=records[-1 if len(records) % 2 else -2].previous,
        pending=bool(len(records) % 2),
        clock_corrections=sum(r.observed_at is not None for r in records),
    )
