"""What ``GET /prices/status`` shows (ADR-0022 rule 17): the last run and, per instrument of
one user, how current its prices are.

Reads only. The instrument list is owned data, so every query that touches it filters
``user_id`` (ADR-0003). The price store and the corporate actions are global, keyed by price
key. No raw upstream error text is read: only the stored category.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Instrument, InvestmentTransaction, MarketCorporateAction, MarketInstrument
from app.models.instrument import PricingModeStr
from app.models.investment_transaction import UNIT_SIGN
from app.models.market_pricing import PriceErrorCategoryStr, PriceSyncRun

from .store import latest_dates
from .symbols import UnsupportedPriceKey, price_key_for, resolve_price_key

# A bonus counts for a split when it is dated within this many days of the ex-date: the user
# records it on the record date or when the units arrive, not necessarily on the ex-date.
BONUS_WINDOW_DAYS = 7
# Relative difference allowed between the split ratio and the ratio the bonus implies.
RATIO_TOLERANCE = 0.01


@dataclass(frozen=True, slots=True)
class UnmatchedSplit:
    split_date: date
    ratio: float  # numerator / denominator


@dataclass(frozen=True, slots=True)
class InstrumentStatus:
    instrument_id: int
    symbol: str
    pricing_mode: PricingModeStr
    price_key: str | None
    as_of: date | None  # the newest stored close
    error_category: PriceErrorCategoryStr | None
    dead: bool
    scheme_code: str | None  # a mutual fund's AMFI scheme code, once the feed has resolved it
    unmatched_split: UnmatchedSplit | None


def last_run(session: Session) -> PriceSyncRun | None:
    """The newest finished run that is not a nudge. Runs are global: they say when the shared
    store was last filled.

    A nudge fetches only keys never fetched, so a no-op one would otherwise wipe the host
    problems of the last full run off the banner. A run still in flight has no outcome yet
    and would blank them as well. ``running`` in the status says one is under way.
    """
    return session.scalars(
        select(PriceSyncRun)
        .where(PriceSyncRun.finished_at.is_not(None), PriceSyncRun.trigger != "nudge")
        .order_by(PriceSyncRun.started_at.desc(), PriceSyncRun.id.desc())
        .limit(1)
    ).first()


def _canonical(price_key: str) -> str:
    try:
        return resolve_price_key(price_key).price_key
    except UnsupportedPriceKey:
        return price_key


def instrument_statuses(session: Session, user_id: uuid.UUID) -> list[InstrumentStatus]:
    """The user's non-archived instruments with their feed state, in a fixed number of queries."""
    instruments = list(
        session.scalars(
            select(Instrument)
            .where(Instrument.user_id == user_id, Instrument.archived_at.is_(None))
            .order_by(Instrument.symbol, Instrument.id)
        )
    )
    keys = {inst.id: price_key_for(inst) for inst in instruments}
    wanted = {_canonical(key) for key in keys.values() if key is not None}
    markets: dict[str, MarketInstrument] = {}
    if wanted:
        markets = {
            m.price_key: m
            for m in session.scalars(
                select(MarketInstrument).where(MarketInstrument.price_key.in_(wanted))
            )
        }
    latest = latest_dates(session, [m.id for m in markets.values()])
    splits = _splits_by_market(session, [m.id for m in markets.values()])
    held = _unit_events(
        session,
        user_id,
        [
            inst.id
            for inst in instruments
            if keys[inst.id] is not None
            and (market := markets.get(_canonical(keys[inst.id] or ""))) is not None
            and market.id in splits
        ],
    )

    out: list[InstrumentStatus] = []
    for inst in instruments:
        key = keys[inst.id]
        market = markets.get(_canonical(key)) if key is not None else None
        unmatched = None
        if market is not None and market.id in splits:
            unmatched = _newest_unmatched(splits[market.id], held.get(inst.id, []))
        out.append(
            InstrumentStatus(
                instrument_id=inst.id,
                symbol=inst.symbol,
                pricing_mode=inst.pricing_mode,
                price_key=key,
                as_of=latest.get(market.id) if market is not None else None,
                error_category=market.last_error_category if market is not None else None,
                dead=market.upstream_dead if market is not None else False,
                scheme_code=(
                    market.provider_symbol
                    if market is not None and market.asset_class == "mf"
                    else None
                ),
                unmatched_split=unmatched,
            )
        )
    return out


def _splits_by_market(
    session: Session, market_ids: Sequence[int]
) -> dict[int, list[MarketCorporateAction]]:
    if not market_ids:
        return {}
    grouped: dict[int, list[MarketCorporateAction]] = defaultdict(list)
    for action in session.scalars(
        select(MarketCorporateAction)
        .where(
            MarketCorporateAction.instrument_id.in_(market_ids),
            MarketCorporateAction.kind == "split",
        )
        .order_by(MarketCorporateAction.action_date.desc())
    ):
        grouped[action.instrument_id].append(action)
    return grouped


@dataclass(frozen=True, slots=True)
class _Event:
    txn_id: int
    day: date
    kind: str
    units: Decimal


def _unit_events(
    session: Session, user_id: uuid.UUID, instrument_ids: Sequence[int]
) -> dict[int, list[_Event]]:
    if not instrument_ids:
        return {}
    grouped: dict[int, list[_Event]] = defaultdict(list)
    rows = session.execute(
        select(
            InvestmentTransaction.instrument_id,
            InvestmentTransaction.id,
            InvestmentTransaction.date,
            InvestmentTransaction.transaction_type,
            InvestmentTransaction.units,
        )
        .where(
            InvestmentTransaction.user_id == user_id,
            InvestmentTransaction.instrument_id.in_(instrument_ids),
        )
        .order_by(InvestmentTransaction.date, InvestmentTransaction.id)
    )
    for instrument_id, txn_id, day, kind, units in rows:
        grouped[instrument_id].append(_Event(txn_id, day, kind, units))
    return grouped


def _units_before(events: Sequence[_Event], day: date, *, excluding: int | None = None) -> Decimal:
    return sum(
        (
            UNIT_SIGN.get(e.kind, 0) * e.units
            for e in events
            if e.day < day and e.txn_id != excluding
        ),
        Decimal(0),
    )


def _newest_unmatched(
    splits: Sequence[MarketCorporateAction], events: Sequence[_Event]
) -> UnmatchedSplit | None:
    """The newest split the user held units through and has no matching bonus for.

    A bonus matches when it is within :data:`BONUS_WINDOW_DAYS` of the ex-date and
    ``(units before + bonus units) / units before`` equals ``numerator / denominator``.
    ``splits`` is newest first. A split with a ratio of 1 or less (a reverse split) is skipped:
    a bonus adds units, so no bonus could ever match it and the line could not be cleared.
    """
    for split in splits:
        if split.denominator <= 0 or _units_before(events, split.action_date) <= 0:
            continue
        ratio = split.numerator / split.denominator
        if ratio <= 1:
            continue
        if not any(_matches(e, events, split.action_date, ratio) for e in events):
            return UnmatchedSplit(split.action_date, ratio)
    return None


def _matches(bonus: _Event, events: Sequence[_Event], ex_date: date, ratio: float) -> bool:
    if bonus.kind != "bonus" or abs((bonus.day - ex_date).days) > BONUS_WINDOW_DAYS:
        return False
    before = _units_before(events, ex_date, excluding=bonus.txn_id)
    if before <= 0:
        return False
    implied = float((before + bonus.units) / before)
    return abs(implied - ratio) <= RATIO_TOLERANCE * ratio
