"""Provider contract, shared value types and HTTP error mapping."""

from __future__ import annotations

import ssl
from dataclasses import dataclass, field
from datetime import UTC, date
from email.utils import parsedate_to_datetime
from fractions import Fraction
from typing import Literal, Protocol

import httpx

from app.core import clock
from app.core.config import Settings
from app.models.market_pricing import PriceErrorCategoryStr


class ProviderError(Exception):
    """Any upstream failure. ``category`` is what ADR-0022 rule 17 stores and shows for it."""

    category: PriceErrorCategoryStr = "upstream"


class RateLimited(ProviderError):
    """The host is throttling or blocking us (HTTP 429/403). Pause the whole host."""

    category: PriceErrorCategoryStr = "rate_limited"

    def __init__(self, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class InstrumentNotFound(ProviderError):
    """The host answered, and it does not know this symbol."""

    category: PriceErrorCategoryStr = "not_found"


class TransientUpstreamError(ProviderError):
    """Timeouts, 5xx, malformed payloads. ``category`` says whether we got a reply at all."""

    def __init__(
        self,
        message: str,
        category: Literal["network", "tls", "upstream"] = "upstream",
    ) -> None:
        super().__init__(message)
        self.category: PriceErrorCategoryStr = category


@dataclass(frozen=True, slots=True)
class PricePoint:
    day: date
    nav_micros: int


@dataclass(frozen=True, slots=True)
class SplitEvent:
    day: date  # ex-date: prices on and after this day are post-split
    numerator: Fraction  # 10-for-1 -> numerator 10, denominator 1
    denominator: Fraction

    @property
    def ratio(self) -> Fraction:
        return self.numerator / self.denominator


@dataclass(slots=True)
class FetchResult:
    points: list[PricePoint]  # ascending by day, raw (as-traded) prices
    splits: list[SplitEvent] = field(default_factory=list)
    currency: str | None = None


class PriceProvider(Protocol):
    """One upstream. ``name`` doubles as the rate-limit host key."""

    name: str

    def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
        """Fetch daily history. ``start=None`` means everything upstream has."""
        ...


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - clock.utcnow()).total_seconds())


def price_client(settings: Settings) -> httpx.Client:
    """The one HTTP client for every price feed.

    ``verify`` is left at its default so httpx honours ``SSL_CERT_FILE`` behind a corporate
    TLS proxy (``frontend/certs/README.md``).
    """
    return httpx.Client(
        headers={"User-Agent": settings.price_user_agent},
        timeout=settings.price_fetch_timeout_secs,
        follow_redirects=True,
    )


def _is_tls_failure(exc: BaseException) -> bool:
    """Whether an ``ssl.SSLError`` (certificate failures included) sits in the exception chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def http_get(
    client: httpx.Client,
    url: str,
    *,
    params: dict | None = None,
    blocked_statuses: frozenset[int] = frozenset({429, 403}),
) -> httpx.Response:
    """GET with upstream failures mapped onto the provider exception types."""
    try:
        response = client.get(url, params=params)
    except httpx.TimeoutException as exc:
        raise TransientUpstreamError(f"timeout: {url}", category="network") from exc
    except httpx.TransportError as exc:
        if _is_tls_failure(exc):
            raise TransientUpstreamError(f"TLS failure: {url}", category="tls") from exc
        raise TransientUpstreamError(f"network error: {exc}", category="network") from exc
    except httpx.RequestError as exc:  # redirect loops, undecodable bodies
        raise TransientUpstreamError(f"network error: {exc}", category="network") from exc

    status = response.status_code
    if status in blocked_statuses:
        raise RateLimited(f"HTTP {status} from {url}", _retry_after_seconds(response))
    if status == 404:
        raise InstrumentNotFound(f"HTTP 404 from {url}")
    if status >= 500:
        raise TransientUpstreamError(f"HTTP {status} from {url}")
    if status >= 400:
        raise ProviderError(f"HTTP {status} from {url}")
    return response
