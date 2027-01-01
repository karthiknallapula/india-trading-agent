"""Invented reference records. No actual tick schedules or external requests."""

import hashlib
import json
import sys
from datetime import UTC, datetime

import pytest

from trading.data import pilot_references as refs
from trading.data.pilot_references import __main__ as cli

REVIEWED_AT = datetime(2026, 12, 30, tzinfo=UTC)


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return REVIEWED_AT

    monkeypatch.setattr(cli, "datetime", Clock)
    return make_bundle(tmp_path)


def make_bundle(tmp_path):
    sources = []

    def provenance(name):
        raw = f"invented {name}".encode()
        digest = hashlib.sha256(raw).hexdigest()
        (tmp_path / digest).write_bytes(raw)
        sources.append(
            dict(
                kind="PUBLIC_REFERENCE",
                source_id=name,
                source_sha256=digest,
                retrieved_at="2026-12-28T01:00:00Z",
                rights_status="PERMITTED",
                source_url=f"https://example.invalid/{name}",
                terms_reference="fixture only",
            )
        )
        return dict(source_id=name, artifact_id=name, sha256=digest, source_kind="PUBLIC_REFERENCE")

    calendar = provenance("calendar")
    ticks = provenance("ticks")
    sessions = []
    for day in refs.DAYS:
        times = dict(open_at=f"{day}T09:15:00+05:30", close_at=f"{day}T15:30:00+05:30")
        sessions.append(
            dict(
                **times,
                session_id=f"NSE-{day}",
                trade_date=str(day),
                kind="REGULAR",
                segments=[dict(**times, kind="CONTINUOUS")],
                available_at=times["open_at"],
                provenance=calendar,
            )
        )
    instruments = [
        dict(
            symbol=s,
            instrument_id=s,
            isin=isin,
            tick_size="0.05",
            lot_size=1,
            series="EQ",
            status="ACTIVE",
            available_at="2026-12-10T00:00:00Z",
            effective_from=sessions[0]["open_at"],
            effective_to=sessions[-1]["close_at"],
            provenance=ticks,
        )
        for s, isin in refs.reader.SAMPLE.items()
    ]
    return dict(
        as_of="2026-12-29T01:00:00Z", sources=sources, sessions=sessions, instruments=instruments
    )


