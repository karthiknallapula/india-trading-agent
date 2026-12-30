"""M2.5.6B. Offline decisions over a fresh diagnostic and separately verified evidence."""

from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Protocol

from cryptography.exceptions import InvalidSignature
from pydantic import Field, model_validator

from trading.domain.common import Identifier, Model, NonEmpty, PositiveCount, Sha256, UtcTimestamp
from trading.domain.encoding import canonical_json

from ..analytics_reader.__main__ import SAMPLE
from ..connectivity.scope import DAYS

POLICY = "6e8a67895c104aa040805ba983eebc3ff2f5f7875003fdb6c5cb8e24296b5ec7"


def digest(value):
    return sha256(canonical_json(value)).hexdigest()


ROSTER = "a593dfde2439c559cd8bf3be0a2ce9928f7efc51ac085e006ba3cd3d1f82b65b"
# Each entry is classified once, in A/B order. Checked against the frozen standard.
REGISTER = {
    ("Required", "Required"): {"DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY"},
    ("Deferred", "Required"): {
        "INDEPENDENT_ACCEPTANCE",
        "INDEPENDENT_INTRADAY_COMPARISON",
        "CORPORATE_ACTION_AND_ADJUSTMENT_REVIEW",
        "DATED_INSTRUMENT_AND_SESSION_COVERAGE",
        "RAW_PRICE_BASIS",
        "ACTUAL_SESSION_INTERRUPTION_REVIEW",
        "DAILY_COMPARISON_MISSING",
        "NATIVE_FIVE_MISSING",
        "VOLUME_REVIEW_MISSING",
    },
    ("Deferred", "Correct"): {
        "INTRADAY_REFERENCE_INCOMPLETE",
        "INTRADAY_REFERENCE_CONFLICT",
        "TICK_CHECK_INCOMPLETE",
        "OFF_TICK_PRICES",
        "DAILY_COMPARISON_CONFLICT",
        "SESSION_QUANTITY_CONFLICT",
    },
    ("Limited", "Limited"): {
        "POINT_IN_TIME_AVAILABILITY",
        "LATE_REFERENCES",
        "VOLUME_WARNING_REVIEW",
        "PARTIAL_AFTER_CLOSE_COVERAGE",
    },
    ("Correct", "Correct"): {"NATIVE_FIVE_CONFLICT"},
    ("Deferred", "Limited"): {"SESSION_VOLUME_ATTRIBUTION"},
    ("Limited", "Correct"): {"AFTER_CLOSE_CONFLICT"},
}
RULES = {code: pair for pair, codes in REGISTER.items() for code in codes}
COMMON = {"ORIGINALS_AND_TRANSFORMS", "FROZEN_GRID_AND_OHLCV", "EXCLUSIONS_AND_WARNINGS"}
INDEPENDENT = {
    "UNSEEN_INDEPENDENT_UPSTREAM",
    "EQUIVALENT_RAW_MINUTES",
    "DAILY_DEFINITIONS_AND_BOUNDS",
    "PHASE_QUANTITIES",
    "SENSITIVITY",
    "REVIEWER_ACCESS_AND_INDEPENDENCE",
}


