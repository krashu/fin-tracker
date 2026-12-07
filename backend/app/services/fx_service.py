"""FX rate backfill + lookup (PRD §F7 FX layer) — fill/read ``fx_rates`` (USD→INR).

``refresh_fx_rates`` fetches USD→INR from Frankfurter (``api.frankfurter.dev``) and caches
new dates. It is the one network call. The price sync and ``POST /fx/refresh`` call it
directly; :func:`ensure_fx_rates` reaches it through an :data:`FxFetcher` to fill the dates a
new USD transaction needs before it is stamped (ADR-0022 rule 6).
``rate_on`` / ``latest_rate`` are the **hot** reads (stamping + portfolio rollup) — they touch
only the cached rows, never the network.

Resilient like the price sync: a fetch/parse failure is
counted + warned (with the trimmed cause — an SSL/cert error behind a corporate proxy is the
expected failure on the corp box), and no rows are written. Idempotent: existing
``(from_currency, to_currency, date)`` rows are skipped, so a re-run inserts only new dates.
Writes go through :func:`app.core.db_errors.insert_skip_existing` — the shared
dialect-aware ``ON CONFLICT DO NOTHING`` (SQLite v1 → Postgres v2). The caller owns the
commit.

v1 is **USD→INR only** (the one non-INR currency the investment side supports). Reads
carry-forward over weekends/holidays: ``rate_on`` returns the last-known rate with
``date <= on`` rather than fabricating a non-trading-day row.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db_errors import insert_skip_existing
from app.core.log_config import get_logger
from app.models import FxRateQuote
from app.models.account import CurrencyStr
from app.parsers import FrankfurterParseError, FxRateRow, parse_frankfurter_rates

logger = get_logger(__name__)

_FROM_CCY = "USD"
_TO_CCY = "INR"
_SOURCE = "frankfurter"

# ADR-0022 rule 6. After a failed fetch, a carried-forward rate older than this many days is
# stale rather than a weekend / holiday / not-yet-published day, and is not stamped.
_MAX_STAMP_GAP_DAYS = 4
# How far before a trade date to start a fetch when no rate at-or-before it is stored, so the
# range reaches a business day even across a holiday run.
_FETCH_BACK_DAYS = 10


@dataclass(frozen=True, slots=True)
class FxRefreshResult:
    """Summary of one backfill run. Counts + PII-safe warnings only.

    ``rates_inserted`` = new ``fx_rates`` rows written; ``range_start`` / ``range_end`` =
    the oldest / newest dates actually returned by the source (``None`` if the fetch failed);
    ``fetch_errors`` = 1 when the source fetch/parse failed (rates left untouched).
    """

    rates_inserted: int = 0
    range_start: date | None = None
    range_end: date | None = None
    fetch_errors: int = 0
    warnings: list[str] = field(default_factory=list)
    # The exception behind ``fetch_errors`` (so a caller can tell a TLS failure from the rest).
    error: Exception | None = field(default=None, repr=False)


def refresh_fx_rates(
    session: Session,
    *,
    client: httpx.Client,
    base_url: str,
    start: date | None = None,
    end: date | None = None,
) -> FxRefreshResult:
    """Fetch + cache USD→INR rates from frankfurter (PRD §F7).

    ``client`` + ``base_url`` are injected so the route owns config and tests use
    ``httpx.MockTransport``. No ``start`` ⇒ the ``/latest`` rate. ``start`` only ⇒ that single
    date. ``start`` + ``end`` ⇒ the inclusive range (frankfurter returns business days only).
    """
    url = _build_url(base_url, start, end)
    parsed, error = _fetch_rates(client, url)
    if parsed is None:
        return FxRefreshResult(
            fetch_errors=1,
            warnings=[f"USD→INR rates unreachable — {str(error)[:160]}"],
            error=error,
        )

    rows, parse_warnings = parsed
    inserted = _apply(session, rows)
    dates = [r.rate_date for r in rows]
    result = FxRefreshResult(
        rates_inserted=inserted,
        range_start=min(dates) if dates else None,
        range_end=max(dates) if dates else None,
        warnings=parse_warnings,
    )
    logger.info(
        "fx_rates_refreshed",
        rates_inserted=inserted,
        range_start=str(result.range_start),
        range_end=str(result.range_end),
    )
    return result


def _build_url(base_url: str, start: date | None, end: date | None) -> str:
    """Frankfurter endpoint for latest / single-date / range, all USD→INR."""
    base = base_url.rstrip("/")
    if "/v1" in base or base.endswith("v1"):
        query = f"?from={_FROM_CCY}&to={_TO_CCY}"
        if start is None:
            return f"{base}/latest{query}"
        if end is None:
            return f"{base}/{start.isoformat()}{query}"
        return f"{base}/{start.isoformat()}..{end.isoformat()}{query}"

    v2_base = base if base.endswith("/v2") else f"{base}/v2"
    if start is None:
        return f"{v2_base}/rate/{_FROM_CCY}/{_TO_CCY}"
    if end is None:
        return f"{v2_base}/rate/{_FROM_CCY}/{_TO_CCY}?date={start.isoformat()}"
    return (
        f"{v2_base}/rates?base={_FROM_CCY}&quotes={_TO_CCY}"
        f"&from={start.isoformat()}&to={end.isoformat()}"
    )


def _fetch_rates(
    client: httpx.Client, url: str
) -> tuple[tuple[list[FxRateRow], list[str]] | None, Exception | None]:
    """GET + parse one frankfurter response.

    Returns ``(parsed, None)`` on success or ``(None, error)`` on any source failure — the
    trimmed error surfaces in the caller's warning so a refresh that fetched nothing isn't
    opaque (e.g. an SSL/cert error behind a corporate proxy).
    """
    try:
        resp = client.get(url)
        resp.raise_for_status()
        return parse_frankfurter_rates(resp.content, to_currency=_TO_CCY), None
    except (httpx.HTTPError, FrankfurterParseError) as e:
        logger.warning("frankfurter_fetch_failed", error=str(e))
        return None, e


def _apply(session: Session, rows: list[FxRateRow]) -> int:
    """Insert USD→INR rates not already cached for their dates. Returns rows inserted."""
    by_date: dict[date, Decimal] = {}
    for r in rows:
        # frankfurter shouldn't repeat a date; if it does, keep the first.
        by_date.setdefault(r.rate_date, r.rate)
    existing: set[date] = set(
        session.scalars(
            select(FxRateQuote.date).where(
                FxRateQuote.from_currency == _FROM_CCY,
                FxRateQuote.to_currency == _TO_CCY,
                FxRateQuote.date.in_(by_date.keys()),
            )
        )
    )
    new_rows: list[dict[str, object]] = [
        {
            "date": d,
            "from_currency": _FROM_CCY,
            "to_currency": _TO_CCY,
            "rate": rate,
            "source": _SOURCE,
        }
        for d, rate in by_date.items()
        if d not in existing
    ]
    if not new_rows:
        return 0
    insert_skip_existing(
        session,
        FxRateQuote,
        new_rows,
        conflict_cols=["from_currency", "to_currency", "date"],
        label="fx_rates",
    )
    return len(new_rows)


def rate_with_date_on(
    session: Session, *, on: date, from_ccy: str = _FROM_CCY, to_ccy: str = _TO_CCY
) -> tuple[date, Decimal] | None:
    """``(rate date, rate)`` of the newest cached rate with ``date <= on``, else ``None``."""
    row = session.execute(
        select(FxRateQuote.date, FxRateQuote.rate)
        .where(
            FxRateQuote.from_currency == from_ccy,
            FxRateQuote.to_currency == to_ccy,
            FxRateQuote.date <= on,
        )
        .order_by(FxRateQuote.date.desc())
        .limit(1)
    ).first()
    return None if row is None else (row[0], row[1])


def rate_on(
    session: Session, *, on: date, from_ccy: str = _FROM_CCY, to_ccy: str = _TO_CCY
) -> Decimal | None:
    """Last-known rate with ``date <= on`` (carry-forward over weekends/holidays/gaps).

    The historical clock for stamping ``fx_rate_to_inr`` at a transaction date. ``None`` when
    no rate at-or-before ``on`` is cached (the caller rejects the row rather than mis-stamp).
    """
    hit = rate_with_date_on(session, on=on, from_ccy=from_ccy, to_ccy=to_ccy)
    return None if hit is None else hit[1]


FxFetcher = Callable[[Session, date, date], FxRefreshResult]
"""Fetches and caches USD→INR rates for an inclusive date range into the given session."""


def http_fx_fetcher(session: Session, start: date, end: date) -> FxRefreshResult:
    """The production :data:`FxFetcher`: frankfurter over a client built inside the call, so a
    request that never needs a fetch (INR, or rates already current) opens no client."""
    settings = get_settings()
    with httpx.Client(timeout=settings.fx_fetch_timeout_secs, follow_redirects=True) as client:
        return refresh_fx_rates(
            session, client=client, base_url=settings.frankfurter_base_url, start=start, end=end
        )


def _days_before(on: date, days: int) -> date:
    """``on`` minus ``days``, clamped to ``date.min`` instead of raising ``OverflowError``."""
    return date.min if on - date.min < timedelta(days=days) else on - timedelta(days=days)


def ensure_fx_rates(session: Session, *, dates: Iterable[date], fetcher: FxFetcher) -> bool:
    """Fetch the ``fx_rates`` dates missing for stamping trades dated ``dates``.

    Checked per distinct date. A date is stale when its carried rate (the newest cached rate
    on or before it) is missing, or is dated before it and either is the newest cached rate
    (nothing later has been fetched) or is more than ``_MAX_STAMP_GAP_DAYS`` back (a hole, not
    a weekend). A date whose carried rate is not the newest and is within that gap is plain
    carry-forward. Any stale date triggers **one** fetch, from the earliest day it needs
    (the day after its carried date, or ``_FETCH_BACK_DAYS`` before it when nothing is cached
    at-or-before it, clamped at ``date.min``) through the latest date. ``False`` only when a
    needed fetch failed; ``True`` otherwise, including when none was needed. The inserted rows
    ride the caller's transaction (ADR-0022 rule 6).
    """
    wanted = sorted(set(dates))
    if not wanted:
        return True
    newest = latest_rate_date(session)
    fetch_start: date | None = None
    for on in wanted:
        hit = rate_with_date_on(session, on=on)
        if hit is None:
            start = _days_before(on, _FETCH_BACK_DAYS)
        else:
            carried = hit[0]
            if carried == on or (carried != newest and (on - carried).days <= _MAX_STAMP_GAP_DAYS):
                continue
            start = carried + timedelta(days=1)
        fetch_start = start if fetch_start is None else min(fetch_start, start)
    if fetch_start is None:
        return True
    return fetcher(session, fetch_start, wanted[-1]).fetch_errors == 0


def resolve_fx_rate_to_inr(
    session: Session, *, currency: CurrencyStr, on: date, fetch_failed: bool = False
) -> Decimal | None:
    """The ``fx_rate_to_inr`` to stamp on a transaction in ``currency`` dated ``on``.

    INR is the home currency → exact ``Decimal(1)`` (the no-op that keeps INR portfolios
    byte-identical; never touches ``fx_rates``). USD → the newest cached rate on or before
    ``on`` (carry-forward over weekends/holidays), or ``None`` when there is none. With
    ``fetch_failed`` (:func:`ensure_fx_rates` returned ``False``) a rate more than
    ``_MAX_STAMP_GAP_DAYS`` before ``on`` is ``None`` too (ADR-0022 rule 6): a stamp is never
    rewritten (ADR-0016), so a stale rate is refused rather than kept forever. The caller
    rejects the row / 422s on ``None``. The single source of the server-stamp contract, shared
    by the importer's ``_persist_txns`` and the manual-create routes.
    """
    if currency == "INR":
        return Decimal(1)
    hit = rate_with_date_on(session, on=on)
    if hit is None:
        return None
    rate_date, rate = hit
    if fetch_failed and (on - rate_date).days > _MAX_STAMP_GAP_DAYS:
        return None
    return rate


def latest_rate(
    session: Session, *, from_ccy: str = _FROM_CCY, to_ccy: str = _TO_CCY
) -> Decimal | None:
    """Newest cached rate for the pair. ``None`` when nothing is cached (last-known fallback
    is exhausted → the rollup degrades and ingest rejects)."""
    return session.scalar(
        select(FxRateQuote.rate)
        .where(FxRateQuote.from_currency == from_ccy, FxRateQuote.to_currency == to_ccy)
        .order_by(FxRateQuote.date.desc())
        .limit(1)
    )


def latest_rate_date(
    session: Session, *, from_ccy: str = _FROM_CCY, to_ccy: str = _TO_CCY
) -> date | None:
    """Date of the newest cached rate for the pair (the FX-staleness signal). ``None`` if
    nothing is cached."""
    return session.scalar(
        select(FxRateQuote.date)
        .where(FxRateQuote.from_currency == from_ccy, FxRateQuote.to_currency == to_ccy)
        .order_by(FxRateQuote.date.desc())
        .limit(1)
    )
