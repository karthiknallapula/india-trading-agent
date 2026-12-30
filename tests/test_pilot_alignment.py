"""Offline synthetic history and deliberately invented price basis evidence."""

import hashlib
import json
import sys

import pytest
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_pilot_reconciliation import LATER, batch
from test_pilot_references import REVIEWED_AT, make_bundle, save

from trading.data import pilot_alignment as alignment
from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS
from trading.data.pilot_alignment import __main__ as cli


@pytest.fixture(scope="module")
def retained(tmp_path_factory):
    root = tmp_path_factory.mktemp("retained")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("LOCALAPPDATA", str(root))
        capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
        name = pilot._save(*pilot._batch(batch(), AT), AT)
        pin = archive.store(batch(), LATER)
    return root, name, pin


@pytest.fixture
def local(retained, monkeypatch):
    root, name, pin = retained
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    return name, pin


@pytest.fixture
def dated_bundle(tmp_path):
    return make_bundle(tmp_path)


@pytest.fixture
def basis(tmp_path, dated_bundle):
    raw = b"Invented price basis"
    digest = hashlib.sha256(raw).hexdigest()
    (tmp_path / digest).write_bytes(raw)
    return dict(
        as_of=dated_bundle["as_of"],
        history_sha256="a" * 64,
        references_sha256="b" * 64,
        tick_unit="INR",
        sources=[dict(dated_bundle["sources"][0], source_id="basis", source_sha256=digest)],
        records=[
            dict(symbol=s, isin=i, day=str(day), price_basis="RAW", source_id="basis")
            for s, i in reader.SAMPLE.items()
            for day in DAYS
        ],
    )


