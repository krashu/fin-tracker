"""AMFI's NAVAll.txt: the latest NAV of every Indian mutual fund in one request.

This is what makes the daily refresh cheap: one download covers every fund a
household holds, instead of one mfapi call per scheme. It is also where an
ISIN is mapped to the AMFI scheme code that mfapi needs.

The adapter fetches bytes and caches the index; ``app.parsers.amfi_navall`` parses them.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

import httpx

from app.core.log_config import get_logger
from app.parsers import AmfiIndex, AmfiNavRow, AmfiParseError, build_isin_index, parse_navall

from .base import ProviderError, RateLimited, TransientUpstreamError, http_get

logger = get_logger(__name__)


class AmfiBulkClient:
    """Downloads and caches NAVAll.txt (in memory, with a TTL)."""

    name = "amfi"

    def __init__(
        self,
        client: httpx.Client,
        urls: Sequence[str],
        *,
        ttl_s: float = 6 * 3600.0,
        pace: Callable[[], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._urls = tuple(urls)
        self._ttl_s = ttl_s
        self._pace = pace
        self._monotonic = monotonic
        self._fetched_at: float | None = None
        self._index = AmfiIndex(by_isin={}, by_code={}, ambiguous=frozenset())

    def _load(self, force: bool = False) -> None:
        fresh = self._fetched_at is not None and self._monotonic() - self._fetched_at < self._ttl_s
        if fresh and not force:
            return
        last_error: ProviderError | None = None
        for url in self._urls:
            if self._pace is not None:
                self._pace()
            try:
                body = http_get(self._client, url).content
                rows, warnings = parse_navall(body)
            except RateLimited:
                raise  # the host is blocking us; the fallback host would only be hit next run
            except AmfiParseError as exc:
                last_error = TransientUpstreamError(
                    f"AMFI body unusable: {exc}", category="upstream"
                )
                continue
            except ProviderError as exc:
                last_error = exc
                continue
            if warnings:
                logger.info("amfi_rows_skipped", count=len(warnings))
            self._index = build_isin_index(rows)
            self._fetched_at = self._monotonic()
            return
        raise last_error or TransientUpstreamError("no AMFI URL configured")

    def load(self) -> None:
        """Download the file unless a fresh copy is cached. Raises like any lookup."""
        self._load()

    def by_isin(self, isin: str) -> AmfiNavRow | None:
        self._load()
        return self._index.by_isin.get(isin.upper())

    def by_code(self, scheme_code: str) -> AmfiNavRow | None:
        self._load()
        return self._index.by_code.get(str(scheme_code))

    def is_ambiguous(self, isin: str) -> bool:
        """Whether NAVAll lists the ISIN under several schemes, so ``by_isin`` withholds it."""
        self._load()
        return isin.upper() in self._index.ambiguous

    def scheme_code_for(self, isin: str) -> str | None:
        row = self.by_isin(isin)
        return row.scheme_code if row else None
