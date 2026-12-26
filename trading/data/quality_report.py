"""Historical quality reports for synthetic candidates and verified M2.5.4 snapshots."""

import argparse
import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

from pydantic import TypeAdapter

from trading.domain import Candle
from trading.domain.encoding import canonical_json

from .history_quality import ArchiveBar, Audit
from .ingestion import Request, _digest, _encode, _minute, _plan, _verified_snapshot
from .upstox_mock import HistoricalMinute

type Rows = tuple[HistoricalMinute | ArchiveBar | Candle, ...]


@dataclass(frozen=True)
class SessionReport:
    trade_date: date
    edition: int
    request_sha256: str
    audit: Audit
    in_snapshot: bool | None = None


@dataclass(frozen=True)
class QualityReport:
    source_id: str
    source_sha256: str
    version: str | None
    scope: str
    sessions: tuple[SessionReport, ...]

    @property
    def status(self):
        statuses = {s.audit.status for s in self.sessions}
        if self.scope == "manifest-only":
            statuses.add("COVERAGE_UNVERIFIED")
        return next(
            k for k in ("BLOCKED", "COVERAGE_UNVERIFIED", "REVIEW", "CLEAN") if k in statuses
        )

    @property
    def coverage(self):
        if self.scope == "manifest-only":
            return "COVERAGE_UNVERIFIED"
        if self.scope == "expected-plan":
            return "INCOMPLETE" if any(not s.in_snapshot for s in self.sessions) else "COMPLETE"
        return None

    def summary(self):
        audits = [s.audit for s in self.sessions]
        return {
            "status": self.status,
            **({"coverage": self.coverage} if self.coverage else {}),
            "sessions": len(audits),
            "session_counts": dict(Counter(a.status for a in audits)),
            "expected_minutes": sum(a.expected_minutes for a in audits),
            "valid_minutes": sum(a.valid_minutes for a in audits),
            "compared": sum(a.compared for a in audits),
            "errors": dict(Counter(f.code for a in audits for f in a.errors)),
            "warnings": dict(Counter(f.code for a in audits for f in a.warnings)),
        }

    def json_bytes(self):
        details = []
        for s in self.sessions:
            row = asdict(s.audit)
            if s.in_snapshot is not None:
                row["in_snapshot"] = s.in_snapshot
            row["as_of"] = s.audit.as_of.isoformat()
            for level in ("errors", "warnings"):
                for finding in row[level]:
                    finding["start"] = finding["start"].isoformat()
            details.append(
                dict(
                    row,
                    trade_date=s.trade_date.isoformat(),
                    edition=s.edition,
                    request_sha256=s.request_sha256,
                    status=s.audit.status,
                )
            )
        return canonical_json(
            dict(
                schema_version=1,
                scope=self.scope,
                version=self.version,
                source_id=self.source_id,
                source_sha256=self.source_sha256,
                summary=self.summary(),
                sessions=details,
            )
        )

    def markdown(self):
        title = "Upstox pilot" if self.scope == "upstox-connectivity" else "Synthetic"
        totals = self.summary()
        coverage = f" | Roster coverage `{self.coverage}`" if self.coverage else ""
        lines = [
            f"# {title} history quality - {self.status}",
            "",
            f"Scope `{self.scope}` | Cutoff `{self.sessions[0].audit.as_of.isoformat()}`{coverage}",
            "",
            f"Source `{self.source_id}` | SHA-256 `{self.source_sha256}`",
            "",
            f"Snapshot `{self.version or 'unpublished'}`",
            "",
            f"**{totals['valid_minutes']} of {totals['expected_minutes']} minutes valid** "
            f"across {len(self.sessions)} instrument days. "
            f"Compared {totals['compared']} aggregate bars.",
            "",
            "| Date | Instrument | Edition | Valid / expected | Status | Errors | Warnings |",
            "|---|---|---:|---:|---|---:|---:|",
        ]
        details = []
        for s in self.sessions:
            a = s.audit
            if s.in_snapshot is False:
                details.append(f"- Missing session | `{a.instrument_id}` | {s.trade_date}")
            lines.append(
                f"| {s.trade_date} | `{a.instrument_id}` | {s.edition} | "
                f"{a.valid_minutes} / {a.expected_minutes} | {a.status} | "
                f"{len(a.errors)} | {len(a.warnings)} |"
            )
            for level, findings in (("Error", a.errors), ("Warning", a.warnings)):
                for f in findings:
                    fields = f" ({', '.join(f.fields)})" if f.fields else ""
                    details.append(
                        f"- {level} `{f.code}` | `{a.instrument_id}` | "
                        f"{f.start.isoformat()} | {f.minutes} min{fields}"
                    )
        if details:
            lines.extend(["", "## Findings", "", *details])
        lines.extend(
            [
                "",
                "Coverage applies only to the stated scope. Retrieval time cannot "
                "establish earlier market availability.",
                "",
            ]
        )
        return "\n".join(lines)