def write_basis(path, doc):
    raw = json.dumps(doc).encode()
    (path / "price_basis.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def run(local, path, refs, basis=None, *, readiness=False):
    name, pin = local
    digest = save(path, refs)
    if basis is not None:
        basis.update(history_sha256=pin, references_sha256=digest)
    return alignment.review(
        name,
        REVIEWED_AT,
        directory=path,
        sha256=digest,
        basis_sha256=write_basis(path, basis) if basis else None,
        readiness=readiness,
    )


def test_no_evidence(local, monkeypatch, capsys):
    name, pin = local
    monkeypatch.setattr(sys, "argv", ["check", name])

    class Clock:
        @staticmethod
        def now(tz):
            return REVIEWED_AT

    monkeypatch.setattr(cli, "datetime", Clock)
    assert cli.main() == 2
    output = capsys.readouterr().out
    assert name not in output and pin not in output
    result = json.loads(output)
    assert result["evidence_gaps"] == dict(
        SESSION_UNVERIFIED=25, INSTRUMENT_MISSING=25, BASIS_MISSING=25
    )
    assert all(d["dated_session_record"] == "UNVERIFIED" for d in result["calendar"]["dates"])
    assert result["regular_minutes"] == 9375 and result["excluded_minutes"] == 245
    assert result["checked_prices"] == 0 and result["status"] == "BLOCKED"
    sys.argv.extend(["--directory", "private-path"])
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    assert "private-path" not in capsys.readouterr().err


def test_late_references(local, tmp_path, dated_bundle, basis):
    result = run(local, tmp_path, dated_bundle)
    assert result["checked_days"] == 0 and result["evidence_gaps"] == {"BASIS_MISSING": 25}
    result = run(local, tmp_path, dated_bundle, basis)
    assert result["status"] == "REVIEW" and result["retrospective_only"]
    assert result["references_retrieved_after_open"] == 25
    assert result["checked_prices"] == 37500 and not result["off_tick"]


def test_partial(local, tmp_path, dated_bundle, basis):
    dated_bundle["sessions"].pop()
    basis["records"][0]["price_basis"] = "ADJUSTED"
    basis["records"][1]["price_basis"] = "UNKNOWN"
    del basis["records"][2]
    result = run(local, tmp_path, dated_bundle, basis)
    assert [r["dated_session_record"] for r in result["calendar"]["dates"]] == ["COVERED"] * 4 + [
        "UNVERIFIED"
    ]
    assert result["checked_days"] == 17 and result["status"] == "BLOCKED"
    assert result["evidence_gaps"] == dict(
        SESSION_UNVERIFIED=5, BASIS_UNKNOWN=1, BASIS_ADJUSTED=1, BASIS_MISSING=1
    )


def test_tick_revision(local, tmp_path, dated_bundle, basis):
    inst = dated_bundle["instruments"][0]
    boundary = dated_bundle["sessions"][-1]["open_at"]
    dated_bundle["instruments"].append(dict(inst, effective_from=boundary, tick_size="0.08"))
    inst["effective_to"] = boundary
    result = run(local, tmp_path, dated_bundle, basis)
    assert result["status"] == "BLOCKED"
    assert result["off_tick"] == {"high": 375, "low": 375}
    assert result["failures"] == [
        dict(symbol=inst["symbol"], day=str(DAYS[-1]), off_tick=result["off_tick"])
    ]


@pytest.mark.parametrize(
    "change",
    [
        "history",
        "references",
        "late",
        "early",
        "unit",
        "duplicate",
        "isin",
        "day",
        "source",
        "tamper",
        "pin",
        "rights",
    ],
)
def test_invalid_basis(change, basis, tmp_path):
    refs = dict(bundle_sha256=basis["references_sha256"], as_of=basis["as_of"])
    history = basis["history_sha256"]
    row = basis["records"][0]
    match change:
        case "history":
            history = "c" * 64
        case "references":
            refs["bundle_sha256"] = "c" * 64
        case "late":
            basis["as_of"] = "2027-01-01T00:00:00Z"
        case "early":
            basis["as_of"] = "2026-12-28T12:00:00Z"
        case "unit":
            basis["tick_unit"] = "paise"
        case "duplicate":
            basis["records"].append(row)
        case "isin":
            row["isin"] = "bad"
        case "day":
            row["day"] = "2026-12-29"
        case "source":
            row["source_id"] = "unknown"
        case "tamper":
            (tmp_path / basis["sources"][0]["source_sha256"]).write_bytes(b"changed")
        case "rights":
            basis["sources"][0]["rights_status"] = "UNKNOWN"
    digest = write_basis(tmp_path, basis)
    with pytest.raises(ValueError):
        alignment._basis(
            tmp_path, "d" * 64 if change == "pin" else digest, history, refs, LATER, REVIEWED_AT
        )


def test_nse_summary_does_not_supply_raw_basis(local, tmp_path, monkeypatch):
    nse = alignment.pilot_securities
    rows = {symbol: dict(tick_inr="0.05", cas_eligible=True) for symbol in reader.SAMPLE}
    raw = json.dumps(
        dict(
            source_sha256=nse.PINS,
            instrument_days=25,
            dates={str(day): rows for day in DAYS},
            available_by_open="UNVERIFIED",
        )
    ).encode()
    path = tmp_path / "summary"
    path.write_bytes(raw)
    monkeypatch.setattr(nse, "SUMMARY_PIN", hashlib.sha256(raw).hexdigest())
    result = alignment.review(local[0], nse.REVIEWED_AT, nse_summary=path)
    assert result["nse_securities"]["observed_days"] == 25
    assert result["nse_securities"]["reference_ticks_compared"] == 0
    assert result["status"] == "BLOCKED" and result["checked_prices"] == 0
    assert result["evidence_gaps"]["BASIS_MISSING"] == 25


def test_action_review_cannot_supply_raw_basis(tmp_path, basis, monkeypatch):
    actions = alignment.pilot_actions
    digest = basis["sources"][0]["source_sha256"]
    monkeypatch.setattr(actions, "SUMMARY_PIN", digest)
    refs = dict(bundle_sha256=basis["references_sha256"], as_of=basis["as_of"])
    with pytest.raises(ValueError, match="cannot attest"):
        alignment._basis(
            tmp_path,
            write_basis(tmp_path, basis),
            basis["history_sha256"],
            refs,
            LATER,
            REVIEWED_AT,
        )


def test_daily_integration(local, tmp_path, monkeypatch):
    daily = alignment.pilot_daily
    volume = sum(400 + i for i in range(375))
    rows = {
        s: dict(prices=["100.00", "101.00", "99.00", "100.00", "100.00"], volume=volume + 1)
        for s in reader.SAMPLE
    }
    ref = tmp_path / "daily"
    raw = json.dumps(dict(source_sha256=daily.PINS, dates={str(d): rows for d in DAYS})).encode()
    ref.write_bytes(raw)
    monkeypatch.setattr(daily, "REFERENCE_PIN", hashlib.sha256(raw).hexdigest())
    report = alignment.review(local[0], daily.REVIEWED_AT, daily_reference=ref)
    assert report["status"] == "BLOCKED" and report["checked_prices"] == 0
    check = report["daily_comparison"]
    assert check["status"] == "REVIEW" and check["daily_records_compared"] == 25
    assert check["outcomes"]["regular_volume"] == {"below": 25}
    assert check["outcomes"]["observed_volume"] == {"partial_equal": 5, "equal": 20}
    assert check["outcomes"]["later_close_vs_last"] == {"equal": 25}
    assert not any(
        k in json.dumps(check) for k in ("100.00", str(volume), str(volume + 1), str(ref))
    )


def test_volume_integration(local, tmp_path, monkeypatch):
    from trading.data.pilot_daily import volume
    from trading.domain.encoding import canonical_json

    daily = alignment.pilot_daily
    expected = sum(400 + i for i in range(375)) + 11
    rows = {
        s: dict(prices=["100.00", "101.00", "99.00", "100.00", "100.00"], volume=expected)
        for s in reader.SAMPLE
    }
    doc = dict(source_sha256=daily.PINS, dates={str(d): rows for d in DAYS})
    turnover = {str(d): {s: expected * 10000 for s in reader.SAMPLE} for d in DAYS}
    raw = canonical_json(dict(daily=doc, press_sha256=volume.PR_PINS, turnover_paise=turnover))
    ref = tmp_path / "volume"
    ref.write_bytes(raw)
    monkeypatch.setattr(volume, "VOLUME_PIN", hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(volume, "REFERENCE_PIN", hashlib.sha256(canonical_json(doc)).hexdigest())
    result = alignment.review(local[0], volume.REVIEWED_AT, volume_reference=ref)
    assert result["status"] == "BLOCKED" and result["checked_prices"] == 0
    review = result["daily_comparison"]["volume_review"]
    assert review["status"] == "REVIEW"
    assert review["later_shares"] == 25 and review["residual_shares"] == 250
    assert review["turnover_tests"] == {"both_possible": 25}
    assert sum(review["sensitivity"].values()) == 1800
    assert sum(s["later_minutes"] for s in review["sessions"]) == 245
    assert review["session_review"]["provider_example"] == "NOT_AVAILABLE_AT_CUTOFF"
    assert review["session_review"]["outcomes"] == {"MISSING": 25}
    summary = alignment.review(local[0], volume.REVIEWED_AT, volume_reference=ref, readiness=True)
    assert summary["daily"]["outcomes"] == {"MISSING": 25}
    assert summary["daily"]["records"] == 25
    assert "VOLUME_REVIEW_MISSING" not in summary["blockers"]
    assert "SESSION_VOLUME_ATTRIBUTION" in summary["blockers"]
    assert summary["daily"]["days_with_residual"] == 25
    assert "residual_shares" not in json.dumps(summary)
    assert "PARTIAL_AFTER_CLOSE_COVERAGE" in summary["blockers"]


def test_readiness_no_evidence(local, monkeypatch, capsys):
    name, pin = local
    monkeypatch.setattr(sys, "argv", ["check", name, "--readiness"])
    assert cli.main() == 2
    raw = capsys.readouterr().out
    assert name not in raw and pin not in raw
    result = json.loads(raw)
    assert not result["accepted"] and result["status"] == "BLOCKED"
    assert result["coverage"]["five_minute_bars"] == 1875
    assert result["same_provider"] == {"status": "NOT_CHECKED"}
    assert result["daily"]["status"] == "NOT_CHECKED"
    assert {
        "TICK_CHECK_INCOMPLETE",
        "RAW_PRICE_BASIS",
        "DAILY_COMPARISON_MISSING",
        "NATIVE_FIVE_MISSING",
    } <= set(result["blockers"])
    for args in (["--native", "auto"], ["--readiness", "--native", "auto"]):
        monkeypatch.setattr(sys, "argv", ["check", name, *args])
        with pytest.raises(SystemExit, match="2"):
            cli.main()
        captured = capsys.readouterr()
        assert not captured.out and name not in captured.err


def test_readiness_full_retrospective(local, tmp_path, dated_bundle, basis):
    result = run(local, tmp_path, dated_bundle, basis, readiness=True)
    assert result["alignment"]["checked_prices"] == 37500
    assert result["status"] == "BLOCKED" and result["alignment"]["status"] == "REVIEW"
    assert "LATE_REFERENCES" in result["blockers"]
    assert "RAW_PRICE_BASIS" not in result["blockers"]
    assert "TICK_CHECK_INCOMPLETE" not in result["blockers"]
