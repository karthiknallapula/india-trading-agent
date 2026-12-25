import json
from datetime import timedelta
from decimal import Decimal

import pytest

from trading.data import ingestion
from trading.data.ingestion import Request, ingest, query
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


def test_correction_is_explicit_and_old_version_stays_readable(tmp_path):
    old = save(tmp_path, reply())
    changed = A.model_copy(update={"edition": 2})
    new = save(tmp_path, reply(volume=500), plan=(changed,))
    assert query(tmp_path, old, as_of=AT)[0].volume == 100
    assert query(tmp_path, new, as_of=AT)[0].volume == 500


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
    assert saved.status == "CLEAN" and saved.scope == "manifest-only"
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
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["version"] == version and report["summary"]["valid_minutes"] == 8