def source_digest():
    """Bind the on-disk trading package, independent of absolute path and checkout EOL."""
    root = Path(__file__).resolve().parents[2]
    files = {}
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        if path.is_symlink():
            raise ValueError("Unpinned source link")
        files[path.relative_to(root).as_posix()] = sha256(
            path.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
    if "data/pilot_alignment/decision.py" not in files:
        raise ValueError("Missing package sources")
    return digest(files)


class Plan(Model):
    code_digest: Sha256
    policy: Sha256
    roster: Sha256
    history: Sha256
    inputs: Sha256
    definitions: Sha256
    exclusions: Sha256
    revision: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    purpose: Literal["ENGINEERING", "RETROSPECTIVE"]
    scope: Literal["A", "B"]
    reviewer: Identifier | None = None
    frozen_at: UtcTimestamp
    cutoff: UtcTimestamp


class Group(Model):
    codes: Annotated[tuple[Identifier, ...], Field(min_length=1)]
    action: Literal["RESOLVE", "EXCLUDE", "DEFER"]
    affected_keys: Sha256
    evidence: Sha256
    reason: NonEmpty
    isolation: Sha256 | None = None
    prohibited: NonEmpty | None = None


class RoundedSummary(Model):
    """Daily statistic in exact nonnegative publisher units, never a raw field."""

    definition: Sha256
    numerator: Annotated[int, Field(ge=0)]
    denominator: PositiveCount
    ties: Literal["HALF_UP", "HALF_EVEN"]
    published: Annotated[int, Field(ge=0)]

    def agrees(self):
        whole, remainder = divmod(self.numerator, self.denominator)
        up = 2 * remainder > self.denominator or (
            2 * remainder == self.denominator and (self.ties == "HALF_UP" or whole % 2 == 1)
        )
        return whole + int(up) == self.published


class Record(Model):
    plan: Plan
    diagnostic: Sha256
    index: Sha256
    groups: tuple[Group, ...]
    rounded: tuple[RoundedSummary, ...] = ()


class Receipt(Model):
    identity: Identifier
    pin: Sha256
    at: UtcTimestamp


class Evidence(Model):
    """Verified index projection returned by a trusted adapter, separate from submissions."""

    plan: Sha256
    diagnostic: Sha256
    details: Sha256
    originals: Sha256
    rights: Sha256
    transformations: Sha256
    primary_upstream: Sha256
    reference_upstream: Sha256 | None = None
    valid_until: UtcTimestamp
    checks: dict[Identifier, Sha256]
    groups: tuple[Sha256, ...]
    rounded: tuple[Sha256, ...] = ()


def pin_of(model: Model):
    return digest(model.model_dump(mode="json"))


class Verifier(Protocol):
    """Trusted caller boundary. Never construct from the submitted decision record."""

    def receipt(self, role: str, pin: str, now: datetime) -> Receipt:
        """Authenticate a current, unrevoked role and dated signature or freeze log."""
        ...

    def evidence(self, record: Record, now: datetime) -> Evidence:
        """Recheck originals, rights, current pins, dispositions and indexed proof.

        Raise on stale, unbound or contradictory evidence. Return only verified checks.
        """
        ...


Reason = Literal[
    "RECORD",
    "TRUST",
    "REVISION",
    "ROLES",
    "REVOKED",
    "RECEIPT_POLICY",
    "RECEIPT_FREEZE",
    "RECEIPT_REVIEWER",
    "RECEIPT_OWNER",
    "CHRONOLOGY",
    "EVIDENCE",
    "INPUTS",
    "REPRODUCTION",
    "DIAGNOSTIC",
    "NATIVE_FIVE",
    "DISPOSITIONS",
    "ROUNDED",
    "CHECKS",
    "INDEPENDENCE",
    "INTERNAL",
    "DETAILS",
    "RIGHTS",
]
RECEIPTS = {
    "policy": "RECEIPT_POLICY",
    "freeze": "RECEIPT_FREEZE",
    "reviewer": "RECEIPT_REVIEWER",
    "owner": "RECEIPT_OWNER",
}


class Blocked(Exception):
    def __init__(self, reason: Reason):
        self.reason = reason


@contextmanager
def gate(reason: Reason):
    """Translate expected input failures only. Never propagate private messages."""
    try:
        yield
    except (ValueError, OSError, InvalidSignature) as exc:
        raise Blocked(reason) from exc


class Decision(Model):
    reason: Reason | None = None

    @model_validator(mode="after")
    def validate_reason(self):
        if (self.status == "BLOCKED") != (self.reason is not None):
            raise ValueError("Inconsistent reason")
        return self

    status: Literal["BLOCKED", "SINGLE_SOURCE_REVIEWED", "ACCEPTED_WITH_LIMITATIONS"]
    dataset: Literal["BLOCKED", "ACCEPTED_WITH_LIMITATIONS"] = "BLOCKED"
    assessment: Sha256 | None = None
    deferred: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    independent_minutes: int = 0
    retrospective_only: Literal[True] = True
    m3_release: Literal[False] = False
    trading: Literal[False] = False


def _require(ok):
    if not ok:
        raise ValueError("Unverified decision")


def _matches(section, **expected):
    for key, value in expected.items():
        _require(type(section[key]) is type(value) and section[key] == value)


MANDATORY = {
    "DATA_RIGHTS_AND_RETENTION",
    "SOURCE_AUTHENTICITY",
    "POINT_IN_TIME_AVAILABILITY",
    "INDEPENDENT_ACCEPTANCE",
    "INDEPENDENT_INTRADAY_COMPARISON",
    "CORPORATE_ACTION_AND_ADJUSTMENT_REVIEW",
    "SESSION_VOLUME_ATTRIBUTION",
}


def _diagnostic(report, plan):
    _matches(
        report,
        schema_version=1,
        scope="upstox-fixed-pilot-readiness",
        first_day=str(DAYS[0]),
        last_day=str(DAYS[-1]),
        status="BLOCKED",
        accepted=False,
        retrospective_only=True,
        independent_minutes_compared=0,
        reviewed_at=plan.cutoff.isoformat(),
    )
    coverage = report["coverage"]
    _matches(
        coverage,
        instrument_days=25,
        regular_minutes=9375,
        five_minute_bars=1875,
        volume_conserved=True,
        baseline_match=True,
    )
    codes = report["blockers"]
    _require(type(codes) is list and len(codes) == len(set(codes)) and set(codes) <= RULES.keys())
    _require(MANDATORY <= set(codes))
    for field, maximum in (("excluded_minutes", 250), ("volume_warnings", 9375)):
        _require(type(coverage[field]) is int and 0 <= coverage[field] <= maximum)
    _require(("PARTIAL_AFTER_CLOSE_COVERAGE" in codes) == (coverage["excluded_minutes"] < 250))
    _require(("VOLUME_WARNING_REVIEW" in codes) == bool(coverage["volume_warnings"]))
    native = report["same_provider"]
    missing = native["status"] == "NOT_CHECKED"
    _require(("NATIVE_FIVE_MISSING" in codes) == missing)
    if not missing:
        _matches(native, matched=1875, missing=0, mismatched=0)
        _require(native["status"] == native["after_close_status"] in {"REVIEW", "BLOCKED"})
        _require(("AFTER_CLOSE_CONFLICT" in codes) == (native["after_close_status"] == "BLOCKED"))
    if plan.scope == "B":
        with gate("NATIVE_FIVE"):
            _matches(native, status="REVIEW", after_close_status="REVIEW")
        _matches(
            report["alignment"],
            status="REVIEW",
            reference_days=25,
            checked_prices=37500,
            off_tick={},
            evidence_gaps={},
        )
        _matches(
            report["intraday_reference"],
            status="REVIEW",
            source_kind="PUBLIC_REFERENCE",
            independence="UNVERIFIED",
            compared=9375,
            matched=9375,
            missing=0,
            mismatched=0,
            field_mismatches={},
        )
        _matches(
            report["daily"],
            status="REVIEW",
            records=25,
            volume_status="REVIEW",
            signals_evaluated=False,
        )
    if plan.scope == "A":
        _matches(report["intraday_reference"], status="NOT_CHECKED")
    return set(codes)


def _actions(record, codes):
    b = record.plan.scope == "B"
    if not b:
        _require(codes.isdisjoint({"DAILY_COMPARISON_CONFLICT", "SESSION_QUANTITY_CONFLICT"}))
    actions = {}
    for group in record.groups:
        for code in group.codes:
            _require(code in codes and code not in actions)
            kind = RULES[code][int(b)]
            allowed = {
                "Required": {"RESOLVE"},
                "Deferred": {"DEFER"},
                "Limited": {"EXCLUDE", "RESOLVE"},
                "Correct": set(),
            }
            _require(group.action in allowed[kind])
            if group.action == "EXCLUDE":
                _require(group.isolation and group.prohibited)
            actions[code] = group.action
    _require(actions.keys() == codes)
    _require(actions["POINT_IN_TIME_AVAILABILITY"] == "EXCLUDE")
    for code in ("PARTIAL_AFTER_CLOSE_COVERAGE", "AFTER_CLOSE_CONFLICT"):
        if code in codes:
            _require(actions[code] == "EXCLUDE")
    return actions


def decide(record: Record, report: dict, now: datetime, verifier: Verifier | None = None):
    """Pass the freshly reproduced readiness.summarize result, never an edited projection."""
    try:
        with gate("RECORD"):
            record = Record.model_validate(record)
            p = record.plan
            b = p.scope == "B"
            _require(p.policy == POLICY and p.roster == ROSTER)
            _require(ROSTER == digest({"symbols": SAMPLE, "days": list(map(str, DAYS))}))
            _require(b == (p.purpose == "RETROSPECTIVE"))
        with gate("ROLES"):
            _require(b == (p.reviewer is not None))
        with gate("TRUST"):
            _require(verifier is not None)
        with gate("CHRONOLOGY"):
            _require(now.utcoffset() is not None)
            now = now.astimezone(UTC)
            _require(p.frozen_at < p.cutoff <= now)
        with gate("REVISION"):
            _require(p.code_digest == source_digest())
        with gate("DIAGNOSTIC"):
            _require(record.diagnostic == digest(report))
            try:
                codes = _diagnostic(report, p)
            except (KeyError, TypeError) as exc:
                raise Blocked("DIAGNOSTIC") from exc
        with gate("DISPOSITIONS"):
            actions = _actions(record, codes)
            if b and actions["SESSION_VOLUME_ATTRIBUTION"] == "RESOLVE":
                _matches(report["daily"], session_records=25)
        with gate("ROUNDED"):
            _require(not record.rounded or b)
            _require(all(row.agrees() for row in record.rounded))
        pin = pin_of(record)

        def verify(role, target):
            with gate(RECEIPTS[role]):
                receipt = Receipt.model_validate(verifier.receipt(role, target, now))
                _require(receipt.pin == target)
                return receipt

        policy = verify("policy", POLICY)
        freeze = verify("freeze", pin_of(p))
        with gate("CHRONOLOGY"):
            _require(policy.at <= freeze.at == p.frozen_at)
        needed = COMMON | {c for c, r in RULES.items() if r[int(b)] == "Required"}
        if b:
            needed |= INDEPENDENT
        if record.rounded:
            needed.add("PUBLISHED_ROUNDING_DEFINITIONS")
        with gate("EVIDENCE"):
            index = Evidence.model_validate(verifier.evidence(record, now))
            _require(pin_of(index) == record.index and index.plan == pin_of(p))
            _require(index.diagnostic == record.diagnostic and now < index.valid_until)
            _require(index.groups == tuple(map(pin_of, record.groups)))
            _require(index.rounded == tuple(map(pin_of, record.rounded)))
        with gate("CHECKS"):
            _require(needed <= index.checks.keys())
        earliest = p.cutoff
        if b:
            with gate("INDEPENDENCE"):
                _require(index.reference_upstream not in (None, index.primary_upstream))
            reviewer = verify("reviewer", pin)
            with gate("ROLES"):
                _require(reviewer.identity == p.reviewer and reviewer.identity != policy.identity)
            with gate("CHRONOLOGY"):
                _require(earliest <= reviewer.at <= now)
            earliest = reviewer.at
        owner = verify("owner", pin)
        with gate("ROLES"):
            _require(owner.identity == policy.identity)
        with gate("CHRONOLOGY"):
            _require(earliest <= owner.at <= now)
        return Decision(
            status="ACCEPTED_WITH_LIMITATIONS" if b else "SINGLE_SOURCE_REVIEWED",
            dataset="ACCEPTED_WITH_LIMITATIONS" if b else "BLOCKED",
            assessment=pin,
            independent_minutes=9375 if b else 0,
            deferred=tuple(
                sorted(
                    c
                    for c, pair in RULES.items()
                    if not b and pair[0] == "Deferred" and (c in codes or pair[1] == "Required")
                )
            ),
            excluded=tuple(sorted(c for c, a in actions.items() if a == "EXCLUDE")),
        )
    except Blocked as exc:
        return Decision(status="BLOCKED", reason=exc.reason)
    except Exception:
        return Decision(status="BLOCKED", reason="INTERNAL")
