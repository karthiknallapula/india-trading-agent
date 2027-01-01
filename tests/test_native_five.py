"""Fixed five-minute capture tests. No live HTTP or real credentials."""

import base64
import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_connectivity import AT
from test_instrument_snapshots import capture, equity
from test_pilot_reconciliation import LATER, batch

from trading.data import native_five as native
from trading.data.analytics_reader import __main__ as reader
from trading.data.connectivity import __main__ as pilot
from trading.data.connectivity import archive
from trading.data.connectivity.scope import DAYS, OPEN
from trading.data.history_quality import MINUTE
from trading.data.native_five import __main__ as cli
from trading.domain.reference import IST

NOW = LATER + timedelta(hours=1)


def encode(rows):
    return base64.b64encode(json.dumps({"status": "success", "data": {"candles": rows}}).encode())


def inputs():
    # Six windows containing large volume spikes across three instrument days.
    lines = batch().splitlines()
    output = []
    for n, line in enumerate(lines):
        name, encoded = line.split()
        rows = json.loads(base64.b64decode(encoded))["data"]["candles"]
        for row in rows:
            if n < 3 and row[0][:10] == str(DAYS[n]) and row[0][11:16] in ("09:26", "12:16"):
                row[5] = 123456
        output.append(name + b" " + encode(rows))
    return b"\n".join(output)


def payload(edit=None, *, after_close_volume=999, spikes=True):
    lines = []
    for n, symbol in enumerate(reader.SAMPLE):
        rows = []
        for day in DAYS:
            opening = datetime.combine(day, OPEN, IST)
            for i in range(0, 375, 5):
                volume = 2010 + 5 * i
                if spikes and n < 3 and day == DAYS[n] and i in (10, 180):
                    volume += 123456 - (401 + i)
                rows.append([(opening + i * MINUTE).isoformat(), 100, 101, 99, 100, volume, 0])
            for i, v in ((375, 0), (380, after_close_volume)):
                rows.append([(opening + i * MINUTE).isoformat(), 888, 888, 888, 888, v, 0])
        if edit and n == 0:
            edit(rows)
        lines.append(reader._path(symbol, 5).encode() + b" " + encode(rows[::-1]))
    return b"\n".join(lines)


