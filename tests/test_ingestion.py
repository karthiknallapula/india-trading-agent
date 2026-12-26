import json
from datetime import timedelta
from decimal import Decimal

import pytest

from trading.data import ingestion
from trading.data.ingestion import Request, ingest, query, query_known_at
from trading.data.synthetic import generate_synthetic
from trading.data.upstox_mock import HISTORY, MockClient, MockError, Reply
from trading.data.upstox_pilot import ReadBudget
from trading.domain.reference import IST

DATA = generate_synthetic()
A, B = (
    Request(source=DATA.source, instrument=DATA.instruments[0], session=s)
    for s in DATA.sessions[:2]
)
AT = B.session.close_at + timedelta(hours=1)
M = timedelta(minutes=1)


def reply(req=A, *, status=200, trim=0, volume=100, at=AT):
    day, symbol = req.key
    url = f"{HISTORY}NSE_EQ%7CSYN_{symbol[4:]}/minutes/1/{day}/{day}"
    count = (req.session.close_at - req.session.open_at) // M
    rows = [
        [
            (req.session.open_at + i * M).astimezone(IST).isoformat(),
            100,
            102,
            99,
            101,
            volume + i,
            0,
        ]
        for i in reversed(range(count - trim))
    ]
    body = json.dumps({"status": "success", "data": {"candles": rows}}).encode()
    return Reply(url, status, body, at)


def client(*replies):
    return MockClient(replies, budget=ReadBudget())


def save(root, *replies, plan=(A,), at=AT):
    return ingest(root, plan, client(*replies), as_of=at, now_ms=0)


def test_incremental_versions_and_visibility(tmp_path):
    old = save(tmp_path, reply(at=AT - M))
    new = save(tmp_path, reply(B), plan=(B, A))
    assert new != old
    assert save(tmp_path, plan=(A, B)) == new
    assert save(tmp_path) == old
    assert len(list(tmp_path.glob("*/*.parquet"))) == 2
    rows = query(tmp_path, new, as_of=AT)
    assert len(rows) == 13 and rows[0].start == A.session.open_at
    assert rows[0].prices[0].as_tuple() == Decimal("100.0000").as_tuple()
    assert query(tmp_path, new, as_of=AT - 2 * M) == ()
    assert query(tmp_path, new, as_of=AT - M) == query(tmp_path, old, as_of=AT) == rows[:8]
    assert new == save(tmp_path / "fresh", reply(at=AT - M), reply(B), plan=(A, B))


def test_resume_after_transient_and_respect_budget(tmp_path):
    mock = client(reply(), reply(B, status=503), reply(B))

    def run(ms):
        return ingest(tmp_path, (A, B), mock, as_of=AT, now_ms=ms)

    with pytest.raises(MockError, match="TRANSIENT"):
        run(0)
    assert not list(tmp_path.glob("v-*"))
    with pytest.raises(MockError, match="DEFER"):
        run(999)
    assert len(query(tmp_path, run(1000), as_of=AT)) == 13


