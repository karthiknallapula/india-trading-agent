import hashlib
import json
from datetime import timedelta

import pytest

from trading.data.pilot_daily import sessions as s

NOW = s.OBSERVED + timedelta(days=1)


@pytest.fixture
def inventory():
    dates = {str(d): {k: dict(volume=1000) for k in s.reader.SAMPLE} for d in s.DAYS}
    rows = [
        dict(
            symbol=k,
            day=d,
            regular_gap_shares=150,
            later_shares=100,
            residual_shares=50,
            later_minutes=10,
        )
        for d in dates
        for k in s.reader.SAMPLE
    ]
    return rows, dates


@pytest.fixture
def bundle(tmp_path):
    data = b"synthetic quantities"
    digest = hashlib.sha256(data).hexdigest()
    (tmp_path / digest).write_bytes(data)
    return dict(
        scope="NSE-CM-EQ-F1",
        unit="SHARES",
        as_of="2026-12-30T08:20:00Z",
        volume_sha256=s.volume.VOLUME_PIN,
        sources=[
            dict(
                kind="PUBLIC_REFERENCE",
                source_id="fixture",
                source_sha256=digest,
                retrieved_at="2026-12-29T00:00:00Z",
                rights_status="PERMITTED",
                source_url="https://example.invalid/sessions",
                terms_reference="fixture only",
            )
        ],
        records=[
            dict(
                symbol="TCS",
                day="2026-12-18",
                isin=s.reader.SAMPLE["TCS"],
                source_id="fixture",
                pre_open=20,
                continuous=830,
                closing_auction=100,
                post_close=50,
            )
        ],
    )


def write(tmp_path, bundle):
    path = tmp_path / "quantities.json"
    raw = json.dumps(bundle).encode()
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


def test_missing_and_ranking(inventory, monkeypatch):
    rows, dates = inventory
    rows[-1].update(regular_gap_shares=160, residual_shares=60)
    result = s.reconcile(rows, dates, NOW)
    assert result["outcomes"] == {"MISSING": 25}
    assert result["provider_example"] == "DIFFERENT"
    assert result["priority"][0]["symbol"] == rows[-1]["symbol"]
    assert result["priority"] == s.reconcile(rows[::-1], dates, NOW)["priority"]
    monkeypatch.setattr(s, "EXAMPLE", hashlib.sha256(b"RELIANCE|2026-12-17|950|1000").hexdigest())
    assert s.reconcile(rows, dates, s.OBSERVED)["provider_example"] == "MATCH"
    with pytest.raises(ValueError):
        s.reconcile(rows[:-1], dates, NOW)
    rows[0]["later_shares"] = 1
    with pytest.raises(ValueError):
        s.reconcile(rows, dates, NOW)


@pytest.mark.parametrize(
    "pre,regular,auction,minutes,outcome",
    [
        (20, 830, 100, 10, "POST_CLOSE_FITS"),
        (20, 850, 100, 10, "PRE_OPEN_AND_POST_CLOSE_FIT"),
        (0, 850, 100, 10, "ZERO_PRE_OPEN"),
        (20, 830, 100, 9, "PARTIAL"),
        (20, 830, 110, 9, "PARTIAL"),
        (20, 830, 110, 10, "CONFLICT"),
        (20, 830, 90, 9, "CONFLICT"),
        (20, 840, 100, 10, "CONFLICT"),
    ],
)
def test_quantities(inventory, tmp_path, bundle, pre, regular, auction, minutes, outcome):
    bundle["records"][0].update(
        pre_open=pre,
        continuous=regular,
        closing_auction=auction,
        post_close=1000 - pre - regular - auction,
    )
    for row in inventory[0]:
        row["later_minutes"] = minutes
    result = s.reconcile(*inventory, NOW, *write(tmp_path, bundle))
    assert result["outcomes"] == {"MISSING": 24, outcome: 1}
    assert result["status"] == ("BLOCKED" if outcome == "CONFLICT" else "REVIEW")
    assert result["attribution"] == "UNVERIFIED"
    assert "post_close" not in json.dumps(result)


@pytest.mark.parametrize(
    "field,value",
    [
        ("isin", "wrong"),
        ("day", "2026-12-19"),
        ("post_close", 49),
        ("pre_open", -1),
        ("continuous", True),
        ("source_id", "unknown"),
        ("unit", "LOTS"),
        ("volume_sha256", "0" * 64),
        ("retrieved_at", "2026-12-18T10:29:59Z"),
        ("rights_status", "UNKNOWN"),
        ("as_of", "2027-01-01T00:00:00Z"),
    ],
)
def test_invalid(inventory, tmp_path, bundle, field, value):
    for section in [bundle, bundle["records"][0], bundle["sources"][0]]:
        if field in section:
            section[field] = value
            break
    with pytest.raises(ValueError):
        s.reconcile(*inventory, NOW, *write(tmp_path, bundle))


def test_integrity(inventory, tmp_path, bundle):
    path, pin = write(tmp_path, bundle)
    for args in [(path, None), (None, pin), (path, "0" * 64)]:
        with pytest.raises(ValueError):
            s.reconcile(*inventory, NOW, *args)
    bundle["records"] *= 2
    with pytest.raises(ValueError):
        s.reconcile(*inventory, NOW, *write(tmp_path, bundle))
    bundle["records"].pop()
    (tmp_path / bundle["sources"][0]["source_sha256"]).write_bytes(b"changed")
    with pytest.raises(ValueError):
        s.reconcile(*inventory, NOW, *write(tmp_path, bundle))
