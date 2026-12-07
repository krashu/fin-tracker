"""Session calendars for the price feeds (ADR-0022 rules 9 and 22).

Each feed publishes one close per session. A calendar says which session is the newest one the
source should have published at an instant, and when a missing session counts as a holiday.
Sessions are Monday to Friday on the calendar's local date. Holidays are not modelled: rule 9
tries a holiday once after its deadline, then marks it as attempted.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from app.core.clock import BUSINESS_TZ

from .symbols import ResolvedKey

CalendarName = Literal["nse", "amfi", "us"]

_IST_OFFSET = timedelta(hours=5, minutes=30)
_EDT = timedelta(hours=-4)
_EST = timedelta(hours=-5)


def _new_york_offset(instant_utc: datetime) -> timedelta:
    """New York's UTC offset at an aware UTC instant, from the US rule in force since 2007.

    EDT (UTC-4) runs from the second Sunday of March 07:00 UTC (02:00 EST) to the first Sunday
    of November 06:00 UTC (02:00 EDT), and EST (UTC-5) the rest of the year. Hand-written
    because ``zoneinfo`` needs ``tzdata``, which the lockfile does not carry.
    """
    year = instant_utc.year
    march_first = date(year, 3, 1)
    dst_start = march_first + timedelta(days=(6 - march_first.weekday()) % 7 + 7)
    november_first = date(year, 11, 1)
    dst_end = november_first + timedelta(days=(6 - november_first.weekday()) % 7)
    start = datetime(dst_start.year, dst_start.month, dst_start.day, 7, tzinfo=UTC)
    end = datetime(dst_end.year, dst_end.month, dst_end.day, 6, tzinfo=UTC)
    return _EDT if start <= instant_utc < end else _EST


def _ist_offset(_instant_utc: datetime) -> timedelta:
    return _IST_OFFSET


@dataclass(frozen=True, slots=True)
class Calendar:
    name: CalendarName
    offset_at: Callable[[datetime], timedelta]  # local UTC offset at an aware UTC instant
    publish: time  # local time on S from which the close counts as published
    deadline_time: time  # IST wall-clock time of the deadline
    deadline_lag_days: int  # calendar days after S


NSE = Calendar("nse", _ist_offset, time(15, 35), time(18, 0), 0)
AMFI = Calendar("amfi", _ist_offset, time(21, 0), time(10, 0), 1)
US = Calendar("us", _new_york_offset, time(16, 15), time(6, 0), 1)


def calendar_for(resolved: ResolvedKey) -> Calendar:
    """The calendar of a key's source. FX keys are never synced (ADR-0022 rule 8)."""
    if resolved.asset_class == "fx":
        raise ValueError(f"{resolved.price_key}: asset class fx has no session calendar")
    if resolved.asset_class == "mf":
        return AMFI
    return NSE if resolved.currency == "INR" else US


def session_on_or_before(cal: Calendar, day: date) -> date:
    """The newest weekday on or before ``day``."""
    return day - timedelta(days=max(day.weekday() - 4, 0))


def as_utc(now: datetime) -> datetime:
    """``now`` as an aware UTC instant. A naive value counts as UTC."""
    return now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)


def latest_session(cal: Calendar, now: datetime) -> date:
    """The newest weekday session whose publish instant is at or before ``now``.

    A naive ``now`` counts as UTC.
    """
    instant = as_utc(now)
    local = instant + cal.offset_at(instant)
    day = local.date()
    if local.time() < cal.publish:
        day -= timedelta(days=1)
    return session_on_or_before(cal, day)


def deadline(cal: Calendar, session_date: date) -> datetime:
    """When a missing session counts as a holiday, as an aware UTC instant."""
    day = session_date + timedelta(days=cal.deadline_lag_days)
    return datetime.combine(day, cal.deadline_time, tzinfo=BUSINESS_TZ).astimezone(UTC)