def test_crash_before_manifest(tmp_path, monkeypatch):
    rename = ingestion.os.rename

    def interrupt(src, dst):
        if dst.name.startswith("v-"):
            raise InterruptedError
        rename(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(ingestion.os, "rename", interrupt)
        with pytest.raises(InterruptedError):
            save(tmp_path, reply())
    assert len(list(tmp_path.iterdir())) == 1
    assert len(query(tmp_path, save(tmp_path), as_of=AT)) == 8


def test_correction_publication_and_provenance(tmp_path):
    old = save(tmp_path, reply(), reply(B), plan=(A, B))
    changed = A.model_copy(update={"edition": 2})
    response = reply(volume=500, at=AT + M)
    new = ingest(
        tmp_path,
        (changed, B),
        client(response),
        supersedes=old,
        as_of=AT + M,
        published_at=AT + 2 * M,
        now_ms=0,
    )
    original = query(tmp_path, old, as_of=AT)
    assert original[0].volume == 100
    assert query_known_at(tmp_path, new, as_of=AT - M) == ()
    for when in (AT, AT + M, AT + 2 * M - timedelta(microseconds=1)):
        assert query_known_at(tmp_path, new, as_of=when) == original
        assert query(tmp_path, new, as_of=when) == ()
        with pytest.raises(ValueError, match="cutoff"):
            ingestion.query_for_backtest(tmp_path, new, expected=(changed, B), as_of=when)
    updated = query_known_at(tmp_path, new, as_of=AT + 2 * M)
    assert updated == ingestion.query_for_backtest(
        tmp_path, new, expected=(B, changed), as_of=AT + 2 * M
    )
    assert updated[8:] == original[8:]
    for row in updated[:8]:
        assert row.edition == 2 and row.price_basis == "RAW"
        assert row.retrieved_at == AT + M and row.published_at == AT + 2 * M
        assert row.supersedes == old and row.payload_sha256 == ingestion._digest(response.body)
        assert (
            row.source_id == DATA.source.source_id
            and row.source_sha256 == DATA.source.source_sha256
        )
        assert row.mapping_version == ingestion._digest(ingestion._encode(A.instrument))
    assert updated[0].volume == 500
    third = changed.model_copy(update={"edition": 3})
    latest = ingest(
        tmp_path,
        (third, B),
        client(reply(volume=800, at=AT + 3 * M)),
        as_of=AT + 3 * M,
        supersedes=new,
        now_ms=0,
    )
    assert query_known_at(tmp_path, latest, as_of=AT) == original
    assert query_known_at(tmp_path, latest, as_of=AT + 2 * M) == updated
    assert query_known_at(tmp_path, latest, as_of=AT + 3 * M)[0].volume == 800


@pytest.mark.parametrize("received", [AT, AT - M])
def test_reject_repeated_or_backdated_receipt(tmp_path, received):
    old = save(tmp_path, reply())
    changed = A.model_copy(update={"edition": 2})
    with pytest.raises(ValueError, match="retrieval"):
        ingest(
            tmp_path, (changed,), client(reply(at=received)), as_of=AT + M, now_ms=0, supersedes=old
        )
    assert len(list(tmp_path.glob("*/part.json"))) == 1


def test_correction_requires_explicit_ordered_predecessor(tmp_path):
    old = save(tmp_path, reply())
    changed = A.model_copy(update={"edition": 2})
    with pytest.raises(ValueError, match="predecessor"):
        save(tmp_path, reply(), plan=(changed,))
    with pytest.raises(ValueError, match="publication"):
        ingest(tmp_path, (changed,), client(), as_of=AT, now_ms=0, supersedes=old)
    with pytest.raises(ValueError, match="next edition"):
        ingest(
            tmp_path,
            (A.model_copy(update={"edition": 3}),),
            client(),
            as_of=AT + M,
            now_ms=0,
            supersedes=old,
        )
    with pytest.raises(ValueError, match="roster"):
        ingest(tmp_path, (changed, B), client(), as_of=AT + M, now_ms=0, supersedes=old)


def test_price_basis_per_instrument(tmp_path):
    adjusted = B.model_copy(update={"price_basis": "ADJUSTED"})
    with pytest.raises(ValueError, match="Mixed price"):
        save(tmp_path, plan=(A, adjusted))
    beta = adjusted.model_copy(update={"instrument": DATA.instruments[1]})
    version = save(tmp_path, reply(), reply(beta), plan=(A, beta))
    rows = query_known_at(tmp_path, version, as_of=AT)
    assert {(r.instrument_id, r.price_basis) for r in rows} == {
        ("syn:ALPHA", "RAW"),
        ("syn:BETA", "ADJUSTED"),
    }


@pytest.mark.parametrize("name", ["part.json", "minutes.parquet", "manifest.json"])
def test_corruption_blocks_query_and_reuse(tmp_path, name):
    version = save(tmp_path, reply())
    file = next(tmp_path.glob("*/" + name))
    file.write_bytes(file.read_bytes() + b" ")
    with pytest.raises(ValueError, match="integrity"):
        query(tmp_path, version, as_of=AT)
    with pytest.raises(ValueError, match="integrity"):
        save(tmp_path)
    assert file.read_bytes().endswith(b" ")


@pytest.mark.parametrize(
    "plan",
    [
        (),
        (A, A),
        (A, A.model_copy(update={"edition": 2})),
        (A, A.model_copy(update={"session": DATA.sessions[2]})),
        (A, B.model_copy(update={"source": generate_synthetic(seed=11).source})),
    ],
)
def test_preflight_before_first_read(tmp_path, plan):
    with pytest.raises(ValueError) as exc:
        save(tmp_path, plan=plan)
    assert not isinstance(exc.value, MockError)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("bad", [reply(trim=1), reply(at=AT + M), reply(status=429)])
def test_failed_response_never_committed(tmp_path, bad):
    with pytest.raises(ValueError):
        save(tmp_path, bad)
    assert not list(tmp_path.iterdir())


def test_cached_future_rows_cannot_be_republished_early(tmp_path):
    save(tmp_path, reply())
    with pytest.raises(ValueError, match="cutoff"):
        save(tmp_path, at=AT - M)


def test_invalid_inputs(tmp_path):
    with pytest.raises(ValueError, match="Mock"):
        ingest(tmp_path, (A,), object(), as_of=AT, now_ms=0)
    with pytest.raises(ValueError, match="closed"):
        save(tmp_path, at=A.session.open_at)
    with pytest.raises(ValueError, match="aware"):
        save(tmp_path, at=AT.replace(tzinfo=None))
    with pytest.raises(ValueError, match="version"):
        query(tmp_path, "../outside", as_of=AT)


def test_separate_instruments_on_same_day(tmp_path):
    beta = A.model_copy(update={"instrument": DATA.instruments[1]})
    version = save(tmp_path, reply(), reply(beta, volume=900), plan=(beta, A))
    rows = query(tmp_path, version, as_of=AT)
    assert len(rows) == 16
    assert rows[0].instrument_id == "syn:ALPHA"
    assert (rows[8].instrument_id, rows[8].volume) == ("syn:BETA", 900)


def test_full_session_and_interrupted_partition(tmp_path, monkeypatch):
    data = generate_synthetic(extended=True)
    req = Request(source=data.source, instrument=data.instruments[0], session=data.sessions[0])
    cutoff = req.session.close_at + M

    def interrupt(*args):
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(ingestion.os, "rename", interrupt)
        with pytest.raises(InterruptedError):
            save(tmp_path, reply(req, at=cutoff), plan=(req,), at=cutoff)
    assert not list(tmp_path.iterdir())
    version = save(tmp_path, reply(req, at=cutoff), plan=(req,), at=cutoff)
    assert len(query(tmp_path, version, as_of=cutoff)) == 375


def test_snapshot_coverage_scope(tmp_path):
    from trading.data.quality_report import snapshot_report

    version = save(tmp_path, reply())
    saved = snapshot_report(tmp_path, version)
    assert saved.status == "COVERAGE_UNVERIFIED" and saved.scope == "manifest-only"
    assert saved.version == version and version in saved.markdown()
    checked = snapshot_report(tmp_path, version, expected=(B, A))
    assert checked.status == "BLOCKED" and checked.scope == "expected-plan"
    assert checked.summary()["errors"] == {"MISSING": 5}
    assert checked.summary()["expected_minutes"] == 13
    with pytest.raises(ValueError, match="differs"):
        snapshot_report(tmp_path, version, expected=(A.model_copy(update={"edition": 2}),))
    with pytest.raises(ValueError, match="differs"):
        snapshot_report(tmp_path, version, expected=(B,))


@pytest.mark.parametrize("name", ["part.json", "minutes.parquet", "manifest.json"])
def test_report_rejects_corrupt_archive(tmp_path, name):
    from trading.data.quality_report import snapshot_report

    version = save(tmp_path, reply())
    next(tmp_path.glob("*/" + name)).write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        snapshot_report(tmp_path, version)


def test_report_cli(tmp_path, monkeypatch, capsys):
    from trading.data.quality_report import main

    version = save(tmp_path, reply())
    monkeypatch.setattr("sys.argv", ["quality_report", str(tmp_path), version, "--json"])
    assert main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["status"] == "COVERAGE_UNVERIFIED"
    assert report["version"] == version and report["summary"]["valid_minutes"] == 8


def test_pinned_review_survives_policy_changes(tmp_path, monkeypatch):
    from dataclasses import replace

    from trading.data import history_quality
    from trading.data.quality_report import snapshot_report

    response = reply()
    body = json.loads(response.body)
    body["data"]["candles"][-1][5] = 1010
    version = save(
        tmp_path, replace(response, body=json.dumps(body).encode()), reply(B), plan=(A, B)
    )
    first, second = ingestion.recorded_parts(tmp_path, version)
    assert first.quality.status == "REVIEW" and second.quality.status == "CLEAN"
    assert first.quality.audit_version == ingestion.AUDIT_VERSION
    assert first.quality.warnings == (
        history_quality.Finding(A.session.open_at + M, 1, "VOLUME_MOVE"),
    )
    assert save(tmp_path, plan=(B, A)) == version
    with monkeypatch.context() as patch:

        def forbidden(*args, **kwargs):
            raise AssertionError("Archive inspection re-ran quality policy")

        patch.setattr(ingestion, "audit_history", forbidden)
        rows = query(tmp_path, version, as_of=AT)
        assert len(rows) == 13 and rows[0].volume == 1010
        assert ingestion.recorded_parts(tmp_path, version) == (first, second)
    monkeypatch.setattr(history_quality, "_anomalies", lambda *args: ())
    assert snapshot_report(tmp_path, version, expected=(A, B)).status == "CLEAN"
    with pytest.raises(ValueError, match="Recorded CLEAN"):
        ingestion.query_for_backtest(tmp_path, version, expected=(A, B), as_of=AT)


def test_backtest_requires_current_clean_and_full_roster(tmp_path, monkeypatch):
    from trading.data import history_quality

    version = save(tmp_path, reply())
    rows = query(tmp_path, version, as_of=AT)
    assert ingestion.query_for_backtest(tmp_path, version, expected=(A,), as_of=AT) == rows
    with pytest.raises(ValueError, match="roster"):
        ingestion.query_for_backtest(tmp_path, version, expected=(A, B), as_of=AT)
    with pytest.raises(ValueError, match="cutoff"):
        ingestion.query_for_backtest(tmp_path, version, expected=(A,), as_of=AT - M)
    monkeypatch.setattr(
        history_quality,
        "_anomalies",
        lambda slots, valid: (history_quality.Finding(slots[0], 1, "STRICTER_RULE"),),
    )
    assert query(tmp_path, version, as_of=AT) == rows
    with pytest.raises(ValueError, match="Current CLEAN"):
        ingestion.query_for_backtest(tmp_path, version, expected=(A,), as_of=AT)


def gap_request(reason="NO_TRADE", at=AT, start=A.session.close_at - M):
    gap = ingestion.GapEvidence(start=start, known_at=at, reason=reason, evidence_sha256="a" * 64)
    return A.model_copy(update={"gaps": (gap,)})


@pytest.mark.parametrize("reason", ["NO_TRADE", "CLOSURE", "SUSPENSION"])
def test_documented_gap_is_visible_without_filling(tmp_path, reason):
    from trading.data.quality_report import snapshot_report

    req = gap_request(reason)
    version = save(tmp_path, reply(trim=1), plan=(req,))
    [part] = ingestion.recorded_parts(tmp_path, version)
    assert part.request.gaps == req.gaps
    assert part.quality.status == "REVIEW"
    assert len(query(tmp_path, version, as_of=AT)) == 7
    report = snapshot_report(tmp_path, version, expected=(req,))
    assert report.summary()["warnings"] == {reason: 1}
    assert report.summary()["expected_minutes"] == 8
    assert report.summary()["valid_minutes"] == 7
    with pytest.raises(ValueError, match="Recorded CLEAN"):
        ingestion.query_for_backtest(tmp_path, version, expected=(req,), as_of=AT)


@pytest.mark.parametrize(
    "req",
    [
        gap_request(at=AT + M),
        gap_request(at=A.session.open_at),
        gap_request(start=A.session.open_at),
        gap_request(start=A.session.close_at),
        A.model_copy(update={"gaps": gap_request().gaps * 2}),
    ],
)
def test_invalid_gap_evidence_never_publishes(tmp_path, req):
    with pytest.raises(ValueError):
        save(tmp_path, reply(trim=1), plan=(req,))
    assert not list(tmp_path.iterdir())


def test_legacy_archive_has_no_invented_assessment(tmp_path):
    version = save(tmp_path, reply())
    part_path = next(tmp_path.glob("*/part.json"))
    part = json.loads(part_path.read_bytes())
    assert "gaps" not in part["request"]
    del part["quality"]
    part_path.write_bytes(ingestion.canonical_json(part))
    manifest = json.loads((tmp_path / f"v-{version}" / "manifest.json").read_bytes())
    manifest["parts"] = [part]
    raw = ingestion.canonical_json(manifest)
    legacy = ingestion._digest(raw)
    target = tmp_path / f"v-{legacy}"
    target.mkdir()
    (target / "manifest.json").write_bytes(raw)
    assert len(query(tmp_path, legacy, as_of=AT)) == 8
    assert ingestion.recorded_parts(tmp_path, legacy)[0].quality is None
    with pytest.raises(ValueError, match="Recorded CLEAN"):
        ingestion.query_for_backtest(tmp_path, legacy, expected=(A,), as_of=AT)
    with pytest.raises(ValueError, match="partition mismatch"):
        query(tmp_path, version, as_of=AT)


def test_pre_rc310_snapshot_remains_inspectable(tmp_path):
    import pyarrow.parquet as pq

    version = save(tmp_path, reply())
    part_path = next(tmp_path.glob("*/part.json"))
    parquet = part_path.with_name("minutes.parquet")
    table = pq.ParquetFile(parquet).read().drop(["price_basis", "payload_sha256"])
    pq.write_table(table, parquet)
    part = json.loads(part_path.read_bytes())
    for key in ("published_at", "price_basis", "payload_sha256"):
        del part[key]
    part["sha256"] = ingestion._digest(parquet.read_bytes())
    part_path.write_bytes(ingestion.canonical_json(part))
    manifest = json.loads((tmp_path / f"v-{version}" / "manifest.json").read_bytes())
    del manifest["published_at"], manifest["supersedes"]
    manifest["parts"] = [part]
    raw = ingestion.canonical_json(manifest)
    legacy = ingestion._digest(raw)
    target = tmp_path / f"v-{legacy}"
    target.mkdir()
    (target / "manifest.json").write_bytes(raw)
    row = query(tmp_path, legacy, as_of=AT)[0]
    assert row.price_basis is row.published_at is row.payload_sha256 is None
    with pytest.raises(ValueError, match="publication"):
        query_known_at(tmp_path, legacy, as_of=AT)
    with pytest.raises(ValueError, match="publication"):
        ingestion.query_for_backtest(tmp_path, legacy, expected=(A,), as_of=AT)


def run_report(tmp_path, monkeypatch, version, plan=None, *, markdown=False):
    from trading.data.quality_report import main

    args = ["quality_report", str(tmp_path), version]
    if plan is not None:
        path = tmp_path / "expected.json"
        path.write_text(
            plan
            if isinstance(plan, str)
            else json.dumps([r.model_dump(mode="json") for r in plan]),
            encoding="utf-8",
        )
        args.extend(["--expected", str(path)])
    if not markdown:
        args.append("--json")
    monkeypatch.setattr("sys.argv", args)
    return main()


def test_cli_roster_and_missing_sessions(tmp_path, monkeypatch, capsys):
    version = save(tmp_path, reply())
    assert run_report(tmp_path, monkeypatch, version, markdown=True) == 1
    assert "COVERAGE_UNVERIFIED" in capsys.readouterr().out.splitlines()[0]
    assert run_report(tmp_path, monkeypatch, version, (A,)) == 0
    clean = json.loads(capsys.readouterr().out)
    assert clean["summary"]["status"] == "CLEAN"
    assert clean["summary"]["coverage"] == "COMPLETE"
    beta = A.model_copy(update={"instrument": DATA.instruments[1]})
    plan = (B, beta, A)
    assert run_report(tmp_path, monkeypatch, version, plan) == 2
    report = json.loads(capsys.readouterr().out)
    summary = report["summary"]
    assert summary["status"] == "BLOCKED" and summary["coverage"] == "INCOMPLETE"
    assert summary["errors"] == {"MISSING": 13}
    assert summary["expected_minutes"] == 21 and summary["valid_minutes"] == 8
    assert [s["in_snapshot"] for s in report["sessions"]] == [True, False, False]
    assert run_report(tmp_path, monkeypatch, version, plan, markdown=True) == 2
    out = capsys.readouterr().out
    assert "BLOCKED" in out.splitlines()[0]
    assert "Missing session | `syn:BETA`" in out and out.count("Missing session") == 2


def test_cli_complete_review_and_absent_gap_session(tmp_path, monkeypatch, capsys):
    req = gap_request()
    version = save(tmp_path, reply(trim=1), plan=(req,))
    assert run_report(tmp_path, monkeypatch, version, (req,)) == 1
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["status"] == "REVIEW" and summary["coverage"] == "COMPLETE"
    assert summary["warnings"] == {"NO_TRADE": 1}
    other = save(tmp_path, reply(B), plan=(B,))
    assert run_report(tmp_path, monkeypatch, other, (req, B)) == 2
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["errors"] == {"MISSING": 8} and not summary["warnings"]


@pytest.mark.parametrize(
    "plan",
    [
        "not-json",
        "null",
        "[]",
        (A, A),
        (B,),
        (A.model_copy(update={"edition": 2}),),
        "[" + A.model_dump_json().replace('"edition":1', '"edition":2,"edition":1') + "]",
    ],
)
def test_cli_invalid_roster_no_fallback(tmp_path, monkeypatch, capsys, plan):
    version = save(tmp_path, reply())
    with pytest.raises(SystemExit) as exc:
        run_report(tmp_path, monkeypatch, version, plan)
    result = capsys.readouterr()
    assert exc.value.code == 2 and not result.out and "error" in result.err
