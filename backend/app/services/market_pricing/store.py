"""Writes: instruments, price upserts, fetch bookkeeping (ADR-0022).

Nothing here commits; the caller commits per key.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import date
from itertools import batched
from typing import Any, cast

from sqlalchemy import CursorResult, func, select
from sqlalchemy.orm import Session

from app.models.market_pricing import (
    MarketCorporateAction,
    MarketInstrument,
    MarketPriceHistory,
    PriceErrorCategoryStr,
)

from .providers.base import FetchResult, PricePoint, SplitEvent
from .symbols import resolve_price_key

_ERROR_MAX_CHARS = 500


def get_instrument(session: Session, price_key: str) -> MarketInstrument | None:
    try:
        canonical = resolve_price_key(price_key).price_key
    except ValueError:
        return None
    return session.scalars(
        select(MarketInstrument).where(MarketInstrument.price_key == canonical)
    ).first()


def ensure_instrument(session: Session, price_key: str) -> MarketInstrument:
    """Fetch or create the instrument.

    The row is shared by every tenant, so it takes only what the price key itself says. A scheme
    code comes from the AMFI file (the sync), never from a field a user typed.
    """
    resolved = resolve_price_key(price_key)
    instrument = session.scalars(
        select(MarketInstrument).where(MarketInstrument.price_key == resolved.price_key)
    ).first()
    if instrument is None:
        instrument = MarketInstrument(
            price_key=resolved.price_key,
            asset_class=resolved.asset_class,
            currency=resolved.currency,
            source=resolved.source,
            provider_symbol=resolved.provider_symbol,
        )
        session.add(instrument)
        session.flush()
    return instrument


def latest_dates(session: Session, instrument_ids: Collection[int]) -> dict[int, date]:
    """The newest ``nav_date`` per instrument, in one query. Ids with no rows are absent."""
    if not instrument_ids:
        return {}
    rows = session.execute(
        select(MarketPriceHistory.instrument_id, func.max(MarketPriceHistory.nav_date))
        .where(MarketPriceHistory.instrument_id.in_(instrument_ids))
        .group_by(MarketPriceHistory.instrument_id)
    ).all()
    return {instrument_id: latest for instrument_id, latest in rows}


def _dialect_insert(session: Session) -> Any:
    name = session.get_bind().dialect.name
    if name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    elif name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        raise NotImplementedError(f"upsert is not implemented for {name}")
    return insert


def upsert_prices(
    session: Session,
    instrument_id: int,
    points: Sequence[PricePoint],
    *,
    batch_size: int = 500,
) -> int:
    """Insert new rows, overwrite changed ones, leave identical ones untouched.

    Returns the number of rows actually written, so re-fetching an unchanged
    series costs no page writes and no WAL growth.
    """
    insert = _dialect_insert(session)
    table = MarketPriceHistory.__table__
    written = 0
    for chunk in batched(points, batch_size, strict=False):
        stmt = insert(table).values(
            [
                {"instrument_id": instrument_id, "nav_date": p.day, "nav_micros": p.nav_micros}
                for p in chunk
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.c.instrument_id, table.c.nav_date],
            set_={"nav_micros": stmt.excluded.nav_micros},
            where=table.c.nav_micros != stmt.excluded.nav_micros,
        )
        res = cast("CursorResult[Any]", session.execute(stmt))
        written += res.rowcount or 0
    return written


def record_splits(
    session: Session, instrument_id: int, splits: Iterable[SplitEvent], source: str
) -> int:
    """Store split events not seen before. Returns how many were new."""
    known = set(
        session.scalars(
            select(MarketCorporateAction.action_date).where(
                MarketCorporateAction.instrument_id == instrument_id,
                MarketCorporateAction.kind == "split",
            )
        ).all()
    )
    added = 0
    for split in splits:
        if split.day in known:
            continue
        session.add(
            MarketCorporateAction(
                instrument_id=instrument_id,
                action_date=split.day,
                kind="split",
                numerator=float(split.numerator),
                denominator=float(split.denominator),
                source=source,
            )
        )
        known.add(split.day)
        added += 1
    return added


def apply_fetch_result(session: Session, instrument: MarketInstrument, result: FetchResult) -> int:
    """Persist a successful fetch and clear the key's error state. Returns rows written.

    Any success revives a key that was marked dead.
    """
    written = upsert_prices(session, instrument.id, result.points)
    record_splits(session, instrument.id, result.splits, instrument.source)
    if result.currency and result.currency != instrument.currency:
        instrument.currency = result.currency  # trust the exchange over our guess
    instrument.not_found_count = 0
    instrument.upstream_dead = False
    instrument.last_error_category = None
    instrument.last_error = None
    return written


def record_point(session: Session, instrument: MarketInstrument, point: PricePoint) -> int:
    """Persist a single fresh observation (the AMFI bulk path)."""
    return apply_fetch_result(session, instrument, FetchResult(points=[point]))


def mark_not_found(
    session: Session, instrument: MarketInstrument, error: str, *, dead_after: int = 3
) -> bool:
    """The source does not know the symbol. Returns True if this answer made the key dead."""
    instrument.not_found_count += 1
    instrument.last_error_category = "not_found"
    instrument.last_error = error[:_ERROR_MAX_CHARS]
    if instrument.not_found_count >= dead_after and not instrument.upstream_dead:
        instrument.upstream_dead = True
        return True
    return False


def mark_error(
    session: Session,
    instrument: MarketInstrument,
    category: PriceErrorCategoryStr,
    error: str,
) -> None:
    instrument.last_error_category = category
    instrument.last_error = error[:_ERROR_MAX_CHARS]
