"""Instrument routes (PRD §F7).

* ``POST /api/v1/instruments`` — create an instrument.
* ``GET /api/v1/instruments`` — list active (non-archived) instruments, symbol-sorted.
* ``GET /api/v1/instruments/asset-classes`` — the currencies each asset class may carry, in
  ``AssetClassStr`` order: the one rule ``InstrumentCreate`` enforces, sent so no client
  restates it.
* ``PATCH /api/v1/instruments/{id}`` — rename, update ``current_nav`` and the
  ``nav_as_of`` date it is valid for (the manual NAV refresh), switch ``pricing_mode``, or
  supply a first ``isin``. ``symbol`` / ``asset_class`` / ``currency`` / ``exchange`` are locked at
  creation and ``isin`` is write-once — see :class:`InstrumentUpdate`.
* ``DELETE /api/v1/instruments/{id}`` — soft-delete (sets ``archived_at``), refused with 409
  while the user still holds units (ADR-0022 rule 19). Investment transactions stay linked to
  the archived instrument.

``IntegrityError`` on the partial unique index ``uq_instruments_active_user_symbol_currency``
surfaces as 409 with a generic message (no symbol echo) — mirrors ``accounts.py``. A same
symbol in a different currency is *not* a conflict (a cross-listed ticker is two instruments).
The explicit constructor (no ``**model_dump()`` splat) is deliberate.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import get_args

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUserId, PriceSchedulerDep, SessionDep
from app.core import clock
from app.core.db_errors import is_unique_violation
from app.models import Instrument
from app.models.instrument import (
    AssetClassStr,
    ExchangeStr,
    class_currencies,
    class_has_feed,
    default_pricing_mode,
)
from app.schemas import (
    AssetClassCurrencies,
    InstrumentCreate,
    InstrumentRead,
    InstrumentUpdate,
)
from app.services.holdings_service import get_open_lots_by_instrument
from app.services.portfolio_analytics_service import invalidate_portfolio_cache

router = APIRouter(prefix="/instruments", tags=["instruments"])


def _valuation_stamp(nav_as_of: date | None) -> datetime:
    """Resolve a client-supplied valuation date into the ``nav_updated_at`` value.

    Defaults to today when the client omits it — a hand-typed price with no stated date
    is a price for today. A **future** date is a 422: it is an HTTP-body error (a typo'd
    year), and left unchecked it would silently suppress the staleness warning for that
    holding forever, since a negative age never crosses the threshold. The clock lives
    here rather than in the schema because no schema in this package imports it.
    """
    today = clock.today()
    resolved = nav_as_of if nav_as_of is not None else today
    if resolved > today:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="nav_as_of must not be in the future",
        )
    return clock.as_valuation_stamp(resolved)


def _is_symbol_currency_dup(e: IntegrityError) -> bool:
    """409 detection mirror of ``accounts._is_name_dup``, for the active
    ``(user_id, symbol, currency)`` partial unique index. Delegates the
    dialect-aware matching to :func:`app.core.db_errors.is_unique_violation`."""
    return is_unique_violation(
        e.orig,
        index_name="uq_instruments_active_user_symbol_currency",
        columns=["instruments.user_id", "instruments.symbol", "instruments.currency"],
    )


@router.post("", response_model=InstrumentRead, status_code=status.HTTP_201_CREATED)
def create_instrument(
    payload: InstrumentCreate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> Instrument:
    instrument = Instrument(
        user_id=user_id,
        symbol=payload.symbol,
        name=payload.name,
        asset_class=payload.asset_class,
        currency=payload.currency,
        exchange=payload.exchange,
        isin=payload.isin,
        pricing_mode=payload.pricing_mode
        or default_pricing_mode(payload.asset_class, payload.exchange),
        current_nav=payload.current_nav,
        # The valuation date the price is effective for — only when a nav is supplied.
        nav_updated_at=(
            _valuation_stamp(payload.nav_as_of) if payload.current_nav is not None else None
        ),
    )
    session.add(instrument)
    try:
        session.commit()
    except IntegrityError as e:
        session.rollback()
        if _is_symbol_currency_dup(e):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="instrument symbol + currency already exists",
            ) from e
        raise
    session.refresh(instrument)
    return instrument


@router.get("", response_model=list[InstrumentRead])
def list_instruments(
    session: SessionDep,
    user_id: CurrentUserId,
) -> list[Instrument]:
    stmt = (
        select(Instrument)
        .where(Instrument.user_id == user_id, Instrument.archived_at.is_(None))
        .order_by(Instrument.symbol.asc())
    )
    return list(session.scalars(stmt))


@router.get("/asset-classes", response_model=list[AssetClassCurrencies])
def list_asset_class_currencies(_user_id: CurrentUserId) -> list[AssetClassCurrencies]:
    return [
        AssetClassCurrencies(
            asset_class=c,
            currencies=list(class_currencies(c)),
            # "Has a feed on at least one exchange": the class picker cannot know the exchange.
            supports_price_feed=any(class_has_feed(c, e) for e in get_args(ExchangeStr)),
        )
        for c in get_args(AssetClassStr)
    ]


@router.patch("/{instrument_id}", response_model=InstrumentRead)
def update_instrument(
    instrument_id: int,
    payload: InstrumentUpdate,
    session: SessionDep,
    user_id: CurrentUserId,
    scheduler: PriceSchedulerDep,
) -> Instrument:
    instrument = session.scalar(
        select(Instrument).where(
            Instrument.id == instrument_id,
            Instrument.user_id == user_id,
            Instrument.archived_at.is_(None),
        )
    )
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="instrument not found",
        ) from None
    updates = payload.model_dump(exclude_unset=True)
    # `nav_as_of` is NOT a column — it resolves into `nav_updated_at` below. Pop it before
    # anything iterates the dump: `getattr(instrument, "nav_as_of")` raises, and the
    # `setattr` loop would hang a stray attribute off the mapped instance.
    nav_as_of_supplied = "nav_as_of" in payload.model_fields_set
    nav_as_of = updates.pop("nav_as_of", None)
    # `isin` IS a column, but it is write-once — so it must not ride the setattr loop
    # below, which would clobber a stored identity key with no diagnostic anywhere.
    isin = updates.pop("isin", None)
    if (
        "isin" in payload.model_fields_set
        and instrument.isin is not None
        and isin != instrument.isin
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="isin is write-once — delete and re-create the instrument to change it",
        )
    isin_fills = isin is not None and instrument.isin is None
    if updates.get("pricing_mode") == "market" and not class_has_feed(
        instrument.asset_class, instrument.exchange
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="this instrument has no price feed, so it cannot be market-priced",
        )

    # Reasons this PATCH is a real write even when every supplied column already matches.
    forced = nav_as_of_supplied or isin_fills
    if not updates and not forced:
        # Empty body — no DB round-trip, no spurious updated_at bump.
        return instrument
    # Idempotency short-circuit: every supplied field already equals current. An explicit
    # `nav_as_of` skips it — re-sending an unchanged price with a corrected valuation date
    # is a real edit, and short-circuiting it would 200 while changing nothing, which is
    # exactly the correction path this field exists to provide. A first `isin` skips it for
    # the plainer reason that the field is no longer in `updates` to be compared.
    if not forced and all(getattr(instrument, k) == v for k, v in updates.items()):
        return instrument

    if isin_fills:
        instrument.isin = isin

    nav_changed = "current_nav" in updates and updates["current_nav"] != instrument.current_nav
    mode_changed = "pricing_mode" in updates and updates["pricing_mode"] != instrument.pricing_mode
    nav_cleared = "current_nav" in updates and updates["current_nav"] is None
    for field, value in updates.items():
        setattr(instrument, field, value)
    if nav_cleared:
        # A valuation date for a price that no longer exists is incoherent.
        instrument.nav_updated_at = None
    elif nav_changed or nav_as_of_supplied:
        # The "manual NAV refresh" (PRD §F7 / §F9) — restamp on a real change, or when the
        # client restates the valuation date of a price it is leaving alone.
        instrument.nav_updated_at = _valuation_stamp(nav_as_of)

    try:
        session.commit()
    except IntegrityError as e:
        session.rollback()
        if _is_symbol_currency_dup(e):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="instrument symbol + currency already exists",
            ) from e
        raise
    session.refresh(instrument)
    if nav_changed or nav_cleared or nav_as_of_supplied or mode_changed:
        invalidate_portfolio_cache(user_id)
    if scheduler is not None and (
        isin_fills or (mode_changed and instrument.pricing_mode == "market")
    ):
        # The instrument just joined the tracked keys: fetch its history now, not at the slot.
        scheduler.request("nudge")
    return instrument


@router.delete("/{instrument_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_instrument(
    instrument_id: int,
    session: SessionDep,
    user_id: CurrentUserId,
) -> None:
    """Soft-delete: set ``archived_at = now()``. Idempotent via the
    ``archived_at IS NULL`` loader filter — a 2nd DELETE returns 404.

    Investment transactions stay linked to the archived instrument (mirrors
    accounts); the holdings read-model simply skips archived instruments. An instrument that
    still holds units in any account is a 409: archiving it would hide owned units.
    """
    instrument = session.scalar(
        select(Instrument).where(
            Instrument.id == instrument_id,
            Instrument.user_id == user_id,
            Instrument.archived_at.is_(None),
        )
    )
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="instrument not found",
        ) from None
    lots_by_instrument, _ = get_open_lots_by_instrument(session, user_id=user_id)
    if sum((lot.units for lot in lots_by_instrument.get(instrument.id, [])), Decimal(0)) > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=("This instrument still holds units. Sell them first, then archive it."),
        )
    instrument.archived_at = clock.naive_utcnow()
    session.commit()
    return None
