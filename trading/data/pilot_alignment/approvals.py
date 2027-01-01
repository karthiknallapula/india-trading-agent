"""Private approval verification. Trust pins come from outside the submitted record."""

import re
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field

from trading.domain.common import Identifier, Model, NonEmpty, Sha256, UtcTimestamp
from trading.domain.encoding import canonical_json

from .. import private_store
from . import decision as d
from . import review

STORE = ("private-approvals", ".ita-proof", 32_000_000)
Role = Literal["policy", "freeze", "reviewer", "owner"]


class Inputs(Model):
    baseline: Sha256
    snapshot: Sha256
    native: Sha256 | None = None
    sha256: Sha256 | None = None
    basis_sha256: Sha256 | None = None
    session_sha256: Sha256 | None = None
    intraday_sha256: Sha256 | None = None
    nse_summary: Sha256 | None = None
    daily_reference: Sha256 | None = None
    volume_reference: Sha256 | None = None


def _file_pin(path):
    _check(not path.is_symlink() and path.is_file())
    with path.open("rb") as stream:
        raw = stream.read(4 * 1024**2 + 1)
    _check(0 < len(raw) <= 4 * 1024**2)
    return sha256(raw).hexdigest()


def inventory(report_name: str, **references) -> Inputs:
    """Bind explicit archive pins and input bytes across local path changes."""
    _check(re.fullmatch(r"pilot-[0-9a-f]{32}\.json", report_name))
    baseline = private_store.directory("private-history").parent / report_name
    for name, pin in (
        ("directory", "sha256"),
        ("session_evidence", "session_sha256"),
        ("intraday", "intraday_sha256"),
    ):
        _check((references.pop(name, None) is None) == (references.get(pin) is None))
    for name in ("nse_summary", "daily_reference", "volume_reference"):
        if references.get(name) is not None:
            references[name] = _file_pin(Path(references[name]))
    return Inputs(baseline=_file_pin(baseline), **references)


class _Right(Model):
    input_pin: Sha256
    provider: NonEmpty
    terms_digest: Sha256
    entitlement: NonEmpty
    retrieved_at: UtcTimestamp
    permitted_processing: Literal["PRIVATE_ENGINEERING", "PRIVATE_AND_INDEPENDENT"]
    storage: Literal["PRIVATE_LOCAL"]


class InputRights(_Right):
    retain_until: UtcTimestamp
    delete_by: UtcTimestamp


class OpenEndedRights(_Right):
    """Explicit documented permission for Scope A, never inferred from absent dates."""

    retention: Literal["DOCUMENTED_OPEN_ENDED"]
    retention_clause: NonEmpty
    deletion_conditions: NonEmpty
    permitted_processing: Literal["PRIVATE_ENGINEERING"]


class RightsRecord(Model):
    entries: Annotated[tuple[InputRights | OpenEndedRights, ...], Field(min_length=1)]


def current_right(row, cutoff, now, scope):
    if not row.retrieved_at <= cutoff <= now:
        return False
    if isinstance(row, OpenEndedRights):
        return scope == "A"
    return now < row.retain_until <= row.delete_by and (
        scope == "A" or row.permitted_processing == "PRIVATE_AND_INDEPENDENT"
    )


def input_pins(inputs: Inputs, history: str):
    return {history, *(v for v in inputs.model_dump().values() if isinstance(v, str))}


class Principal(Model):
    identity: Identifier
    public_key: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    valid_from: UtcTimestamp
    valid_until: UtcTimestamp


class Statement(Model):
    role: Role
    receipt: d.Receipt
    # B countersigns the exact signed reviewer receipt, including its timestamp.
    countersigns: Sha256 | None = None

    def message(self) -> bytes:
        return b"ITA/M2.5.6C/receipt/v1\n" + canonical_json(self.model_dump(mode="json"))


class Signed(Model):
    statement: Statement
    signature: Annotated[str, Field(pattern=r"^[a-f0-9]{128}$")]


class Trust(Model):
    """Authenticated current snapshot of checked evidence and authorized signers."""

    issued_at: UtcTimestamp
    expires_at: UtcTimestamp
    assessment: Sha256
    verified_checks: dict[Identifier, Sha256]
    owner: Principal
    reviewer: Principal | None = None
    receipts: dict[Role, Sha256]
    revoked: tuple[Sha256, ...]


def retain(data: bytes) -> str:
    """Retain an authorized proof locally. Storage confers no trust."""
    if not data:
        raise ValueError("Empty proof")
    return private_store.publish(data, *STORE)


def _check(condition):
    if not condition:
        raise ValueError("Unverified private assessment")


def _read(pin, model):
    raw = private_store.read(pin, *STORE)
    value = model.model_validate_json(raw)
    # Reject duplicate keys, implicit defaults and noncanonical representations.
    _check(raw == canonical_json(value.model_dump(mode="json")))
    return value


