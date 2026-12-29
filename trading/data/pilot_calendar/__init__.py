"""Retrospective NSE capital market schedule, restricted to the reviewed week."""

import hashlib
from datetime import UTC, date, datetime, time
from pathlib import Path

from trading.domain.reference import IST

from ..analytics_reader import __main__ as reader
from ..connectivity.assessment import PILOT_EXCLUSION_END
from ..connectivity.scope import CLOSE, DAYS, OPEN
from ..history_quality import MINUTE

REVIEWED_AT = datetime(2026, 12, 29, 20, 49, 2, tzinfo=UTC)
# Positive list from the CM holiday, timing and circular review. Never extrapolate.
SCHEDULED = tuple(date(2026, 12, d) for d in (14, 15, 16, 17, 18))
SOURCES = {
    "CMTR71775.pdf": (
        "https://nsearchives.nseindia.in/content/circulars/CMTR71775.pdf",
        "aa97e0afc0ce394097f2fc62631c68e3c2e4c7c23541ed35f21d9fc06b0dcacb",
    ),
    "CMTR77355.zip": (
        "https://nsearchives.nseindia.in/content/circulars/CMTR77355.zip",
        "a14a7c6e32c7d08fd86aa94a96687a9dce1ee118d136c9d1455af0fd0b47bfb4",
    ),
    "CMTR77754.pdf": (
        "https://nsearchives.nseindia.in/content/circulars/CMTR77754.pdf",
        "16b68026f1561bcbab2fe69beb0a73a7f1150c3a1bdc6c438a75e75308b7a440",
    ),
    "holidays": (
        "https://www.nseindia.in/api/holiday-master?type=trading",
        "8903f442b9b3bef9bb1e835112ffae68faab995948d591adc9dcbd6ddd056d6a",
    ),
    "timings": (
        "https://www.nseindia.in/static/market-data/market-timings",
        "f82a20d492d1d7ea79f88d6fcec0fc002ab1c81a9cffa825663e7fbcd179e495",
    ),
    "notices": (
        "https://www.nseindia.in/api/circulars?fromDate=01-12-2026&toDate=18-12-2026",
        "432b758f8b3da01c565ff9287aadf0c2844867446808be092f1254482fad0638",
    ),
}


def verify_sources(directory: Path):
    """Compare local copies with the exact snapshots used for the manual review."""
    for name, (_, digest) in SOURCES.items():
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing source")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("Changed source")


def schedule(directory=None):
    if DAYS != SCHEDULED or (OPEN, CLOSE, PILOT_EXCLUSION_END) != (
        time(9, 15),
        time(15, 30),
        time(15, 40),
    ):
        raise ValueError("Pilot outside reviewed schedule")
    if directory is not None:
        verify_sources(directory)
    return dict(
        scope="NSE-CM",
        reviewed_at=REVIEWED_AT.isoformat(),
        status="REVIEW",
        retrospective_only=True,
        source_bytes_checked=directory is not None,
        scheduled_dates=[d.isoformat() for d in SCHEDULED],
        continuous_ist=["09:15", "15:30"],
        eligible_closing_auction_ist=["15:30", "15:40"],
        actual_interruptions="UNVERIFIED",
        historical_auction_eligibility="UNVERIFIED",
    )


def compare(daily, reviewed_at, session_gaps):
    """Compare timestamps independently of ticks and provider price basis."""
    if reviewed_at < REVIEWED_AT:
        return {"status": "NOT_AVAILABLE_AT_CUTOFF"}
    result = schedule()
    if set(daily) != {(s, d) for s in reader.SAMPLE for d in SCHEDULED}:
        raise ValueError("Incomplete calendar scope")
    dates = []
    for day in SCHEDULED:
        opening = datetime.combine(day, OPEN, IST)
        expected = tuple(opening + i * MINUTE for i in range(375))
        for symbol in reader.SAMPLE:
            if tuple(row.start for row in daily[symbol, day]) != expected:
                raise ValueError("Calendar grid mismatch")
        dates.append(
            dict(
                day=day.isoformat(),
                grid_matches=len(reader.SAMPLE),
                dated_session_record="UNVERIFIED" if day.isoformat() in session_gaps else "COVERED",
            )
        )
    result["dates"] = dates
    return result
