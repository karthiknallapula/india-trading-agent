"""M2.5.6D. Exercise the private workflow with no real inputs, approvals or release."""

import json
import socket
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_pilot_approvals import rights_record
from test_pilot_decision import DAY, NOW, Synthetic
from test_pilot_intraday import minute, save, synthetic_manifest
from test_pilot_reconciliation import LATER, batch

from trading.data import private_store
from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS
from trading.data.pilot_alignment import approvals as a
from trading.data.pilot_alignment import decision as d
from trading.domain.encoding import canonical_json

REVISION = "0" * 40  # Deliberately synthetic. No real code or signer enrollment.


def retain(model):
    return a.retain(canonical_json(model.model_dump(mode="json")))


def proof(label, **details):
    return a.retain(canonical_json(dict(synthetic_only=True, label=label, **details)))


class Signer:
    def __init__(self, identity):
        self.key = Ed25519PrivateKey.generate()
        self.principal = a.Principal(
            identity=identity,
            public_key=self.key.public_key().public_bytes_raw().hex(),
            valid_from=NOW - 5 * DAY,
            valid_until=NOW + 2 * DAY,
        )

    def sign(self, role, pin, at, parent=None):
        receipt = d.Receipt(identity=self.principal.identity, pin=pin, at=at)
        statement = a.Statement(role=role, receipt=receipt, countersigns=parent)
        return retain(
            a.Signed(statement=statement, signature=self.key.sign(statement.message()).hex())
        )


def prepare(plan, report, details, rights):
    groups = []
    for code in report["blockers"]:
        rule = d.RULES[code][int(plan.scope == "B")]
        # A mandatory correction remains unresolved. Even a signed attempt must fail.
        action = {
            "Limited": "EXCLUDE",
            "Deferred": "DEFER",
            "Required": "RESOLVE",
            "Correct": "DEFER",
        }[rule]
        groups.append(
            d.Group(
                codes=(code,),
                action=action,
                reason=f"Synthetic exercise of {rule} rule for {code}",
                affected_keys=proof("fixed pilot", roster=plan.roster, code=code),
                evidence=proof("diagnostic finding", code=code, diagnostic=d.digest(report)),
                isolation=plan.exclusions if action == "EXCLUDE" else None,
                prohibited="No claims outside the regular retrospective grid"
                if action == "EXCLUDE"
                else None,
            )
        )
    checks = {
        name: proof(name, plan=d.pin_of(plan))
        for name in sorted(d.COMMON | {"DATA_RIGHTS_AND_RETENTION", "SOURCE_AUTHENTICITY"})
    }
    checks["DATA_RIGHTS_AND_RETENTION"] = rights
    index = d.Evidence(
        plan=d.pin_of(plan),
        diagnostic=d.digest(report),
        details=a.retain(canonical_json(details)),
        originals=proof("inventory", history=plan.history, inputs=plan.inputs),
        rights=checks["DATA_RIGHTS_AND_RETENTION"],
        transformations=proof("regular grid only", coverage=report["coverage"]),
        primary_upstream=proof("synthetic generator"),
        reference_upstream=proof("synthetic generator") if plan.scope == "B" else None,
        valid_until=NOW + 2 * DAY,
        checks=checks,
        groups=tuple(map(d.pin_of, groups)),
    )
    record = d.Record(
        plan=plan, diagnostic=d.digest(report), index=retain(index), groups=tuple(groups)
    )
    return retain(record), index


