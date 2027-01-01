"""Ephemeral test signers only. Exercise real file validation and receipt verification."""

import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_pilot_alignment import local, retained  # noqa: F401
from test_pilot_decision import DAY, NOW, PIN, Synthetic

from trading.data import private_store
from trading.data.pilot_alignment import approvals as a
from trading.data.pilot_alignment import decision as d
from trading.data.pilot_review.baseline import single_snapshot
from trading.domain.encoding import canonical_json


def save(model):
    return a.retain(canonical_json(model.model_dump(mode="json")))


def rights_record(inputs, history):
    terms = a.retain(b"test terms")
    return a.RightsRecord(
        entries=tuple(
            a.InputRights(
                input_pin=pin,
                provider="fixture",
                terms_digest=terms,
                entitlement="synthetic only",
                retrieved_at=NOW - 4 * DAY,
                permitted_processing="PRIVATE_AND_INDEPENDENT",
                storage="PRIVATE_LOCAL",
                retain_until=NOW + DAY,
                delete_by=NOW + 2 * DAY,
            )
            for pin in sorted(a.input_pins(inputs, history))
        )
    )


def build(
    name, history, refs, b, report, *, same=False, unbound=False, details=None, change_rights=None
):
    inputs = a.inventory(name, **refs)
    rights = rights_record(inputs, history)
    if change_rights:
        rights = change_rights(rights)
    rights_pin = save(rights)
    proof = a.retain(b"synthetic supporting document")
    example = Synthetic(b, report=report)
    plan = example.record.plan.model_copy(
        update=dict(
            history=history,
            inputs=save(inputs),
            definitions=proof,
            exclusions=proof,
        )
    )
    groups = tuple(
        g.model_copy(update=dict(affected_keys=proof, evidence=proof, isolation=proof))
        for g in example.record.groups
    )
    index = example.index.model_copy(
        update=dict(
            plan=d.pin_of(plan),
            groups=tuple(map(d.pin_of, groups)),
            checks={c: proof for c in example.index.checks}
            | {"DATA_RIGHTS_AND_RETENTION": rights_pin},
            rights=rights_pin,
            details=a.retain(canonical_json(details or {"test": True})),
            originals=proof,
            transformations=proof,
            primary_upstream=proof,
            reference_upstream=a.retain(b"separate construction") if b else None,
        )
    )
    record = d.Record(plan=plan, index=save(index), groups=groups, diagnostic=d.digest(report))
    target = save(record)
    owner = Ed25519PrivateKey.generate()
    reviewer = owner if same else Ed25519PrivateKey.generate()

    def principal(identity, key):
        return a.Principal(
            identity=identity,
            public_key=key.public_key().public_bytes_raw().hex(),
            valid_from=NOW - 5 * DAY,
            valid_until=NOW + DAY,
        )

    receipts = {}
    for role, r in example.receipts.items():
        pin = {"freeze": d.pin_of(plan), "policy": d.POLICY}.get(role, target)
        parent = receipts.get("reviewer") if role == "owner" and not unbound else None
        statement = a.Statement(
            role=role, receipt=r.model_copy(update=dict(pin=pin)), countersigns=parent
        )
        signer = reviewer if role == "reviewer" else owner
        receipts[role] = save(
            a.Signed(statement=statement, signature=signer.sign(statement.message()).hex())
        )
    trust = a.Trust(
        issued_at=NOW,
        expires_at=NOW + DAY,
        assessment=target,
        verified_checks=index.checks,
        owner=principal("owner", owner),
        reviewer=principal("reviewer", reviewer) if b else None,
        receipts=receipts,
        revoked=(),
    )
    return record, trust, proof


def open_ended(record):
    first, *rest = record.entries
    row = a.OpenEndedRights(
        **(
            first.model_dump(exclude={"retain_until", "delete_by"})
            | {
                "permitted_processing": "PRIVATE_ENGINEERING",
                "retention": "DOCUMENTED_OPEN_ENDED",
                "retention_clause": "synthetic clause",
                "deletion_conditions": "on revocation",
            }
        )
    )
    return a.RightsRecord(entries=(row, *rest))


@pytest.mark.parametrize("change", [None, open_ended])
def test_real_offline_reproduction(local, change):  # noqa: F811
    name, history = local
    refs = dict(snapshot=single_snapshot())
    report, details = a.review(
        name, NOW - 2 * DAY, history=history, readiness=True, include_details=True, **refs
    )
    record, trust, _ = build(
        name, history, refs, False, report, details=details, change_rights=change
    )
    result = a.assess(
        d.pin_of(record),
        name,
        trust_pin=save(trust),
        revision=record.plan.revision,
        now=NOW,
        **refs,
    )
    assert result.status == "SINGLE_SOURCE_REVIEWED"
    assert result.dataset == "BLOCKED" and result.independent_minutes == 0


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    name = "pilot-" + "0" * 32 + ".json"
    root = private_store.directory(a.STORE[0], create=True)
    (root.parent / name).write_bytes(b"baseline")
    refs = dict(
        snapshot="c" * 64, native="d" * 64, intraday=tmp_path / "manifest", intraday_sha256="e" * 64
    )
    report = Synthetic(True).report
    monkeypatch.setattr(a, "review", lambda *args, **kw: (report, {"test": True}))

    def run(**options):
        record, trust, proof = build(name, PIN, refs, True, report, **options)

        def check(authorization=trust, revision=record.plan.revision, **changes):
            return a.assess(
                d.pin_of(record),
                name,
                trust_pin=save(authorization),
                revision=revision,
                now=NOW,
                **(refs | changes),
            )

        return check, trust, proof, root

    return run


