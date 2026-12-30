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


def build(name, history, refs, b, report, *, same=False, unbound=False):
    proof = a.retain(b"synthetic supporting document")
    example = Synthetic(b, report=report)
    plan = example.record.plan.model_copy(
        update=dict(
            history=history,
            inputs=save(a.inventory(name, **refs)),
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
            checks={c: proof for c in example.index.checks},
            rights=proof,
            details=proof,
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


def test_real_offline_reproduction(local):  # noqa: F811
    name, history = local
    refs = dict(snapshot=single_snapshot())
    report = a.review(name, NOW - 2 * DAY, history=history, readiness=True, **refs)
    record, trust, _ = build(name, history, refs, False, report)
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
    monkeypatch.setattr(a, "review", lambda *args, **kw: report)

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
            ).status

        return check, trust, proof, root

    return run


def test_countersignature(sample):
    check, trust, _, _ = sample()
    assert check() == "ACCEPTED_WITH_LIMITATIONS"
    assert sample(same=True)[0]() == "BLOCKED"
    assert sample(unbound=True)[0]() == "BLOCKED"
    assert check(revision="9" * 40) == "BLOCKED"
    assert check(snapshot="9" * 64) == "BLOCKED"
    assert check(native="auto") == "BLOCKED"
    assert check(trust.model_copy(update={"expires_at": NOW})) == "BLOCKED"
    assert check(trust.model_copy(update={"issued_at": NOW + DAY})) == "BLOCKED"
    assert check(trust.model_copy(update={"assessment": PIN})) == "BLOCKED"


def test_changed_proof_or_revocation(sample):
    check, trust, proof, root = sample()
    for pin in (
        proof,
        trust.assessment,
        trust.owner.public_key,
        trust.reviewer.public_key,
        *trust.receipts.values(),
    ):
        assert check(trust.model_copy(update={"revoked": (pin,)})) == "BLOCKED"
    (root / (proof + ".ita-proof")).write_bytes(b"different")
    assert check() == "BLOCKED"


def test_incorrect_signature_and_noncanonical_data(sample, capsys):
    check, trust, _, root = sample()
    for role, pin in trust.receipts.items():
        raw = (root / (pin + ".ita-proof")).read_bytes()
        altered = json.loads(raw)
        altered["signature"] = "00" * 64
        for data in (canonical_json(altered), raw + b" ", b"private details"):
            receipts = trust.receipts | {role: a.retain(data)}
            assert check(trust.model_copy(update=dict(receipts=receipts))) == "BLOCKED"
    assert capsys.readouterr() == ("", "")


def test_expired_key_and_role_swap(sample):
    check, trust, _, _ = sample()
    for change in (dict(valid_until=NOW), dict(valid_from=NOW), dict(identity="other")):
        owner = trust.owner.model_copy(update=change)
        assert check(trust.model_copy(update=dict(owner=owner))) == "BLOCKED"
    receipts = trust.receipts | dict(owner=trust.receipts["reviewer"])
    assert check(trust.model_copy(update=dict(receipts=receipts))) == "BLOCKED"


def test_unverified_claims_do_not_trigger_replay(sample, monkeypatch):
    check, trust, _, _ = sample()

    def unexpected(*args, **kwargs):
        pytest.fail("Unverified inputs must never reach replay")

    monkeypatch.setattr(a, "review", unexpected)
    checks = trust.verified_checks.copy()
    del checks["DATA_RIGHTS_AND_RETENTION"]
    assert check(trust.model_copy(update={"verified_checks": checks})) == "BLOCKED"
    assert check(intraday_sha256="a" * 64) == "BLOCKED"
    assert check(trust.model_copy(update={"revoked": (trust.receipts["owner"],)})) == "BLOCKED"


def test_missing_proof(sample):
    check, trust, proof, root = sample()
    (root / (proof + ".ita-proof")).unlink()
    assert check() == "BLOCKED"
