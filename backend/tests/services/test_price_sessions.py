"""Session calendars: which close a feed should have published, and when a miss is a holiday
(ADR-0022 rules 9 and 22).

June 2026 is in EDT: Mon 2026-06-22 ... Fri 2026-06-26, Sat 06-27.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.core.clock import BUSINESS_TZ
from app.services.market_pricing.sessions import (
    AMFI,
    NSE,
    US,
    Calendar,
    calendar_for,
    deadline,
    latest_session,
    session_on_or_before,
)
from app.services.market_pricing.symbols import resolve_price_key

PREV_FRI = date(2026, 6, 19)
MON, TUE, WED, THU, FRI, SAT, SUN = (
    date(2026, 6, 22),
    date(2026, 6, 23),
    date(2026, 6, 24),
    date(2026, 6, 25),
    date(2026, 6, 26),
    date(2026, 6, 27),
    date(2026, 6, 28),
)


def ist(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=BUSINESS_TZ)


def utc(y: int, mo: int, d: int, hour: int, minute: int = 0) -> datetime:
    return datetime(y, mo, d, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize("cal", [NSE, AMFI, US], ids=lambda c: c.name)
def test_weekend_gives_friday(cal: Calendar) -> None:
    assert latest_session(cal, ist(SAT, 10, 30)) == FRI


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (ist(MON, 15, 30), PREV_FRI),
        (ist(MON, 15, 40), MON),
        (ist(TUE, 9), MON),
    ],
)
def test_nse_latest_session(now: datetime, expected: date) -> None:
    assert latest_session(NSE, now) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (ist(MON, 20), PREV_FRI),
        (ist(MON, 22), MON),
        (ist(TUE, 9), MON),
    ],
)
def test_amfi_latest_session(now: datetime, expected: date) -> None:
    assert latest_session(AMFI, now) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (ist(TUE, 8), MON),
        (ist(TUE, 1, 40), PREV_FRI),  # Mon 16:10 EDT
        (ist(TUE, 1, 50), MON),  # Mon 16:20 EDT
    ],
)
def test_us_latest_session(now: datetime, expected: date) -> None:
    assert latest_session(US, now) == expected


def test_naive_now_counts_as_utc() -> None:
    assert latest_session(US, datetime(2026, 6, 22, 20, 10)) == PREV_FRI
    assert latest_session(US, datetime(2026, 6, 22, 20, 20)) == MON


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Fri 2026-03-06 is EST (UTC-5); 16:15 EST = 21:15 UTC.
        (utc(2026, 3, 6, 21, 10), date(2026, 3, 5)),
        (utc(2026, 3, 6, 21, 20), date(2026, 3, 6)),
        # DST began Sun 2026-03-08 (07:00 UTC); Mon 2026-03-09 is EDT, 16:15 EDT = 20:15 UTC.
        (utc(2026, 3, 9, 20, 10), date(2026, 3, 6)),
        (utc(2026, 3, 9, 20, 20), date(2026, 3, 9)),
        # Fri 2026-10-30 is still EDT.
        (utc(2026, 10, 30, 20, 10), date(2026, 10, 29)),
        (utc(2026, 10, 30, 20, 20), date(2026, 10, 30)),
        # DST ended Sun 2026-11-01 (06:00 UTC); Mon 2026-11-02 is EST, 16:15 EST = 21:15 UTC.
        (utc(2026, 11, 2, 21, 10), date(2026, 10, 30)),
        (utc(2026, 11, 2, 21, 20), date(2026, 11, 2)),
    ],
)
def test_us_session_across_dst_switches(now: datetime, expected: date) -> None:
    assert latest_session(US, now) == expected


@pytest.mark.parametrize(
    ("cal", "session", "expected"),
    [
        (NSE, MON, ist(MON, 18)),
        (AMFI, FRI, ist(SAT, 10)),
        (US, MON, ist(TUE, 6)),
    ],
)
def test_deadline(cal: Calendar, session: date, expected: datetime) -> None:
    got = deadline(cal, session)
    assert got == expected
    assert got.utcoffset() is not None
    assert got.utcoffset().total_seconds() == 0  # aware UTC


def test_session_on_or_before() -> None:
    assert session_on_or_before(NSE, SUN) == FRI
    assert session_on_or_before(NSE, SAT) == FRI
    assert session_on_or_before(US, WED) == WED


@pytest.mark.parametrize(
    ("price_key", "cal"),
    [
        ("INF209KA12Z1", AMFI),
        ("AMFI:120716", AMFI),
        ("NSE:TCS", NSE),
        ("BSE:500180", NSE),
        ("INDEX:NSEI", NSE),
        ("NASDAQ:AAPL", US),
        ("YAHOO:BRK-B", US),
    ],
)
def test_calendar_for(price_key: str, cal: Calendar) -> None:
    assert calendar_for(resolve_price_key(price_key)) is cal


def test_calendar_for_fx_is_refused() -> None:
    with pytest.raises(ValueError, match="fx"):
        calendar_for(resolve_price_key("FX:USDINR"))
