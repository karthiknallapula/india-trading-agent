"""Offline, retrospective NSE security observations for the December pilot."""

import csv
import gzip
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from decimal import Decimal

from ..analytics_reader import __main__ as reader
from ..connectivity.scope import DAYS

REVIEWED_AT = datetime(2026, 12, 30, 6, 7, 28, tzinfo=UTC)
MONTH_END = "BhavCopy_NSE_CM_0_0_0_20261130_F_0000.csv.zip"
PINS = {
    MONTH_END: "5f841ea34bd352e8d0f3f8efd58f6c62552de193740e2593cd8cd6a909f07e2c",
    "CMTR73845.zip": "94f9288a24e815265feb03023f997ecc3a4993cbc1445b0b20383beb7c4c7239",
    "CMTR73927.zip": "11988491ecb0088222614ae240995b6ef8881628757c903a959dd79c910a7479",
    "NSE_CM_security_14122026.csv.gz": (
        "21aab692ef2f0ee112c9f3976142183b24dbf01110fe311c6cab0dc5a1cfe5e5"
    ),
    "NSE_CM_security_15122026.csv.gz": (
        "d547486b8237a5fa0da9e26d66e3e01b4615eb3c381cd2b3cf4d7f79829071c5"
    ),
    "NSE_CM_security_16122026.csv.gz": (
        "3c6ed96c1f51748134b7b2a58443b338e683ba712a4a7fa96eebf7d69e93a1e7"
    ),
    "NSE_CM_security_17122026.csv.gz": (
        "874893c9b45f2e63abc5b625c1eb93e1e6204798a26da70b0bdc4804edfe2455"
    ),
    "NSE_CM_security_18122026.csv.gz": (
        "bce79fe5bcf80351bac8abb4838ae08cbf2bdc00a755c6393690555f35d7d9d4"
    ),
}


def _read(path, pin):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing evidence")
    with path.open("rb") as stream:
        raw = stream.read(3_000_001)
    if len(raw) > 3_000_000 or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("Unexpected source bytes")
    return raw


def _stocks(raw):
    rows = csv.reader(io.StringIO(raw.decode("ascii")), strict=True)
    header = next(rows, [])
    if not header or len(set(header)) != len(header):
        raise ValueError("Invalid columns")
    series = header.index("SctySrs")
    ticker = header.index("TckrSymb")
    isin = header.index("ISIN")
    found = {}
    for row in rows:
        if len(row) != len(header):
            raise ValueError("Invalid row")
        symbol = row[ticker]
        if row[series] != "EQ" or (
            symbol not in reader.SAMPLE and row[isin] not in reader.SAMPLE.values()
        ):
            continue
        if symbol in found or reader.SAMPLE.get(symbol) != row[isin]:
            raise ValueError("Conflicting identity")
        found[symbol] = dict(zip(header, row, strict=True))
    if found.keys() != reader.SAMPLE.keys():
        raise ValueError("Incomplete roster")
    return found


def _band(price):
    # CMTR/73927 section 3.3, EQ stocks excluding ETFs.
    if not price.is_finite() or price <= 0:
        raise ValueError("Invalid close")
    if price < 250:
        return 1
    for upper, tick in ((1000, 5), (5000, 10), (10000, 50), (20000, 100)):
        if price <= upper:
            return tick
    return 500


def _check(stock, prior):
    if (prior["TradDt"], prior["BizDt"], prior["Sgmt"], prior["Src"], prior["FinInstrmTp"]) != (
        "2026-11-30",
        "2026-11-30",
        "CM",
        "NSE",
        "STK",
    ):
        raise ValueError("Wrong month end")
    if (
        not stock["FinInstrmId"].isdigit()
        or stock["FinInstrmId"] != prior["FinInstrmId"]
        or stock["NewBrdLotQty"] != "1"
        or stock["DelFlg"] != "N"
    ):
        raise ValueError("Unexpected security")
    tick = _band(Decimal(prior["ClsPric"]))
    if stock["BidIntrvl"] != str(tick) or stock["TickSz"] != "":
        raise ValueError("Inconsistent tick")
    if (
        stock["ElgbltyNrmlMkt"] != "1"
        or stock["SctyStsNrmlMkt"] != "6"
        or stock["ElgbltyClsgAuctnSsn"] not in ("0", "1")
    ):
        raise ValueError("Unexpected market flags")
    return dict(
        tick_inr=f"{tick // 100}.{tick % 100:02d}",
        normal_eligible=True,
        normal_status="PRICE_DISCOVERY",
        cas_eligible=stock["ElgbltyClsgAuctnSsn"] == "1",
    )


def review(directory):
    # Check the fixed digests before decoding any compressed data.
    files = {name: _read(directory / name, pin) for name, pin in PINS.items()}
    with zipfile.ZipFile(io.BytesIO(files[MONTH_END])) as z:
        prior = _stocks(z.read(MONTH_END.removesuffix(".zip")))
    dates = {}
    for day in DAYS:
        stocks = _stocks(gzip.decompress(files[f"NSE_CM_security_{day:%d%m%Y}.csv.gz"]))
        dates[day.isoformat()] = {s: _check(stocks[s], prior[s]) for s in reader.SAMPLE}
    return dict(
        schema_version=1,
        scope="NSE-CM-EQ",
        status="REVIEW",
        retrospective_only=True,
        reviewed_at=REVIEWED_AT.isoformat(),
        available_by_open="UNVERIFIED",
        price_basis="UNVERIFIED",
        source_sha256=PINS,
        instrument_days=sum(map(len, dates.values())),
        dates=dates,
    )


SUMMARY_PIN = "51a8f76f676b4d79bd62d687ba70c5a8192574c687d03bce830cb28de50530b2"


def cross_check(path, reviewed_at, covered):
    if reviewed_at < REVIEWED_AT:
        raise ValueError("NSE review unavailable at cutoff")
    report = json.loads(_read(path, SUMMARY_PIN))
    dates = report["dates"]
    if (
        report["source_sha256"] != PINS
        or set(dates) != {d.isoformat() for d in DAYS}
        or any(set(rows) != reader.SAMPLE.keys() for rows in dates.values())
    ):
        raise ValueError("NSE scope mismatch")
    for (symbol, day), record in covered.items():
        if Decimal(record["tick_size"]) != Decimal(dates[day.isoformat()][symbol]["tick_inr"]):
            raise ValueError("Dated tick conflict")
    return dict(
        observed_days=report["instrument_days"],
        reference_ticks_compared=len(covered),
        cas_eligible_days=sum(r["cas_eligible"] for rows in dates.values() for r in rows.values()),
        available_by_open=report["available_by_open"],
        retrospective_only=True,
    )