def _report(plan, rows, cutoff, compare, version, scope):
    if set(rows).difference(r.key for r in plan):
        raise ValueError("Unexpected instrument day")
    sessions = []
    for req in plan:
        present = req.key in rows if version is not None else None
        # Evidence for individual minutes cannot substitute for a missing partition.
        check = req.model_copy(update={"gaps": ()}) if present is False else req
        audit = check.audit(rows.get(req.key, ()), cutoff, compare)
        sessions.append(
            SessionReport(
                req.session.trade_date, req.edition, _digest(_encode(req)), audit, present
            )
        )
    source = plan[0].source
    return QualityReport(source.source_id, source.source_sha256, version, scope, tuple(sessions))


def candidate_report(
    requests: tuple[Request, ...],
    rows: Mapping[tuple[date, str], Rows],
    *,
    as_of: datetime,
    compare: tuple[int, ...] = (),
) -> QualityReport:
    """Audit the expected plan, including requested instrument days with no rows."""
    return _report(_plan(requests, as_of), rows, as_of, compare, None, "candidate-plan")


def snapshot_report(
    root: Path, version: str, *, expected: tuple[Request, ...] | None = None
) -> QualityReport:
    """Verify the pinned archive. An independent plan can expose omitted sessions."""
    snapshot, tables = _verified_snapshot(root, version)
    actual = tuple(p.request for p in snapshot.parts)
    plan = actual if expected is None else _plan(expected, snapshot.as_of)
    by_key = {r.key: r for r in plan}
    if any(by_key.get(r.key) != r for r in actual):
        raise ValueError("Snapshot differs from expected requests")
    rows = {r.key: tuple(map(_minute, t.to_pylist())) for r, t in zip(actual, tables, strict=True)}
    scope = "manifest-only" if expected is None else "expected-plan"
    return _report(plan, rows, snapshot.as_of, (), version, scope)


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate roster field")
    return record


def _expected(path: Path) -> tuple[Request, ...]:
    raw = path.read_bytes()
    # Reject ambiguous duplicate fields before validating strict JSON dates and tuples.
    json.loads(raw, object_pairs_hook=_unique_fields)
    return TypeAdapter(tuple[Request, ...]).validate_json(raw, strict=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("version")
    parser.add_argument(
        "--expected", type=Path, help="Independent JSON array of ingestion requests"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        expected = _expected(args.expected) if args.expected is not None else None
    except (OSError, ValueError, RecursionError):
        parser.error("Cannot read expected roster. Supply a JSON array of valid requests.")
    try:
        report = snapshot_report(args.root, args.version, expected=expected)
    except (OSError, ValueError, ArithmeticError):
        parser.error("Cannot verify snapshot. Check archive integrity and expected requests.")
    print(report.json_bytes().decode() if args.json else report.markdown(), end="")
    return {"CLEAN": 0, "REVIEW": 1, "COVERAGE_UNVERIFIED": 1, "BLOCKED": 2}[report.status]


if __name__ == "__main__":
    raise SystemExit(main())
