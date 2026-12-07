"""mfapi.in: full daily NAV history of one Indian mutual fund scheme per request.

    GET https://api.mfapi.in/mf/{amfi_code}
    GET https://api.mfapi.in/mf/{amfi_code}?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD

Payloads parse in ``app.parsers.mfapi``. An unknown code, and a date range without NAVs,
both return an empty ``data`` list.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

import httpx

from app.core import clock
from app.parsers import MfApiNoData, MfApiParseError, parse_mfapi_navs

from ..money import to_micros
from .base import FetchResult, InstrumentNotFound, PricePoint, TransientUpstreamError, http_get


class MfApiProvider:
    name = "mfapi"

    def __init__(
        self,
        client: httpx.Client,
        base_url: str = "https://api.mfapi.in/mf",
        today: Callable[[], date] = clock.today,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._today = today

    def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
        params = None
        if start is not None:
            params = {"startDate": start.isoformat(), "endDate": self._today().isoformat()}
        response = http_get(self._client, f"{self._base_url}/{symbol}", params=params)

        try:
            rows, _warnings = parse_mfapi_navs(response.content)
        except MfApiNoData:
            if start is None:
                raise InstrumentNotFound(f"mfapi has no NAV data for scheme {symbol}") from None
            return FetchResult(points=[], currency="INR")
        except MfApiParseError as exc:
            raise TransientUpstreamError(
                f"mfapi body unusable: {exc}", category="upstream"
            ) from exc

        by_day = {
            row.nav_date: to_micros(row.nav)
            for row in rows
            # The range filter is re-applied here in case the server ignores it.
            if start is None or row.nav_date >= start
        }
        points = [PricePoint(day, by_day[day]) for day in sorted(by_day) if by_day[day] > 0]
        return FetchResult(points=points, currency="INR")
