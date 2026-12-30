"""Private approval verification. Trust pins come from outside the submitted record."""

import re
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field

from trading.domain.common import Identifier, Model, Sha256, UtcTimestamp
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
        _check(trust.assessment == d.pin_of(record) and record.plan.revision == revision)
        roles = {"policy", "freeze", "owner"}
        if record.plan.scope == "B":
            roles.add("reviewer")
            _check(trust.reviewer is not None and trust.reviewer.identity == record.plan.reviewer)
            _check(trust.reviewer.identity != trust.owner.identity)
            _check(trust.reviewer.public_key != trust.owner.public_key)
        else:
            _check(trust.reviewer is None)
        _check(trust.receipts.keys() == roles)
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

    def _current(self, *pins):
        _check(self.revoked.isdisjoint(pins))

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

    def evidence(self, record, now):
        _check(self.trust.assessment == d.pin_of(record))
        index = _read(record.index, d.Evidence)
        _check(now < index.valid_until and index.checks == self.trust.verified_checks)
        _check(index.plan == d.pin_of(record.plan) and index.diagnostic == record.diagnostic)
        _check({"DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY"} <= index.checks.keys())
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
        record = _read(record_pin, d.Record)
        verifier = _Local(trust_pin, revision, record, now)
        p = record.plan
        # Authenticate authorizations and check retention before reading the archive.
        policy = verifier.receipt("policy", p.policy, now)
        freeze = verifier.receipt("freeze", d.pin_of(p), now)
        _check(policy.at <= freeze.at == p.frozen_at < p.cutoff <= now)
        if p.scope == "B":
            verifier.receipt("reviewer", record_pin, now)
        verifier.receipt("owner", record_pin, now)
        verifier.evidence(record, now)
        inputs = _read(p.inputs, Inputs)
        verifier._current(*(v for v in inputs.model_dump().values() if isinstance(v, str)))
        _check(inputs == inventory(report_name, **references))
        _check((p.scope == "B") == (inputs.intraday_sha256 is not None))
        report = review(report_name, p.cutoff, history=p.history, readiness=True, **references)
        _check(inputs == inventory(report_name, **references))
        return d.decide(record, report, now, verifier)
    except Exception:
        # Paths, signatures and provider details must never enter diagnostics.
        return d.Decision(status="BLOCKED")
