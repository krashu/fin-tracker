"""Yahoo Finance v8 chart parser (PRD §F7, ADR-0022 rule 21).

Pure: ``bytes`` -> :class:`YahooChart`. No DB, no logging, no network: the provider fetches
the JSON and owns I/O.

    {"chart": {"result": [{"meta": {"currency": "USD", "gmtoffset": -18000,
                                    "currentTradingPeriod": {"regular": {"start": .., "end": ..}}},
                           "timestamp": [..],
                           "indicators": {"quote": [{"close": [..]}]},
                           "events": {"splits": {"<epoch>": {"date": .., "numerator": ..,
                                                              "denominator": ..}}}}],
               "error": null}}

Bars are stamped at the exchange's open, so each is dated by the exchange-local date
(``meta.gmtoffset``). The closes are **as Yahoo reports them**, split-adjusted or not; the
provider rebases them.

**Unclosed session.** A bar whose session is still open holds a live price, not a close.
``meta.currentTradingPeriod.regular`` is the current session: when ``now`` is before its end,
every bar dated on or after the local date of its start is dropped. Without that block, bars
dated today or later (exchange-local) are dropped, since a live bar can't be told from a close.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from app.parsers.base import ParserError


class YahooChartParseError(ParserError):
    """The body is not a usable chart payload, or Yahoo reported an error other than not-found."""


class YahooChartNotFound(ParserError):
    """Yahoo answered, and it has no data for the symbol (``chart.error`` says so)."""


@dataclass(frozen=True, slots=True)
class YahooBar:
    day: date  # exchange-local
    close: Decimal


@dataclass(frozen=True, slots=True)
class YahooSplit:
    day: date  # exchange-local ex-date
    numerator: Fraction  # 10-for-1 -> numerator 10, denominator 1
    denominator: Fraction


@dataclass(frozen=True, slots=True)
class YahooChart:
    bars: list[YahooBar]  # ascending by day, closed sessions only
    splits: list[YahooSplit]  # ascending by day
    currency: str | None


def _fraction(value: object) -> Fraction:
    if isinstance(value, bool):
        raise TypeError("bool is not a number")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(repr(value))
    return Fraction(str(value))


def _local_day(epoch_s: float, offset: timedelta) -> date:
    return (datetime.fromtimestamp(int(epoch_s), UTC) + offset).date()


def _epoch_seconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


def parse_yahoo_chart(raw: bytes, *, now: datetime) -> YahooChart:
    """Parse a chart body into closed-session bars, splits and currency.

    ``now`` is the current instant (timezone-aware; naive is read as UTC).

    Raises:
        YahooChartNotFound: ``chart.error`` says the symbol is not found or has no data.
        YahooChartParseError: any other bad shape, or any other ``chart.error``.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise YahooChartParseError("Yahoo response is not valid JSON") from e
    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise YahooChartParseError("Yahoo response has no chart object")

    error = chart.get("error")
    if error:
        fields = error if isinstance(error, dict) else {}
        text = f"{fields.get('code')}: {fields.get('description')}"
        if "not found" in text.lower() or "no data" in text.lower():
            raise YahooChartNotFound(f"Yahoo: {text}")
        raise YahooChartParseError(f"Yahoo: {text}")
    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise YahooChartParseError("Yahoo returned no result")
    result = results[0]

    raw_meta = result.get("meta")
    meta: dict = raw_meta if isinstance(raw_meta, dict) else {}
    try:
        offset = timedelta(seconds=int(meta.get("gmtoffset") or 0))
    except (TypeError, ValueError) as e:
        raise YahooChartParseError("Yahoo gmtoffset is not a number") from e

    splits: list[YahooSplit] = []
    events = result.get("events")
    raw_splits = events.get("splits") if isinstance(events, dict) else None
    for event in raw_splits.values() if isinstance(raw_splits, dict) else ():
        try:
            num, den = _fraction(event["numerator"]), _fraction(event["denominator"])
            if num <= 0 or den <= 0:
                continue
            splits.append(YahooSplit(_local_day(event["date"], offset), num, den))
        except (KeyError, TypeError, ValueError, OverflowError, OSError, ZeroDivisionError):
            continue  # a bad split entry must not lose the series
    splits.sort(key=lambda s: s.day)

    cutoff = _first_unclosed_day(meta, now, offset)

    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    first_quote = quotes[0] if isinstance(quotes, list) and quotes else {}
    closes = (first_quote.get("close") if isinstance(first_quote, dict) else None) or []
    if not isinstance(timestamps, list) or not isinstance(closes, list):
        raise YahooChartParseError("Yahoo timestamp/close are not lists")

    by_day: dict[date, Decimal] = {}
    for stamp, close in zip(timestamps, closes, strict=False):
        if close is None:
            continue  # halted / holiday placeholder bar
        if isinstance(close, bool) or not isinstance(close, int | float):
            raise YahooChartParseError("Yahoo close is not a number")
        value = Decimal(repr(float(close)))
        if not value.is_finite():
            raise YahooChartParseError("Yahoo close is not finite")
        try:
            day = _local_day(stamp, offset)
        except (TypeError, ValueError, OverflowError, OSError) as e:
            raise YahooChartParseError("Yahoo timestamp is not an epoch") from e
        if day >= cutoff or value <= 0:
            continue
        by_day[day] = value

    currency = meta.get("currency")
    return YahooChart(
        bars=[YahooBar(day, by_day[day]) for day in sorted(by_day)],
        splits=splits,
        currency=currency.upper() if isinstance(currency, str) and len(currency) == 3 else None,
    )


def _first_unclosed_day(meta: dict, now: datetime, offset: timedelta) -> date:
    """The earliest date whose bar is not a close yet: bars on or after it are dropped."""
    period = meta.get("currentTradingPeriod")
    regular = period.get("regular") if isinstance(period, dict) else None
    if isinstance(regular, dict):
        start = _epoch_seconds(regular.get("start"))
        end = _epoch_seconds(regular.get("end"))
        if start is not None and end is not None:
            if now.timestamp() < end:
                return _local_day(start, offset)
            return date.max  # the current session has closed: every bar is a close
    # No trading period to tell whether today's session has closed: fail safe and treat
    # today's bar as live. Losing one day heals on the next run; a fake close does not.
    return _local_day(now.timestamp(), offset)
