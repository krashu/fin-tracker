"""Yahoo Finance v8 chart endpoint: daily closes plus split events.

    GET {base_url}/{ticker}?period1=..&period2=..&interval=1d&events=div,splits

Payloads parse in ``app.parsers.yahoo_chart``, which also drops a session that has not closed.

Split handling
--------------
Yahoo's ``close`` is split-adjusted: after a 10-for-1 split every earlier close
is rewritten to a tenth of what actually traded. Caching that would mean cached
rows silently go stale on every split, and that ``units x price`` is wrong for
pre-split transactions. So prices are *de-adjusted at ingest* using the split
events from the same response:

    raw_close(d) = close(d) * product(ratio of every split with ex-date > d)

Stored rows are then immutable facts, and splits live in their own table to be
applied at read time. Set ``close_is_split_adjusted=False`` if
Yahoo is returning raw closes.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from urllib.parse import quote

import httpx

from app.core import clock
from app.parsers import YahooChartNotFound, YahooChartParseError, parse_yahoo_chart

from ..money import to_micros
from .base import (
    FetchResult,
    InstrumentNotFound,
    PricePoint,
    SplitEvent,
    TransientUpstreamError,
    http_get,
)

_BLOCKED = frozenset({401, 403, 429})


def _epoch(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=UTC).timestamp())


class YahooChartProvider:
    name = "yahoo"

    def __init__(
        self,
        client: httpx.Client,
        base_url: str = "https://query1.finance.yahoo.com/v8/finance/chart",
        *,
        close_is_split_adjusted: bool = True,
        now: Callable[[], datetime] = clock.utcnow,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._adjusted = close_is_split_adjusted
        self._now = now

    def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
        now = self._now()
        params = {
            # period2 is always "now", so every split after any returned bar is
            # inside the requested window and present in `events`.
            "period1": _epoch(start) if start is not None else 0,
            "period2": _epoch(now.date() + timedelta(days=2)),
            "interval": "1d",
            "events": "div,splits",
        }
        url = f"{self._base_url}/{quote(symbol, safe='')}"
        try:
            response = http_get(self._client, url, params=params, blocked_statuses=_BLOCKED)
            chart = parse_yahoo_chart(response.content, now=now)
        except (InstrumentNotFound, YahooChartNotFound):
            raise InstrumentNotFound(
                f"Yahoo has no data for {symbol} (delisted or renamed?)"
            ) from None
        except YahooChartParseError as exc:
            raise TransientUpstreamError(
                f"Yahoo body unusable: {exc}", category="upstream"
            ) from exc

        splits = [SplitEvent(s.day, s.numerator, s.denominator) for s in chart.splits]
        points: list[PricePoint] = []
        for bar in chart.bars:
            if start is not None and bar.day < start:
                continue
            price = Fraction(bar.close)
            if self._adjusted:
                for split in splits:
                    if split.day > bar.day:
                        price *= split.ratio
            value = to_micros(price)
            if value > 0:
                points.append(PricePoint(bar.day, value))

        if not points and start is None:
            raise InstrumentNotFound(f"Yahoo returned an empty series for {symbol}")
        return FetchResult(points=points, splits=splits, currency=chart.currency)