def rehearse(name, history, refs, scope):
    owner = Signer("rehearsal-owner")
    reviewer = Signer("rehearsal-reviewer") if scope == "B" else None
    receipts = {"policy": owner.sign("policy", d.POLICY, NOW - 4 * DAY)}
    inputs = a.inventory(name, **refs)
    rights = retain(rights_record(inputs, history))
    plan = d.Plan(
        code_digest=d.source_digest(),
        policy=d.POLICY,
        roster=d.ROSTER,
        history=history,
        inputs=retain(inputs),
        definitions=proof("exact INR and integer shares"),
        exclusions=proof("after close, trading and point-in-time claims"),
        revision=REVISION,
        scope=scope,
        purpose="RETROSPECTIVE" if reviewer else "ENGINEERING",
        reviewer=reviewer.principal.identity if reviewer else None,
        frozen_at=NOW - 3 * DAY,
        cutoff=NOW - 2 * DAY,
    )
    receipts["freeze"] = owner.sign("freeze", d.pin_of(plan), plan.frozen_at)
    report, details = a.review(
        name, plan.cutoff, history=history, readiness=True, include_details=True, **refs
    )
    assert report["status"] == "BLOCKED"
    assert report["coverage"]["regular_minutes"] == 9375
    assert report["coverage"]["five_minute_bars"] == 1875
    target, index = prepare(plan, report, details, rights)
    if reviewer:
        # Exercise countersigning a negative case. No independent evidence is claimed.
        repeat = a.review(name, plan.cutoff, history=history, readiness=True, **refs)
        assert repeat == report
        assert report["intraday_reference"]["matched"] == 9375
        assert report["intraday_reference"]["independence"] == "SYNTHETIC"
        receipts["reviewer"] = reviewer.sign("reviewer", target, NOW - DAY)
    receipts["owner"] = owner.sign("owner", target, NOW, receipts.get("reviewer"))
    trust = a.Trust(
        issued_at=NOW,
        expires_at=NOW + DAY,
        assessment=target,
        owner=owner.principal,
        reviewer=reviewer.principal if reviewer else None,
        verified_checks=index.checks,
        receipts=receipts,
        revoked=(),
    )

    def assess(snapshot=trust, now=NOW):
        result = a.assess(
            target, name, revision=REVISION, trust_pin=retain(snapshot), now=now, **refs
        )
        assert result.dataset == "BLOCKED" and result.independent_minutes == 0
        assert not result.m3_release and not result.trading
        return result

    initial = assess()
    if reviewer:
        assert initial.status == "BLOCKED" and initial.reason == "NATIVE_FIVE"
        return {
            "scope_b": initial.status,
            "scope_b_reason": initial.reason,
            "synthetic_matches": report["intraday_reference"]["matched"],
            "independent_minutes": initial.independent_minutes,
        }
    assert initial.status == "SINGLE_SOURCE_REVIEWED" and initial.assessment == target
    assert "PARTIAL_AFTER_CLOSE_COVERAGE" in initial.excluded
    assert "INDEPENDENT_ACCEPTANCE" in initial.deferred
    expired = assess(now=trust.expires_at)
    assert expired.status == "BLOCKED" and expired.reason == "TRUST"
    # Alter a disposable proof only. Restore its bytes before isolating revocation.
    path = private_store.directory(a.STORE[0]) / (index.rights + a.STORE[1])
    original = path.read_bytes()
    path.write_bytes(original + b"changed")
    tampered = assess()
    assert tampered.status == "BLOCKED" and tampered.reason == "RIGHTS"
    path.write_bytes(original)
    assert assess() == initial
    refreshed = trust.model_copy(update={"revoked": (receipts["owner"],)})
    revoked = assess(refreshed)
    assert revoked.status == "BLOCKED" and revoked.reason == "REVOKED"
    return {
        "scope_a": initial.status,
        "dataset": initial.dataset,
        "expired": expired.status,
        "tampered": tampered.status,
        "revoked": revoked.status,
    }


def test_synthetic_approval_lifecycle(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Rehearsal must stay offline and in process")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    # Observe the real decision function. A rejection before reproduction is not a B test.
    observer = Mock(wraps=d.decide)
    monkeypatch.setattr(d, "decide", observer)
    with TemporaryDirectory() as folder, monkeypatch.context() as env:
        root = Path(folder)
        env.setenv("LOCALAPPDATA", folder)
        assert private_store.directory(a.STORE[0]).is_relative_to(root)
        snapshot = capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
        payload = batch()
        name = pilot._save(*pilot._batch(payload, AT), AT)
        history = archive.store(payload, LATER)
        status_a = rehearse(name, history, dict(snapshot=snapshot), "A")
        assert observer.call_count == 2
        rows = [minute(s, day, i) for day in DAYS for s in reader.SAMPLE for i in range(375)]
        path, pin = save(root, synthetic_manifest(history), rows)
        status_b = rehearse(
            name, history, dict(snapshot=snapshot, intraday=path, intraday_sha256=pin), "B"
        )
        assert observer.call_count == 3
        assert observer.call_args.args[0].plan.scope == "B"
        assert observer.call_args.args[1]["intraday_reference"]["matched"] == 9375
    assert not root.exists()
    summary = (
        status_a | status_b | dict(synthetic_only=True, temporary_files_removed=not root.exists())
    )
    print(json.dumps(summary, sort_keys=True))


def test_synthetic_label_alone_blocks_otherwise_complete_b():
    report = Synthetic(True).report
    report["intraday_reference"].update(source_kind="SYNTHETIC", independence="SYNTHETIC")
    assert Synthetic(True, report=report).result().reason == "DIAGNOSTIC"