@pytest.fixture(scope="module")
def reference(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LOCALAPPDATA", str(tmp_path_factory.mktemp("reference")))
        body = inputs()
        capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
        report = pilot._save(*pilot._batch(body, AT), AT)
        archive.store(body, LATER)
        return native.prepare(report, NOW)


@pytest.fixture(autouse=True)
def local(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def test_exact_match_and_replay(reference):
    pin = native.store(payload(), reference, NOW)
    result = native.compare(pin, reference, NOW)
    assert result["expected"] == result["matched"] == result["compared"] == 1875
    assert result["independent_bars_compared"] == 0 and result["status"] == "REVIEW"
    assert result["native_after_close_excluded"] == dict(zero=25, positive=25)
    assert len(result["priority_windows"]) == 6
    assert all(r["outcome"] == "match" for r in result["priority_windows"])
    assert pin == native.store(payload(), reference, NOW)
    with pytest.raises(ValueError):
        native.compare(pin, replace(reference, history="f" * 64), NOW)
    with pytest.raises(ValueError):
        native.compare(pin, reference, LATER)
    with pytest.raises(ValueError):
        native.store(payload(), reference, LATER)


def test_missing_and_exact_field_differences(reference):
    def edit(rows):
        rows[2][1:6] = [101, 102, 98, 99, 1000]
        rows[3][2] = 101.000000000001
        rows.pop(36)

    result = native.compare(native.store(payload(edit), reference, NOW), reference, NOW)
    assert result["status"] == "BLOCKED"
    assert result["missing"] == 1 and result["mismatched"] == 2 and result["matched"] == 1872
    assert result["field_mismatches"] == dict(open=1, high=2, low=1, close=1, volume=1)
    assert {r["outcome"] for r in result["priority_windows"]} == {"match", "missing", "mismatch"}


@pytest.mark.parametrize(
    "edit",
    [
        lambda rows: rows.append(rows[0]),
        lambda rows: rows[0].__setitem__(0, "2026-12-14T09:16:00+05:30"),
        lambda rows: rows[0].__setitem__(0, "2026-12-14T09:10:00+05:30"),
        lambda rows: rows[0].__setitem__(0, "2026-12-14T15:40:00+05:30"),
        lambda rows: rows[0].__setitem__(0, "2026-12-14T09:15:00+00:00"),
        lambda rows: rows[0].__setitem__(5, 0),
        lambda rows: rows[0].__setitem__(2, 90),
        lambda rows: rows.clear(),
    ],
)
def test_invalid_response_never_saved(edit, tmp_path, reference):
    with pytest.raises(ValueError):
        native.store(payload(edit), reference, NOW)
    assert not list(tmp_path.rglob("*.ita-five"))


def test_scope_and_integrity(reference, tmp_path):
    body = payload()
    lines = body.splitlines()
    for data in (
        body.replace(b"/minutes/5/", b"/minutes/1/"),
        b"\n".join(lines[:-1]),
        b"\n".join(lines[::-1]),
        body + b"\n" + lines[0],
    ):
        with pytest.raises(ValueError):
            native.store(data, reference, NOW)
    pin = native.store(body, reference, NOW)
    (path,) = tmp_path.rglob("*.ita-five")
    path.write_bytes(b"sensitive")
    with pytest.raises(ValueError):
        native.compare(pin, reference, NOW)


def test_fixed_paths_and_shared_quota(monkeypatch, capsys):
    for bad in (True, 0, 2, 15, "5", "../orders"):
        with pytest.raises(ValueError):
            reader._path("TCS", bad)
    for key in ("SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF", "SSLKEYLOGFILE"):
        monkeypatch.delenv(key, raising=False)
    fake = SimpleNamespace(
        platform="win32",
        flags=SimpleNamespace(isolated=True, no_site=True),
        argv=["helper", "history-five"],
        stdout=SimpleNamespace(isatty=lambda: False),
    )
    monkeypatch.setattr(reader, "sys", fake)
    monkeypatch.setattr(reader, "_vault", Mock(return_value=b"fake"))
    monkeypatch.setattr(reader, "_context", Mock())
    monkeypatch.setattr(reader, "_watchdog", Mock())
    get = Mock(return_value=b"{}")
    monkeypatch.setattr(reader, "_get", get)
    assert reader.main() == 0
    assert [(c.args[0], c.args[3]) for c in get.call_args_list] == [(s, 5) for s in reader.SAMPLE]
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == [
        f"/v3/historical-candle/NSE_EQ%7C{isin}/minutes/5/2026-12-18/2026-12-14"
        for isin in reader.SAMPLE.values()
    ]
    fake.argv[1] = "history"
    assert reader.main() == 14 and get.call_count == 5


def test_windows_cli_and_offline_replay(reference, monkeypatch, capsys, tmp_path):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW

    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli, "prepare", Mock(return_value=reference))
    child = Mock(return_value=SimpleNamespace(returncode=0, stdout=payload()))
    monkeypatch.setattr(cli.subprocess, "run", child)

    def run(*args):
        monkeypatch.setattr(cli.sys, "argv", ["five", *args])
        return cli.main()

    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert run("check", "report") == 0
    assert json.loads(capsys.readouterr().out)["priority_windows"] == 6
    assert run("capture", "report", "--retain-private") == 2
    monkeypatch.setattr(cli.sys, "platform", "win32")
    with pytest.raises(SystemExit):
        run("capture", "report")
    child.assert_not_called()
    assert run("capture", "report", "--retain-private") == 0
    result = capsys.readouterr().out
    assert child.call_args.args[0][1:3] == ["-I", "-S"]
    assert child.call_args.args[0][-1] == "history-five" and child.call_args.kwargs["timeout"] == 35
    assert run("compare", "report") == 0
    assert result == capsys.readouterr().out
    (path,) = tmp_path.rglob("*.ita-five")
    assert all(
        x not in result for x in (path.stem, reference.history, "123456", "candles", "raw_base64")
    )
    native.store(payload(), reference, NOW + timedelta(seconds=1))
    assert run("compare", "report") == 2
    assert run("compare", "report", "--native", path.stem) == 0
    child.assert_called_once()


def test_preflight_and_child_failure(reference, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli.sys, "argv", ["five", "capture", "report", "--retain-private"])
    monkeypatch.setattr(cli.sys, "platform", "win32")
    child = Mock(return_value=SimpleNamespace(returncode=14, stdout=b"sensitive"))
    monkeypatch.setattr(cli.subprocess, "run", child)
    assert cli.main() == 2
    child.assert_not_called()
    monkeypatch.setattr(cli, "prepare", Mock(return_value=reference))
    assert cli.main() == 2
    child.assert_called_once()
    output = capsys.readouterr()
    assert "cooldown" in output.err and "sensitive" not in output.err and not output.out
    assert not list(tmp_path.rglob("*.ita-five"))


@pytest.mark.parametrize("level", ["root", "data"])
def test_response_extensions_rejected(level, reference, tmp_path):
    lines = payload().splitlines()
    path, body = lines[0].split()
    doc = json.loads(base64.b64decode(body))
    target = doc if level == "root" else doc["data"]
    target["message"] = "sensitive"
    lines[0] = path + b" " + base64.b64encode(json.dumps(doc).encode())
    with pytest.raises(ValueError, match="extension"):
        native.store(b"\n".join(lines), reference, NOW)
    assert not list(tmp_path.rglob("*.ita-five"))


def test_unclosed_native_bar_rejected():
    row = ["2026-12-18T15:25:00+05:30", 100, 101, 99, 100, 123, 0]
    received = datetime.fromisoformat("2026-12-18T15:29:00+05:30")
    with pytest.raises(ValueError, match="Unclosed"):
        native._parse("TCS", base64.b64decode(encode([row])), received)


def test_recomputed_pin_cannot_hide_inconsistent_metadata(reference):
    pin = native.store(payload(), reference, NOW)
    doc = json.loads(native.private_store.read(pin, *native.STORE))
    doc["responses"][0]["path"] = reader._path("RELIANCE", 1)
    tampered = native.private_store.publish(native.canonical_json(doc), *native.STORE)
    with pytest.raises(ValueError, match="archive mismatch"):
        native.compare(tampered, reference, NOW)


def test_readiness_same_provider_only():
    from trading.data import pilot_alignment

    body = inputs()
    capture([equity(s, i) for s, i in reader.SAMPLE.items()], AT)
    report = pilot._save(*pilot._batch(body, AT), AT)
    archive.store(body, LATER)
    ref = native.prepare(report, NOW)
    pin = native.store(payload(after_close_volume=1), ref, NOW)
    result = pilot_alignment.review(report, NOW, readiness=True, native="auto")
    assert result["same_provider"]["matched"] == 1875
    assert result["same_provider"]["after_close_windows"] == {"match": 45, "partial_equal": 5}
    assert "PARTIAL_AFTER_CLOSE_COVERAGE" in result["blockers"]
    assert "INDEPENDENT_INTRADAY_COMPARISON" in result["blockers"]
    assert result["independent_minutes_compared"] == 0 and result["status"] == "BLOCKED"
    assert pin not in json.dumps(result)
    other = native.store(payload(lambda rows: rows.pop(0)), ref, NOW)
    result = pilot_alignment.review(report, NOW, readiness=True, native=other)
    assert {"NATIVE_FIVE_CONFLICT", "AFTER_CLOSE_CONFLICT"} <= set(result["blockers"])
    with pytest.raises(ValueError):
        pilot_alignment.review(report, NOW, readiness=True, native="auto")
