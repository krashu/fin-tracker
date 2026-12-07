"""Bounds for client-supplied dates that drive a day-by-day sweep.

The net-worth and portfolio sweeps walk one iteration per calendar day from the first record to
the requested date, so an unbounded date is a cost knob (year 9999 is ~3M iterations) and the
lookback arithmetic overflows ``date`` near year 1. Refuse both ends up front.
"""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import HTTPException, status

from app.core import clock

MIN_SWEEP_DATE = date(1900, 1, 1)


def require_plausible_date(value: date | None, *, name: str) -> None:
    """422 unless ``value`` is unset or within [1900-01-01, tomorrow IST].

    Tomorrow, not today, so a client a day ahead of the IST business date isn't refused.
    The detail never echoes the input.
    """
    if value is None:
        return
    if value < MIN_SWEEP_DATE or value > clock.today() + timedelta(days=1):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{name} must be between {MIN_SWEEP_DATE.isoformat()} and tomorrow",
        )