class _Local:
    def __init__(self, trust_pin, revision, record, now):
        trust = _read(trust_pin, Trust)
        _check(trust.issued_at <= now < trust.expires_at)
        _check(trust.assessment == d.pin_of(record))
        with d.gate("REVISION"):
            _check(
                record.plan.revision == revision and record.plan.code_digest == d.source_digest()
            )
        with d.gate("ROLES"):
            self._roles(record, trust)
        self.trust = trust
        self.revoked = set(trust.revoked)
        self._current(
            trust_pin,
            trust.assessment,
            record.index,
            record.plan.policy,
            d.pin_of(record.plan),
            record.diagnostic,
            record.plan.history,
        )

    @staticmethod
    def _roles(record, trust):
        roles = {"policy", "freeze", "owner"}
        if record.plan.scope == "B":
            roles.add("reviewer")
            _check(trust.reviewer is not None and trust.reviewer.identity == record.plan.reviewer)
            _check(trust.reviewer.identity != trust.owner.identity)
            _check(trust.reviewer.public_key != trust.owner.public_key)
        else:
            _check(trust.reviewer is None)
        _check(trust.receipts.keys() == roles)

    def _current(self, *pins):
        if not self.revoked.isdisjoint(pins):
            raise d.Blocked("REVOKED")

    def receipt(self, role, pin, now):
        trust = self.trust
        expected = trust.reviewer if role == "reviewer" else trust.owner
        proof = trust.receipts[role]
        self._current(pin, proof, expected.public_key)
        signed = _read(proof, Signed)
        statement = signed.statement
        receipt = statement.receipt
        _check(
            statement.role == role and receipt.pin == pin and receipt.identity == expected.identity
        )
        _check(expected.valid_from <= receipt.at <= trust.issued_at <= now < expected.valid_until)
        parent = trust.receipts.get("reviewer") if role == "owner" else None
        _check(statement.countersigns == parent)
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(expected.public_key))
        key.verify(bytes.fromhex(signed.signature), statement.message())
        return receipt

    def _rights(self, plan, index, now):
        _check(index.rights == index.checks["DATA_RIGHTS_AND_RETENTION"])
        self._current(index.rights, plan.inputs)
        inputs = _read(plan.inputs, Inputs)
        expected = input_pins(inputs, plan.history)
        self._current(*expected)
        rights = _read(index.rights, RightsRecord)
        _check(len(rights.entries) == len(expected))
        _check({row.input_pin for row in rights.entries} == expected)
        for row in rights.entries:
            _check(current_right(row, plan.cutoff, now, plan.scope))
            self._current(row.terms_digest)
            _check(private_store.read(row.terms_digest, *STORE))

    def evidence(self, record, now):
        _check(self.trust.assessment == d.pin_of(record))
        index = _read(record.index, d.Evidence)
        _check(now < index.valid_until)
        _check(index.plan == d.pin_of(record.plan) and index.diagnostic == record.diagnostic)
        with d.gate("CHECKS"):
            _check(index.checks == self.trust.verified_checks)
            _check({"DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY"} <= index.checks.keys())
        with d.gate("RIGHTS"):
            self._rights(record.plan, index, now)
        p = record.plan
        pins = {
            p.inputs,
            p.definitions,
            p.exclusions,
            index.details,
            index.originals,
            index.rights,
            index.transformations,
            index.primary_upstream,
            *index.checks.values(),
        }
        if p.scope == "B":
            _check(index.reference_upstream is not None)
            pins.add(index.reference_upstream)
        else:
            _check(index.reference_upstream is None)
        for group in record.groups:
            pins.update((group.affected_keys, group.evidence))
            if group.isolation:
                pins.add(group.isolation)
        pins.update(row.definition for row in record.rounded)
        self._current(*pins, *index.groups, *index.rounded)
        for pin in pins:
            _check(private_store.read(pin, *STORE))
        return index


def assess(
    record_pin: str, report_name: str, *, trust_pin: str, revision: str, now: datetime, **references
) -> d.Decision:
    """Reproduce the pinned pilot locally and verify approvals. Never accept supplied results."""
    try:
        with d.gate("RECORD"):
            record = _read(record_pin, d.Record)
            p = record.plan
            _check(p.policy == d.POLICY and p.roster == d.ROSTER)
        with d.gate("CHRONOLOGY"):
            _check(now.utcoffset() is not None and p.frozen_at < p.cutoff <= now)
        with d.gate("TRUST"):
            verifier = _Local(trust_pin, revision, record, now)

        # Check the signed chain and permissions before opening the history archive.
        def receipt(role, target):
            with d.gate(d.RECEIPTS[role]):
                return verifier.receipt(role, target, now)

        policy = receipt("policy", p.policy)
        freeze = receipt("freeze", d.pin_of(p))
        reviewer = receipt("reviewer", record_pin) if p.scope == "B" else None
        owner = receipt("owner", record_pin)
        with d.gate("CHRONOLOGY"):
            _check(policy.at <= freeze.at == p.frozen_at)
            _check(p.cutoff <= (reviewer.at if reviewer else owner.at) <= owner.at)
        with d.gate("EVIDENCE"):
            index = verifier.evidence(record, now)
        with d.gate("INPUTS"):
            inputs = _read(p.inputs, Inputs)
            _check(inputs == inventory(report_name, **references))
            _check((p.scope == "B") == (inputs.intraday_sha256 is not None))
        with d.gate("REPRODUCTION"):
            report, details = review(
                report_name,
                p.cutoff,
                history=p.history,
                readiness=True,
                include_details=True,
                **references,
            )
        with d.gate("DETAILS"):
            _check(index.details == d.digest(details))
        with d.gate("INPUTS"):
            _check(inputs == inventory(report_name, **references))
        return d.decide(record, report, now, verifier)
    except d.Blocked as exc:
        return d.Decision(status="BLOCKED", reason=exc.reason)
    except Exception:
        return d.Decision(status="BLOCKED", reason="INTERNAL")
