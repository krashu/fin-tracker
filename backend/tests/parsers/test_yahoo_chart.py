"""Tests for the Yahoo v8 chart parser (ADR-0022 rule 21).

Covers bars and currency, the null-close skip, the unclosed-session rule (with and without
``currentTradingPeriod``), the not-found error and malformed bodies. Times are epoch seconds
built from explicit UTC datetimes so no test reads the clock.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction

import pytest

from app.parsers import YahooChartNotFound, YahooChartParseError, parse_yahoo_chart

_NY = -4 * 3600  # US Eastern daylight time


def _ts(y: int, m: int, d: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(y, m, d, hour, minute, tzinfo=UTC).timestamp())


# NYSE opens 09:30 local = 13:30 UTC (EDT).
_MON, _TUE, _WED = _ts(2026, 6, 1, 13, 30), _ts(2026, 6, 2, 13, 30), _ts(2026, 6, 3, 13, 30)


def _body(
    stamps: list[int],
    closes: list[float | None],
    *,
    period: tuple[int, int] | None = None,
    splits: dict | None = None,
    currency: str | None = "USD",
) -> bytes:
    meta: dict = {"gmtoffset": _NY}
    if currency is not None:
        meta["currency"] = currency
    if period is not None:
        meta["currentTradingPeriod"] = {"regular": {"start": period[0], "end": period[1]}}
    result: dict = {
        "meta": meta,
        "timestamp": stamps,
        "indicators": {"quote": [{"close": closes}]},
    }
    if splits is not None:
        result["events"] = {"splits": splits}
    return json.dumps({"chart": {"result": [result], "error": None}}).encode()


def test_bars_splits_and_currency() -> None:
    raw = _body(
        [_MON, _TUE],
        [100.25, 101.5],
        splits={"x": {"date": _WED, "numerator": 2, "denominator": 1}},
        currency="usd",
    )
    chart = parse_yahoo_chart(raw, now=datetime(2026, 6, 10, tzinfo=UTC))
    assert [(b.day, b.close) for b in chart.bars] == [
        (date(2026, 6, 1), Decimal("100.25")),
        (date(2026, 6, 2), Decimal("101.5")),
    ]
    assert [(s.day, s.numerator, s.denominator) for s in chart.splits] == [
        (date(2026, 6, 3), Fraction(2), Fraction(1))
    ]
    assert chart.currency == "USD"


def test_bar_is_dated_in_exchange_local_time() -> None:
    # 01:00 UTC on 2 June is still the evening of 1 June in New York.
    chart = parse_yahoo_chart(
        _body([_ts(2026, 6, 2, 1, 0)], [10.0]), now=datetime(2026, 6, 10, tzinfo=UTC)
    )
    assert chart.bars[0].day == date(2026, 6, 1)


def test_null_close_skipped() -> None:
    chart = parse_yahoo_chart(
        _body([_MON, _TUE], [None, 101.5]), now=datetime(2026, 6, 10, tzinfo=UTC)
    )
    assert [b.day for b in chart.bars] == [date(2026, 6, 2)]


def test_bad_split_entry_skipped() -> None:
    raw = _body(
        [_MON],
        [10.0],
        splits={
            "a": {"date": _TUE, "numerator": 0, "denominator": 1},
            "b": {"date": _TUE},
            "c": {"date": _WED, "numerator": 3, "denominator": 1},
        },
    )
    chart = parse_yahoo_chart(raw, now=datetime(2026, 6, 10, tzinfo=UTC))
    assert [s.numerator for s in chart.splits] == [Fraction(3)]


def _open_session_body() -> bytes:
    # Wednesday's session runs 13:30-20:00 UTC; Wednesday's bar is the live price.
    return _body(
        [_MON, _TUE, _WED],
        [100.0, 101.0, 102.0],
        period=(_ts(2026, 6, 3, 13, 30), _ts(2026, 6, 3, 20, 0)),
    )


def test_bar_in_open_session_dropped_before_regular_end() -> None:
    chart = parse_yahoo_chart(_open_session_body(), now=datetime(2026, 6, 3, 15, 0, tzinfo=UTC))
    assert [b.day for b in chart.bars] == [date(2026, 6, 1), date(2026, 6, 2)]


def test_bar_kept_once_session_has_closed() -> None:
    chart = parse_yahoo_chart(_open_session_body(), now=datetime(2026, 6, 3, 20, 0, tzinfo=UTC))
    assert [b.day for b in chart.bars] == [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)]


def test_without_trading_period_today_and_later_bars_are_dropped() -> None:
    raw = _body([_MON, _TUE, _WED], [100.0, 101.0, 102.0])
    # 15:00 UTC on 2 June is 11:00 in New York: Tuesday's bar may be live, so it goes too.
    chart = parse_yahoo_chart(raw, now=datetime(2026, 6, 2, 15, 0, tzinfo=UTC))
    assert [b.day for b in chart.bars] == [date(2026, 6, 1)]


def test_naive_now_is_read_as_utc() -> None:
    chart = parse_yahoo_chart(_open_session_body(), now=datetime(2026, 6, 3, 15, 0))
    assert [b.day for b in chart.bars] == [date(2026, 6, 1), date(2026, 6, 2)]


def test_not_found_error_raises_not_found() -> None:
    raw = json.dumps(
        {
            "chart": {
                "result": None,
                "error": {"code": "Not Found", "description": "No data found, symbol delisted"},
            }
        }
    ).encode()
    with pytest.raises(YahooChartNotFound):
        parse_yahoo_chart(raw, now=datetime(2026, 6, 10, tzinfo=UTC))


def test_other_error_is_a_parse_error() -> None:
    raw = json.dumps({"chart": {"result": None, "error": {"code": "Bad", "description": "x"}}})
    with pytest.raises(YahooChartParseError):
        parse_yahoo_chart(raw.encode(), now=datetime(2026, 6, 10, tzinfo=UTC))


@pytest.mark.parametrize(
    "raw",
    [
        b"<html>blocked</html>",
        b"[1, 2]",
        b'{"chart": null}',
        b'{"chart": {"result": [], "error": null}}',
        b'{"chart": {"result": [{"timestamp": [1], "indicators": {"quote": [{"close": ["x"]}]}}]}}',
    ],
)
def test_malformed_body_is_a_parse_error(raw: bytes) -> None:
    with pytest.raises(YahooChartParseError):
        parse_yahoo_chart(raw, now=datetime(2026, 6, 10, tzinfo=UTC))