def test_scope_b_rejects_open_ended(sample):
    check, *_ = sample(change_rights=open_ended)
    assert check().reason == "RIGHTS"


def test_countersignature(sample):
    check, trust, _, _ = sample()
    assert check().status == "ACCEPTED_WITH_LIMITATIONS"
    assert sample(same=True)[0]().reason == "ROLES"
    assert sample(unbound=True)[0]().reason == "RECEIPT_OWNER"
    assert check(revision="9" * 40).reason == "REVISION"
    assert check(snapshot="9" * 64).reason == "INPUTS"
    assert check(native="auto").reason == "INPUTS"
    assert check(trust.model_copy(update={"expires_at": NOW})).reason == "TRUST"
    assert check(trust.model_copy(update={"issued_at": NOW + DAY})).reason == "TRUST"
    assert check(trust.model_copy(update={"assessment": PIN})).reason == "TRUST"


def test_changed_proof_or_revocation(sample):
    check, trust, proof, root = sample()
    for pin in (
        proof,
        trust.assessment,
        trust.owner.public_key,
        trust.reviewer.public_key,
        *trust.receipts.values(),
    ):
        assert check(trust.model_copy(update={"revoked": (pin,)})).reason == "REVOKED"
    (root / (proof + ".ita-proof")).write_bytes(b"different")
    assert check().reason == "EVIDENCE"


def test_incorrect_signature_and_noncanonical_data(sample, capsys):
    check, trust, _, root = sample()
    for role, pin in trust.receipts.items():
        raw = (root / (pin + ".ita-proof")).read_bytes()
        altered = json.loads(raw)
        altered["signature"] = "00" * 64
        for data in (canonical_json(altered), raw + b" ", b"private details"):
            receipts = trust.receipts | {role: a.retain(data)}
            assert (
                check(trust.model_copy(update=dict(receipts=receipts))).reason == d.RECEIPTS[role]
            )
    assert capsys.readouterr() == ("", "")


def test_expired_key_and_role_swap(sample):
    check, trust, _, _ = sample()
    for change in (dict(valid_until=NOW), dict(valid_from=NOW), dict(identity="other")):
        owner = trust.owner.model_copy(update=change)
        assert check(trust.model_copy(update=dict(owner=owner))).reason == "RECEIPT_POLICY"
    receipts = trust.receipts | dict(owner=trust.receipts["reviewer"])
    assert check(trust.model_copy(update=dict(receipts=receipts))).reason == "RECEIPT_OWNER"


def test_unverified_claims_do_not_trigger_replay(sample, monkeypatch):
    check, trust, _, _ = sample()

    def unexpected(*args, **kwargs):
        pytest.fail("Unverified inputs must never reach replay")

    monkeypatch.setattr(a, "review", unexpected)
    checks = trust.verified_checks.copy()
    del checks["DATA_RIGHTS_AND_RETENTION"]
    assert check(trust.model_copy(update={"verified_checks": checks})).reason == "CHECKS"
    assert check(intraday_sha256="a" * 64).reason == "INPUTS"
    assert (
        check(trust.model_copy(update={"revoked": (trust.receipts["owner"],)})).reason == "REVOKED"
    )


def test_missing_proof(sample):
    check, trust, proof, root = sample()
    (root / (proof + ".ita-proof")).unlink()
    assert check().reason == "EVIDENCE"


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "expired", "delete", "retrieved", "scope", "terms"]
)
def test_rights_fail_before_replay(sample, monkeypatch, defect):
    def mutate(record):
        first, *rest = record.entries
        if defect == "missing":
            rows = rest
        elif defect == "duplicate":
            rows = [first, first, *rest]
        else:
            change = {
                "expired": dict(retain_until=NOW),
                "delete": dict(delete_by=NOW),
                "retrieved": dict(retrieved_at=NOW),
                "scope": dict(permitted_processing="PRIVATE_ENGINEERING"),
                "terms": dict(terms_digest=PIN),
            }[defect]
            rows = [first.model_copy(update=change), *rest]
        return record.model_copy(update=dict(entries=tuple(rows)))

    check, *_ = sample(change_rights=mutate)
    monkeypatch.setattr(a, "review", lambda *args, **kw: pytest.fail("unauthorized read"))
    assert check().reason == "RIGHTS"


def test_details_and_unexpected_errors(sample, monkeypatch):
    assert sample(details={"unrelated": True})[0]().reason == "DETAILS"
    check, *_ = sample()

    def crash(*args, **kwargs):
        raise RuntimeError("secret")

    monkeypatch.setattr(a, "review", crash)
    result = check()
    assert result.reason == "INTERNAL" and "secret" not in result.model_dump_json()


def test_rotation_invalidates_previous_policy_receipt(sample):
    check, trust, *_ = sample()
    fresh, new, *_ = sample()
    assert check(trust.model_copy(update={"owner": new.owner})).reason == "RECEIPT_POLICY"
    assert fresh().status == "ACCEPTED_WITH_LIMITATIONS"


def test_source_tree_binding(sample, tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    check, *_ = sample()
    source = Path(d.__file__).resolve().parents[2]
    root = tmp_path / "copy"
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(d, "__file__", str(root / "data/pilot_alignment/decision.py"))
    assert check().status == "ACCEPTED_WITH_LIMITATIONS"
    module = root / "data/private_store.py"
    lf = module.read_bytes().replace(b"\r\n", b"\n")
    module.write_bytes(lf.replace(b"\n", b"\r\n"))
    assert check().status == "ACCEPTED_WITH_LIMITATIONS"
    module.write_bytes(lf + b"\n")
    assert check().reason == "REVISION"
