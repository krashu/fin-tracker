"""Holdings read-model — current positions computed from investment_transactions.

There is **no** ``holdings`` table (PRD §Data model: net worth / positions are
query-time aggregates, no snapshot cache). :func:`compute_holdings` replays every
investment transaction for a user through a per-instrument FIFO lot queue and
returns the live position per instrument.

FIFO (ADR-0015): the first lot bought is the first sold. Same-date order is source
position, then id (rule 3), carried by insertion order, so the stored replay key is
``(date, id)`` (:data:`_REPLAY_ORDER`, mirroring the index
``ix_investment_transactions_user_instrument_date``). On a partial sell, the touched lot
releases a *proportional* share of its remaining cost basis (rule 2), so
``invested_native_paise`` is the acquisition cost of the units still held.

This handles ``buy`` / ``sip`` / ``sell`` / ``dividend`` / ``bonus`` plus the
``switch`` legs: ``switch_out`` releases units FIFO like a ``sell`` and ``switch_in``
acquires them like a ``buy`` (ADR-0015 rules 1-2). ``split`` stays a deferred no-op. No
importer currently produces ``split`` / ``switch_*`` rows (the CSV importer rejects
them; manual entry rejects them too), so those branches are unreachable today — kept
for when a corporate-action source lands. All money math is integer paise; ``units``
stays ``Decimal``. No float.

For an ``indian_equity`` instrument the replay first nets each date's buys against its
sells as intraday trades (rule 7, :func:`_apply_day`): the lesser of the day's bought and
sold units opens no lot and consumes none, and only the residual reaches FIFO. Other asset
classes replay row by row.

The same replay also emits the lot match (which lot each sell consumed, with the cost
released and the sell's proceeds and fee shares, and an intraday match per netted buy).
:func:`rebuild_realised_lots` persists it per instrument on every investment write (rule 5)
and refuses a write that leaves a sell uncovered (rule 9); holdings and the persisted match
therefore cannot disagree (rule 4).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from itertools import groupby
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.log_config import get_logger
from app.models import Instrument, InvestmentTransaction, RealisedLot
from app.models.account import CurrencyStr
from app.models.instrument import AssetClassStr, PricingModeStr, class_has_feed
from app.models.investment_transaction import (
    UNIT_SIGN as UNIT_SIGN,  # re-export; lives in the model
)
from app.models.realised_lot import RealisedLotKindStr
from app.services.fx_math import to_inr_paise
from app.services.market_pricing import PriceBook
from app.services.market_pricing.book import PriceSource

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Holding:
    """One current position. ``*_native_paise`` are in the instrument's own currency
    (the per-row display values); ``*_inr_paise`` are the home-currency rollup values.

    ``invested_inr_paise`` is the sum of each surviving FIFO lot's native cost converted
    at *that lot's* acquisition-date ``fx_rate_to_inr`` (historical clock) — NOT
    ``invested_native × today's rate``, which would smear FX moves into the cost basis.
    ``current_nav``, the current values and ``price_inr`` come from ``PriceBook`` (ADR-0022
    rules 4 and 5): ``current_nav`` is the per-unit price in the instrument's currency,
    ``price_inr`` the same price at the book's FX rate for the day, and ``price_source`` says
    whether it is a stored ``market`` close, a ``manual`` valuation or the ``trade`` price,
    dated ``price_as_of``. ``current_value_inr_paise`` is the native current value at that
    rate. All of them are ``None`` when the book could not value the position (no price, or a
    USD price with no rate): surfaced, never treated as 1 or as 1:1 FX. For an INR holding
    the rate is exactly 1, so every ``*_inr_paise`` equals its ``*_native_paise``.
    ``pricing_mode`` is the instrument's own mode.

    ``nav_staleness_days`` is this row's valuation age: ``as_of`` minus ``price_as_of``,
    set only when the caller supplied an ``as_of`` and the price is a market close or a manual
    valuation. A trade price has no age to warn about, so it is ``None`` there and for an
    unvalued holding. It is computed here rather than shipped as a raw stamp on purpose:
    SQLite hands the column back naive, so it serializes with no timezone suffix, and
    ``new Date("…T20:00:00")`` in a browser parses that as LOCAL time. A client deriving the
    age itself would re-introduce exactly the off-by-one this milestone is fixing.
    """

    instrument_id: int
    symbol: str
    name: str
    asset_class: AssetClassStr
    currency: CurrencyStr
    net_units: Decimal
    avg_cost_native: Decimal
    invested_native_paise: int
    current_nav: Decimal | None
    current_value_native_paise: int | None
    unrealized_pnl_native_paise: int | None
    invested_inr_paise: int
    current_value_inr_paise: int | None
    unrealized_pnl_inr_paise: int | None
    price_pnl_inr_paise: int | None
    fx_pnl_inr_paise: int | None
    nav_staleness_days: int | None
    price_source: PriceSource | None
    price_as_of: date | None
    price_inr: Decimal | None
    pricing_mode: PricingModeStr
    supports_price_feed: bool
    account_id: int | None = None


@dataclass(frozen=True, slots=True)
class HoldingsValueRollup:
    """Portfolio tiles rolled up from :func:`compute_holdings` output — **INR paise**.

    Value / invested / unrealized and ``holdings_count`` cover every holding the book could
    value (``current_value_inr_paise is not None``), trade-priced ones included (ADR-0022
    rule 4). A holding valued at its trade price is inside the totals and also tallied in
    ``trade_priced_count``, which says how many of them rest on no market close or manual
    valuation. A holding PriceBook could not value (no price, or a USD price with no FX rate)
    is tallied in ``fx_unavailable_count`` and is left out of the totals *and from the
    XIRR/alpha cashflows*, so the count must travel to the response as an honesty flag
    rather than silently shrinking the number.
    """

    current_value_paise: int
    invested_paise: int
    unrealized_pnl_paise: int
    price_pnl_paise: int
    fx_pnl_paise: int
    holdings_count: int  # valued by the book, trade-priced included
    trade_priced_count: int
    fx_unavailable_count: int


@dataclass(slots=True)
class OpenLot:
    """A mutable open lot: units still held, their remaining cost basis, and the
    acquisition-date FX rate (rides with the lot through FIFO consumption so a surviving
    lot keeps the rate it was bought at — load-bearing for ``invested_inr_paise``)."""

    units: Decimal
    cost_paise: int
    fx_rate_to_inr: Decimal
    txn_id: int
    acquired_on: date
    account_id: int = 0


_Lot = OpenLot


@dataclass(frozen=True, slots=True)
class LotMatch:
    """The part of one lot a sell consumed (what ``realised_lots`` stores), all native."""

    sell_txn_id: int
    buy_txn_id: int
    units: Decimal
    cost_native_paise: int
    proceeds_native_paise: int
    sell_fees_native_paise: int
    buy_date: date
    sell_date: date
    kind: RealisedLotKindStr
    account_id: int


@dataclass(slots=True)
class _SellLeft:
    """A sell's unmatched units, gross and fees, carried across the intraday and FIFO phases
    so rule 5's allocation still sums exactly to the sell's totals."""

    txn: InvestmentTransaction
    units: Decimal
    gross: int
    fees: int

    @classmethod
    def of(cls, txn: InvestmentTransaction) -> _SellLeft:
        return cls(
            txn=txn, units=txn.units, gross=txn.amount_native_paise, fees=txn.fees_native_paise
        )


@dataclass(slots=True)
class _ReplayOut:
    """Sink for what a replay matched: the lot matches, and any sell units no lot covered
    as ``(sell txn id, units left unmatched)``."""

    matches: list[LotMatch]
    uncovered: list[tuple[int, Decimal]]


class OversellError(Exception):
    """A replay left sells without enough units at their dates (ADR-0015 rule 9).

    ``uncovered`` is every short sell as ``(sell txn id, units short)`` in replay order.
    Carries ids and units only, no PII.
    """

    def __init__(self, *, instrument_id: int, uncovered: Sequence[tuple[int, Decimal]]) -> None:
        super().__init__(f"instrument {instrument_id}: {len(uncovered)} sell(s) not covered")
        self.instrument_id = instrument_id
        self.uncovered = tuple(uncovered)


# One replay order for holdings and the rebuild (ADR-0015 rules 3-4).
_REPLAY_ORDER = (InvestmentTransaction.date, InvestmentTransaction.id)

# Rule 7's scope: only these asset classes net same-day trades, and only these types net
# (the reinvestment ``buy`` leg is a ``buy``; bonus, dividend, split and switches never net).
_NETS_INTRADAY: frozenset[AssetClassStr] = frozenset({"indian_equity"})
_NETTED_BUYS = frozenset({"buy", "sip"})
_NETTED_SELLS = frozenset({"sell"})


def _compute_open_lots(
    session: Session,
    *,
    user_id: UUID,
    instruments: list[Instrument],
    account_id: int | None = None,
    as_of: date | None = None,
) -> dict[int, deque[OpenLot]]:
    """Replay each instrument's transactions into open FIFO lots.

    ``as_of`` leaves out transactions dated after it. ``None`` replays them all.
    """
    by_id = {inst.id: inst for inst in instruments}
    if not by_id:
        return {}

    stmt = select(InvestmentTransaction).where(
        InvestmentTransaction.user_id == user_id,
        InvestmentTransaction.instrument_id.in_(by_id.keys()),
    )
    if account_id is not None:
        stmt = stmt.where(InvestmentTransaction.account_id == account_id)
    if as_of is not None:
        stmt = stmt.where(InvestmentTransaction.date <= as_of)
    stmt = stmt.order_by(
        InvestmentTransaction.instrument_id, InvestmentTransaction.account_id, *_REPLAY_ORDER
    )
    txns = session.scalars(stmt)

    lots_by_instrument: dict[int, deque[OpenLot]] = {iid: deque() for iid in by_id}
    for iid, group in groupby(txns, key=lambda t: t.instrument_id):
        if iid in by_id:
            for _, acc_group in groupby(group, key=lambda t: t.account_id):
                lots_by_instrument[iid].extend(
                    _replay(acc_group, nets_intraday=by_id[iid].asset_class in _NETS_INTRADAY)
                )
    return lots_by_instrument


def get_open_lots_by_instrument(
    session: Session,
    *,
    user_id: UUID,
    account_id: int | None = None,
    as_of: date | None = None,
) -> tuple[dict[int, list[OpenLot]], dict[int, Instrument]]:
    """Return surviving open FIFO lots and active instruments for ``user_id``.

    Without ``as_of`` every transaction is replayed, future-dated ones included: the archive
    guard needs that, because a lot bought for tomorrow is still owned. Rebalancing passes its
    valuation day, so it sees the same lots as holdings.
    """
    instruments = list(
        session.scalars(
            select(Instrument).where(
                Instrument.user_id == user_id,
                Instrument.archived_at.is_(None),
            )
        )
    )
    by_id = {inst.id: inst for inst in instruments}
    lots = _compute_open_lots(
        session, user_id=user_id, instruments=instruments, account_id=account_id, as_of=as_of
    )
    return {iid: list(q) for iid, q in lots.items()}, by_id


def compute_holdings(
    session: Session,
    *,
    user_id: UUID,
    as_of: date | None = None,
    account_id: int | None = None,
) -> list[Holding]:
    """Return current positions (``net_units > 0``) for ``user_id``, symbol-sorted.

    Active instruments, then every investment transaction ordered
    ``(instrument_id, account_id, *_REPLAY_ORDER)`` so the per-instrument replay is FIFO in the
    ADR-0015 rule 3 order per account (CBDT Circular 768), then one ``PriceBook`` over the
    instruments still held. Only transactions dated on or before ``day = as_of or clock.today()``
    are replayed, as in the chart and net worth (ADR-0022 rule 7). Each is valued on ``day`` from
    ``book.value_on``; a position the book cannot value yields ``None`` for its current
    price, value and P&L (ADR-0022 rules 4 and 5).

    ``as_of`` is the valuation day, and it anchors ``Holding.nav_staleness_days``. Without it
    the day is today (IST) and the staleness is ``None``: a caller with no meaningful "today"
    (a backfill, a unit test) gets no age measured against a date it did not choose.
    """
    instruments = list(
        session.scalars(
            select(Instrument).where(
                Instrument.user_id == user_id,
                Instrument.archived_at.is_(None),
            )
        )
    )
    by_id = {inst.id: inst for inst in instruments}
    if not by_id:
        return []

    day = as_of or clock.today()
    lots_by_instrument = _compute_open_lots(
        session, user_id=user_id, instruments=instruments, account_id=account_id, as_of=day
    )

    net_by_id = {
        inst.id: sum((lot.units for lot in lots_by_instrument[inst.id]), Decimal("0"))
        for inst in instruments
    }
    held = [inst for inst in instruments if net_by_id[inst.id] > 0]
    if not held:
        return []  # fully exited (or never held) — not a current position
    book = PriceBook.load(session, user_id=user_id, instruments=held, start=day, end=day)

    holdings: list[Holding] = []
    for inst in held:
        lots = lots_by_instrument[inst.id]
        net_units = net_by_id[inst.id]
        invested_paise = sum(lot.cost_paise for lot in lots)
        # Per-lot historical conversion: each surviving lot's native cost at its own
        # acquisition-date rate, summed. NOT invested_native × today's rate (that would
        # inject FX P&L into the cost basis). INR lots carry rate 1 → exact no-op.
        invested_inr_paise = sum(to_inr_paise(lot.cost_paise, lot.fx_rate_to_inr) for lot in lots)
        # avg cost per unit, native: paise → native rupees, then ÷ units.
        avg_cost = (Decimal(invested_paise) / Decimal(100) / net_units).quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_EVEN
        )

        valuation = book.value_on(inst.id, day)
        current_value: int | None = None
        unrealized: int | None = None
        current_value_inr: int | None = None
        unrealized_inr: int | None = None
        price_pnl_inr: int | None = None
        fx_pnl_inr: int | None = None
        if valuation is not None:
            fx_rate = valuation.fx_to_inr  # exactly 1 for INR
            # One formula for every reader (ADR-0022 rule 7). The native figure is for display
            # and the native P&L; the INR one is what rolls up, so it is not the native
            # figure converted.
            current_value, current_value_inr = valuation.value_paise(net_units)
            unrealized = current_value - invested_paise
            unrealized_inr = current_value_inr - invested_inr_paise
            if inst.currency == "INR":
                fx_pnl_inr = 0
                price_pnl_inr = unrealized_inr
            else:
                fx_pnl_inr = sum(
                    to_inr_paise(lot.cost_paise, fx_rate)
                    - to_inr_paise(lot.cost_paise, lot.fx_rate_to_inr)
                    for lot in lots
                )
                price_pnl_inr = unrealized_inr - fx_pnl_inr

        holdings.append(
            Holding(
                instrument_id=inst.id,
                symbol=inst.symbol,
                name=inst.name,
                asset_class=inst.asset_class,
                currency=inst.currency,
                net_units=net_units,
                avg_cost_native=avg_cost,
                invested_native_paise=invested_paise,
                current_nav=valuation.price_native if valuation else None,
                current_value_native_paise=current_value,
                unrealized_pnl_native_paise=unrealized,
                invested_inr_paise=invested_inr_paise,
                current_value_inr_paise=current_value_inr,
                unrealized_pnl_inr_paise=unrealized_inr,
                price_pnl_inr_paise=price_pnl_inr,
                fx_pnl_inr_paise=fx_pnl_inr,
                nav_staleness_days=(
                    (as_of - valuation.as_of).days
                    if as_of is not None
                    and valuation is not None
                    and valuation.source in ("market", "manual")
                    else None
                ),
                price_source=valuation.source if valuation else None,
                price_as_of=valuation.as_of if valuation else None,
                price_inr=valuation.price_inr if valuation else None,
                pricing_mode=inst.pricing_mode,
                supports_price_feed=class_has_feed(inst.asset_class, inst.exchange),
                account_id=account_id,
            )
        )

    holdings.sort(key=lambda h: h.symbol)
    return holdings


def summarize_holdings(holdings: list[Holding]) -> HoldingsValueRollup:
    """Roll up holdings into portfolio value tiles in **INR** (every holding the book valued).

    Sums the per-holding ``*_inr_paise`` fields (not the native ones), so a mixed-currency
    portfolio rolls up correctly. ``unrealized_pnl_paise`` is ``current_value - invested``
    over the valued set — equal to the sum of per-holding INR P&L (integer subtraction, no
    rounding). A holding priced at its trade price is inside the totals and tallied in
    ``trade_priced_count`` (ADR-0022 rule 4). A holding PriceBook could not value (no price, or
    a USD price with no FX rate) is left out of them and tallied in ``fx_unavailable_count``.
    """
    current_value = 0
    invested = 0
    price_pnl = 0
    fx_pnl = 0
    nav_bearing = 0
    trade_priced = 0
    fx_unavailable = 0
    for h in holdings:
        if h.current_value_inr_paise is None:
            fx_unavailable += 1  # the book could not value it: no price, or no FX rate
            continue
        if h.price_source == "trade":
            trade_priced += 1
        nav_bearing += 1
        current_value += h.current_value_inr_paise
        invested += h.invested_inr_paise
        if h.price_pnl_inr_paise is not None:
            price_pnl += h.price_pnl_inr_paise
        if h.fx_pnl_inr_paise is not None:
            fx_pnl += h.fx_pnl_inr_paise

    unrealized_pnl = current_value - invested
    diff = unrealized_pnl - (price_pnl + fx_pnl)
    if diff != 0:
        logger.warning(
            "waterfall_rollup_imbalance",
            price_pnl=price_pnl,
            fx_pnl=fx_pnl,
            unrealized_pnl=unrealized_pnl,
            diff=diff,
        )
        price_pnl += diff
    return HoldingsValueRollup(
        current_value_paise=current_value,
        invested_paise=invested,
        unrealized_pnl_paise=unrealized_pnl,
        price_pnl_paise=price_pnl,
        fx_pnl_paise=fx_pnl,
        holdings_count=nav_bearing,
        trade_priced_count=trade_priced,
        fx_unavailable_count=fx_unavailable,
    )


def _open_lot(txn: InvestmentTransaction) -> _Lot:
    """The lot an acquisition with cost opens: ``buy`` / ``sip`` / ``switch_in``."""
    return _Lot(
        units=txn.units,
        cost_paise=txn.amount_native_paise + txn.fees_native_paise,
        fx_rate_to_inr=txn.fx_rate_to_inr,
        txn_id=txn.id,
        acquired_on=txn.date,
        account_id=txn.account_id,
    )


def _apply(lots: deque[_Lot], txn: InvestmentTransaction, out: _ReplayOut | None = None) -> None:
    """Fold one transaction into an instrument's FIFO lot queue (in place).

    The *sign* of each branch below comes from ``UNIT_SIGN``; the branches exist
    because they differ in **cost basis**, which a sign cannot express — ``bonus``
    opens a zero-cost lot while ``buy`` / ``sip`` / ``switch_in`` carry acquisition
    cost. So this cannot be collapsed into a single signed expression, and
    ``test_apply_unit_effect_matches_unit_sign`` is what keeps the two bound.

    ``out`` collects the lot matches a sell makes (see :class:`_ReplayOut`); the read path
    passes none.
    """
    t = txn.transaction_type
    if t in ("buy", "sip", "switch_in"):
        # switch_in is the acquire-side of a CAS scheme switch: units enter at the
        # switched-in cost, exactly like a buy/sip (ADR-0015 rule 1).
        lots.append(_open_lot(txn))
    elif t == "bonus":
        # Free units, zero cost — fx is moot (to_inr_paise(0, rate) == 0) but carried for shape.
        lots.append(
            _Lot(
                units=txn.units,
                cost_paise=0,
                fx_rate_to_inr=txn.fx_rate_to_inr,
                txn_id=txn.id,
                acquired_on=txn.date,
                account_id=txn.account_id,
            )
        )
    elif t in ("sell", "switch_out"):
        # switch_out is the release-side of a switch: units leave the source scheme
        # FIFO, exactly like a sell (ADR-0015 rule 1).
        _consume_fifo(lots, _SellLeft.of(txn), out)
    # dividend: cash payout, no lot effect.
    # split: deferred (ADR-0015 rule 1: a split rescales earlier lots in place and keeps
    # their dates; not built). No importer produces a `split` row today (the CSV importer
    # and manual entry both reject it), so this branch is unreachable — kept for when a
    # corporate-action source lands.
    # TODO(F7): implement rescale if a need lands.
    elif t == "split":
        logger.warning("holdings.unsupported_type_ignored", txn_type=t, txn_id=txn.id)


def _share(remaining: int, units: Decimal, units_remaining: Decimal) -> int:
    """Half-even proportional share of ``remaining`` for ``units`` of ``units_remaining``."""
    return int(
        (Decimal(remaining) * units / units_remaining).to_integral_value(rounding=ROUND_HALF_EVEN)
    )


def _consume(
    lots: deque[_Lot], sell: _SellLeft, out: _ReplayOut | None, kind: RealisedLotKindStr
) -> None:
    """Remove ``sell.units`` from the front of ``lots``, releasing cost basis.

    Whole lots are popped; the boundary lot releases a proportional share of its remaining
    cost. With ``out``, each consumed piece is also recorded as a :class:`LotMatch` marked
    ``kind``: the sell's gross amount and fees are allocated across the pieces in replay
    order, each the half-even proportional share of what remains by units, the last piece
    taking the remainder (ADR-0015 rule 5). ``sell`` is updated in place with what is left.
    Handles no shortfall; :func:`_consume_fifo` does.
    """
    txn = sell.txn
    while sell.units > 0 and lots:
        lot = lots[0]
        if lot.units <= sell.units:
            matched, released = lot.units, lot.cost_paise
            lots.popleft()
        else:
            matched = sell.units
            released = _share(lot.cost_paise, sell.units, lot.units)
            lot.cost_paise -= released
            lot.units -= sell.units
        if out is not None:
            if matched == sell.units:
                proceeds, fees = sell.gross, sell.fees
            else:
                proceeds = _share(sell.gross, matched, sell.units)
                fees = _share(sell.fees, matched, sell.units)
            sell.gross -= proceeds
            sell.fees -= fees
            out.matches.append(
                LotMatch(
                    sell_txn_id=txn.id,
                    buy_txn_id=lot.txn_id,
                    units=matched,
                    cost_native_paise=released,
                    proceeds_native_paise=proceeds,
                    sell_fees_native_paise=fees,
                    buy_date=lot.acquired_on,
                    sell_date=txn.date,
                    kind=kind,
                    account_id=txn.account_id,
                )
            )
        sell.units -= matched


def _consume_fifo(lots: deque[_Lot], sell: _SellLeft, out: _ReplayOut | None) -> None:
    """Consume the sell's remaining units from the oldest lots first (ADR-0015 rule 2).

    Units no lot covers go to ``out.uncovered``. With no ``out`` (the read path) an oversell
    clamps at empty and logs: the read-model never crashes on bad stored data.
    """
    _consume(lots, sell, out, "fifo")
    if sell.units > 0:
        txn = sell.txn
        if out is not None:
            out.uncovered.append((txn.id, sell.units))
        else:
            logger.warning(
                "holdings.oversell_clamped",
                instrument_id=txn.instrument_id,
                txn_id=txn.id,
                unmatched_units=str(sell.units),
            )


def _apply_day(lots: deque[_Lot], day: list[InvestmentTransaction], out: _ReplayOut | None) -> None:
    """Fold one date's rows (id order) for an instrument that nets intraday (rule 7).

    The day's sells take the day's buys in source order as ``intraday`` matches; those buys
    open no lot. What is left is rule 3's: a residual buy opens a lot, a residual sell
    consumes FIFO, and every other row is applied as usual, all in source order. Only one
    side of a day can have a remainder, so no (sell, buy) pair is ever both kinds.
    """
    day_buys = deque(_open_lot(t) for t in day if t.transaction_type in _NETTED_BUYS)
    sells = {t.id: _SellLeft.of(t) for t in day if t.transaction_type in _NETTED_SELLS}
    if not day_buys or not sells:
        for t in day:
            _apply(lots, t, out)
        return
    for sell in sells.values():
        _consume(day_buys, sell, out, "intraday")
        if not day_buys:
            break
    residual = {lot.txn_id: lot for lot in day_buys}
    for t in day:
        if t.transaction_type in _NETTED_BUYS:
            if (lot := residual.get(t.id)) is not None:
                lots.append(lot)
        elif t.transaction_type in _NETTED_SELLS:
            _consume_fifo(lots, sells[t.id], out)  # a no-op when the day netted it fully
        else:
            _apply(lots, t, out)


def _replay(
    txns: Iterable[InvestmentTransaction],
    *,
    nets_intraday: bool,
    out: _ReplayOut | None = None,
) -> deque[_Lot]:
    """The one replay holdings and the rebuild share (ADR-0015 rule 4).

    ``txns`` is one instrument's rows in ``(date, id)`` order. Without netting each row is
    applied in turn; with it, each date goes through :func:`_apply_day`. Returns the open lots.
    """
    lots: deque[_Lot] = deque()
    if not nets_intraday:
        for txn in txns:
            _apply(lots, txn, out)
        return lots
    for _, day in groupby(txns, key=lambda t: t.date):
        _apply_day(lots, list(day), out)
    return lots


def rebuild_realised_lots(session: Session, *, user_id: UUID, instrument_id: int) -> None:
    """Replace one instrument's ``realised_lots`` with a fresh replay (ADR-0015, ADR-0019).

    The replay is scoped strictly per account (CBDT Circular 768), and nets same-day
    trades first for an ``indian_equity`` instrument (rule 7), so the rows carry both
    ``fifo`` matches and ``intraday`` matches, marked by ``kind``.

    Call after every write to the instrument's investment transactions, in the same DB
    transaction. Raises :class:`OversellError`, before writing anything, if the replay
    leaves a sell uncovered; the caller owns the rollback. Never commits. Ignores
    ``archived_at``: an archived instrument keeps its rows.
    """
    session.flush()  # sessions here are autoflush=False; the replay must see pending rows
    txns = list(
        session.scalars(
            select(InvestmentTransaction)
            .where(
                InvestmentTransaction.user_id == user_id,
                InvestmentTransaction.instrument_id == instrument_id,
            )
            .order_by(InvestmentTransaction.account_id, *_REPLAY_ORDER)
        )
    )
    asset_class = session.scalar(
        select(Instrument.asset_class).where(
            Instrument.id == instrument_id, Instrument.user_id == user_id
        )
    )
    out = _ReplayOut(matches=[], uncovered=[])
    for _, acc_txns in groupby(txns, key=lambda t: t.account_id):
        _replay(acc_txns, nets_intraday=asset_class in _NETS_INTRADAY, out=out)
    if out.uncovered:
        raise OversellError(instrument_id=instrument_id, uncovered=out.uncovered)

    session.execute(
        delete(RealisedLot).where(
            RealisedLot.user_id == user_id,
            RealisedLot.sell_txn_id.in_(
                select(InvestmentTransaction.id).where(
                    InvestmentTransaction.user_id == user_id,
                    InvestmentTransaction.instrument_id == instrument_id,
                )
            ),
        )
    )
    session.add_all(
        RealisedLot(
            user_id=user_id,
            account_id=m.account_id,
            sell_txn_id=m.sell_txn_id,
            buy_txn_id=m.buy_txn_id,
            units=m.units,
            cost_native_paise=m.cost_native_paise,
            proceeds_native_paise=m.proceeds_native_paise,
            sell_fees_native_paise=m.sell_fees_native_paise,
            buy_date=m.buy_date,
            sell_date=m.sell_date,
            kind=m.kind,
        )
        for m in out.matches
    )
    session.flush()