def save(path, bundle):
    raw = json.dumps(bundle).encode()
    (path / "references.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def check(path, bundle):
    return refs.review(path, save(path, bundle), reviewed_at=REVIEWED_AT)


def test_pinned_review_tick_change(tmp_path, bundle, monkeypatch, capsys):
    first = bundle["instruments"][0]
    change = "2026-12-16T03:45:00Z"
    bundle["instruments"].append(dict(first, effective_from=change, tick_size="0.01"))
    first["effective_to"] = change
    pin = save(tmp_path, bundle)
    monkeypatch.setattr(sys, "argv", ["review", str(tmp_path), "--sha256", pin])
    assert cli.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report == refs.review(tmp_path, pin, reviewed_at=REVIEWED_AT)
    assert report["status"] == "REVIEW" and not report["findings"]
    assert report["expected"] == len(report["covered"]) == 25
    assert all(not row["retrieved_by_open"] for row in report["covered"])
    assert report["price_alignment"] == report["source_authenticity"] == "NOT_CHECKED"
    assert [r["tick_size"] for r in report["covered"] if r["symbol"] == "RELIANCE"] == [
        "0.0500",
        "0.0500",
        "0.0100",
        "0.0100",
        "0.0100",
    ]


@pytest.mark.parametrize(
    "field,value",
    [
        ("isin", "INE009A01021"),
        ("series", "BE"),
        ("instrument_id", "INFY"),
        ("lot_size", 2),
        ("tick_size", "0.00001"),
        ("tick_size", 0.05),
        ("tick_size", "0"),
    ],
)
def test_invalid_identity_or_tick(tmp_path, bundle, field, value):
    bundle["instruments"][0][field] = value
    with pytest.raises(ValueError):
        check(tmp_path, bundle)


@pytest.mark.parametrize(
    "field,value",
    [
        ("available_at", "2026-12-14T03:45:01Z"),
        ("effective_from", "2026-12-14T03:45:01Z"),
        ("effective_to", "2026-12-18T09:59:59Z"),
        ("status", "INACTIVE"),
    ],
)
def test_full_session_required(tmp_path, bundle, field, value):
    bundle["instruments"][0][field] = value
    result = check(tmp_path, bundle)
    assert result["status"] == "BLOCKED"
    assert len(result["findings"]) == (5 if field == "status" else 1)
    assert result["findings"][0]["code"] == "INSTRUMENT_UNVERIFIED"


@pytest.mark.parametrize(
    "case", ["late", "special", "auction", "missing", "duplicate", "early_close"]
)
def test_calendar(tmp_path, bundle, case):
    sessions = bundle["sessions"]
    day = sessions[0]
    if case == "late":
        day["available_at"] = "2026-12-14T03:45:01Z"
    elif case == "special":
        day["kind"] = "SPECIAL"
    elif case == "auction":
        day["segments"][0]["kind"] = "AUCTION"
    elif case == "missing":
        sessions.pop(0)
    elif case == "duplicate":
        sessions.append(dict(day, session_id="other"))
    else:
        day["close_at"] = day["segments"][0]["close_at"] = "2026-12-14T09:59:00Z"
    report = check(tmp_path, bundle)
    assert len(report["covered"]) == 20
    assert report["status"] == "BLOCKED"
    assert {r["code"] for r in report["findings"]} == {"SESSION_UNVERIFIED"}


def test_roster_independent_of_inputs(tmp_path, bundle):
    instruments = bundle["instruments"]
    instruments.pop()
    instruments.append(dict(instruments[0], effective_from="2026-12-18T09:59:00Z"))
    report = check(tmp_path, bundle)
    assert len(report["covered"]) == 19
    assert [r["code"] for r in report["findings"]].count("MISSING") == 5
    assert [r["code"] for r in report["findings"]].count("AMBIGUOUS") == 1


@pytest.mark.parametrize(
    "case", ["hash", "artifact", "denied", "late", "missing", "tamper", "future", "synthetic"]
)
def test_sources(tmp_path, bundle, case):
    src = bundle["sources"][0]
    path = tmp_path / src["source_sha256"]
    if case == "hash":
        bundle["sessions"][0]["provenance"]["sha256"] = "0" * 64
    elif case == "artifact":
        bundle["sessions"][0]["provenance"]["artifact_id"] = "other"
    elif case == "denied":
        src["rights_status"] = "DENIED"
    elif case == "late":
        src["retrieved_at"] = "2026-12-29T01:00:01Z"
    elif case == "missing":
        path.unlink()
    elif case == "tamper":
        path.write_bytes(b"changed")
    elif case == "future":
        bundle["as_of"] = "2027-01-01T00:00:00Z"
    else:
        src.pop("source_url")
        src.update(kind="SYNTHETIC", generator_id="test", generator_version="1", seed=1)
        # Keep calendar provenance consistent to isolate the public-source requirement.
        for session in bundle["sessions"]:
            session["provenance"]["source_kind"] = "SYNTHETIC"
    with pytest.raises(ValueError, match="^Invalid source$" if case == "synthetic" else None):
        check(tmp_path, bundle)


def test_pin_and_duplicate_keys(tmp_path, bundle, monkeypatch, capsys):
    pin = save(tmp_path, bundle)
    path = tmp_path / "references.json"
    raw = b'{"as_of":"sensitive",' + path.read_bytes()[1:]
    path.write_bytes(raw)
    for digest in (pin, hashlib.sha256(raw).hexdigest()):
        monkeypatch.setattr(sys, "argv", ["review", str(tmp_path), "--sha256", digest])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        output = capsys.readouterr()
        assert not output.out and "sensitive" not in output.err


def test_both_sources_needed_by_open(tmp_path, bundle):
    for session in bundle["sessions"]:
        session["available_at"] = "2026-12-10T00:00:00Z"
    for source in bundle["sources"]:
        source["retrieved_at"] = "2026-12-14T03:45:00Z"
    assert all(row["retrieved_by_open"] for row in check(tmp_path, bundle)["covered"])
    bundle["sources"][0]["retrieved_at"] = "2026-12-14T03:45:01Z"
    assert sum(row["retrieved_by_open"] for row in check(tmp_path, bundle)["covered"]) == 20


def test_cli_missing_calendar_blocks(tmp_path, bundle, monkeypatch, capsys):
    bundle["sessions"].pop()
    pin = save(tmp_path, bundle)
    monkeypatch.setattr(sys, "argv", ["review", str(tmp_path), "--sha256", pin])
    assert cli.main() == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
