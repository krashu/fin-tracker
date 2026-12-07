"""PriceBook: the one place that turns closes, manual valuations, trades and FX into a value.

ADR-0022 rules 4 and 5. A reader loads a book for a user, a set of instruments and a window,
then asks for an instrument's per-unit value on any day in the window. ``load`` runs a bounded
number of queries and ``value_on`` is a bisect over lists built there, so a daily series costs
no queries at all.

A ``market`` instrument takes the newest stored close on or before the day, then its manual
valuation once that valuation's date has come, then its trade price. A ``manual`` instrument
skips the store. With none of those the value is ``None``, never 1 or 0. A USD price is
converted at the newest ``fx_rates`` rate on or before the day, and before the first stored
rate at the rate stamped on the user's newest trade of that instrument (ADR-0016).

Prices stay ``Decimal``. Nothing here reads the network, the clock or ``holdings_service``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from itertools import groupby
from typing import Literal, NamedTuple, cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.log_config import get_logger
from app.models import FxRateQuote, Instrument, InvestmentTransaction
from app.models.account import CurrencyStr
from app.models.investment_transaction import UNIT_SIGN, InvestmentTxnTypeStr
from app.models.market_pricing import MarketInstrument, MarketPriceHistory

from .money import from_micros
from .query import filled_series, observed_series, price_on
from .store import get_instrument
from .symbols import UnsupportedPriceKey, price_key_for, resolve_price_key

logger = get_logger(__name__)

PriceSource = Literal["market", "manual", "trade"]

_ONE = Decimal(1)
_PAISE = Decimal(100)
_CURRENCIES = ("INR", "USD")


@dataclass(frozen=True, slots=True)
class Valuation:
    """A per-unit value with where it came from."""

    price_native: Decimal  # per unit, in ``currency``
    currency: CurrencyStr
    fx_to_inr: Decimal  # exactly Decimal(1) for INR
    source: PriceSource
    as_of: date  # close date, manual valuation date, or last priced trade date

    @property
    def price_inr(self) -> Decimal:
        return self.price_native * self.fx_to_inr

    def value_paise(self, units: Decimal) -> tuple[int, int]:
        """The value of ``units`` as (native paise, INR paise), the one formula of ADR-0022 rule 7.

        Each is ``units`` times the matching per-unit price, in paise, rounded half-even once and
        in ``Decimal``. The INR figure is not the native one converted, so a sub-cent native
        remainder does not move it. Holdings, the chart and net worth all call this.
        """
        native = (units * self.price_native * _PAISE).to_integral_value(rounding=ROUND_HALF_EVEN)
        inr = (units * self.price_inr * _PAISE).to_integral_value(rounding=ROUND_HALF_EVEN)
        return int(native), int(inr)


@dataclass(slots=True)
class _Entry:
    currency: CurrencyStr  # of the instrument: manual and trade prices are in it
    market_currency: CurrencyStr | None  # of the stored closes; None when it has no store key
    close_days: list[date]
    close_micros: list[int]
    manual: tuple[date, Decimal] | None
    trade_days: list[date]  # days on which the trade price changed
    trade_prices: list[Decimal]
    trade_as_of: list[date]  # date of the last priced trade as of each of those days
    stamp_days: list[date]  # one per transaction, oldest first
    stamp_fx: list[Decimal]


class PriceBook:
    """Values instruments over ``[start, end]``. Build it with :meth:`load`."""

    def __init__(
        self,
        *,
        start: date,
        end: date,
        entries: dict[int, _Entry],
        fx_days: list[date],
        fx_rates: list[Decimal],
    ) -> None:
        self._start = start
        self._end = end
        self._entries = entries
        self._fx_days = fx_days
        self._fx_rates = fx_rates

    @classmethod
    def load(
        cls,
        session: Session,
        *,
        user_id: UUID,
        instruments: Sequence[Instrument],
        start: date,
        end: date,
    ) -> PriceBook:
        """Read what the window needs in four queries, plus one seed seek per market instrument.

        The reads are the ``MarketInstrument`` rows of every key, the closes in the window, the
        ``fx_rates`` rows from the one at-or-before ``start`` through ``end``, and the user's
        transactions in these instruments (``user_id`` filtered, ADR-0003).
        """
        if start > end:
            raise ValueError("start must not be after end")
        keys = _price_keys(instruments)
        stored = _stored_closes(session, keys, start, end)
        transactions = _transactions(session, user_id, [i.id for i in instruments])

        entries: dict[int, _Entry] = {}
        for inst in instruments:
            key = keys.get(inst.id)
            market = stored.get(key) if key is not None else None
            txns = transactions.get(inst.id, [])
            trade_days, trade_prices, trade_as_of = _trade_series(txns)
            manual = (
                (inst.nav_updated_at.date(), inst.current_nav)
                if inst.current_nav is not None and inst.nav_updated_at is not None
                else None
            )
            entries[inst.id] = _Entry(
                currency=inst.currency,
                market_currency=market.currency if market else None,
                close_days=market.days if market else [],
                close_micros=market.micros if market else [],
                manual=manual,
                trade_days=trade_days,
                trade_prices=trade_prices,
                trade_as_of=trade_as_of,
                stamp_days=[t.day for t in txns],
                stamp_fx=[t.fx_rate_to_inr for t in txns],
            )

        needs_fx = any("USD" in (e.currency, e.market_currency) for e in entries.values())
        fx_days, fx_rates = _fx_rows(session, start, end) if needs_fx else ([], [])
        return cls(start=start, end=end, entries=entries, fx_days=fx_days, fx_rates=fx_rates)

    def value_on(self, instrument_id: int, day: date) -> Valuation | None:
        """The per-unit value on ``day``, or ``None`` when no source has a price (or no FX).

        ``ValueError`` outside the loaded window. An instrument that was not loaded has no price.
        """
        if not self._start <= day <= self._end:
            raise ValueError(f"{day} is outside the loaded window {self._start}..{self._end}")
        entry = self._entries.get(instrument_id)
        if entry is None:
            return None
        if entry.market_currency is not None:
            i = bisect_right(entry.close_days, day) - 1
            if i >= 0:
                return self._convert(
                    entry,
                    from_micros(entry.close_micros[i]),
                    entry.market_currency,
                    "market",
                    entry.close_days[i],
                    day,
                )
        if entry.manual is not None and entry.manual[0] <= day:
            return self._convert(
                entry, entry.manual[1], entry.currency, "manual", entry.manual[0], day
            )
        i = bisect_right(entry.trade_days, day) - 1
        if i >= 0:
            return self._convert(
                entry, entry.trade_prices[i], entry.currency, "trade", entry.trade_as_of[i], day
            )
        return None

    def latest(self, instrument_id: int) -> Valuation | None:
        """The value on the last day of the window."""
        return self.value_on(instrument_id, self._end)

    def _convert(
        self,
        entry: _Entry,
        price: Decimal,
        currency: CurrencyStr,
        source: PriceSource,
        as_of: date,
        day: date,
    ) -> Valuation | None:
        fx = _ONE if currency == "INR" else self._usd_fx(entry, day)
        if fx is None:
            return None
        return Valuation(price, currency, fx, source, as_of)

    def _usd_fx(self, entry: _Entry, day: date) -> Decimal | None:
        i = bisect_right(self._fx_days, day) - 1
        if i >= 0:
            return self._fx_rates[i]
        j = (
            bisect_right(entry.stamp_days, day) - 1
        )  # before the first stored rate (ADR-0022 rule 5)
        return entry.stamp_fx[j] if j >= 0 else None


def daily_by_key(
    session: Session,
    price_key: str,
    start: date,
    end: date,
    *,
    observed_only: bool = False,
) -> list[tuple[date, Decimal]]:
    """Native closes of one price key, for benchmark legs (global: no user, ADR-0003).

    With ``observed_only`` the stored rows in ``[start, end]``. Otherwise one point per calendar
    day, carried forward from a seed close before ``start``, so a day before the first close is
    left out. An unknown key gives ``[]``.
    """
    market = get_instrument(session, price_key)
    if market is None:
        return []
    if observed_only:
        return [
            (p.day, from_micros(p.nav_micros))
            for p in observed_series(session, market.id, start, end)
        ]
    return [
        (p.day, from_micros(p.nav_micros)) for p in filled_series(session, market.id, start, end)
    ]


# -- loading --------------------------------------------------------------------------


@dataclass(slots=True)
class _Closes:
    currency: CurrencyStr
    days: list[date]
    micros: list[int]


class _Txn(NamedTuple):
    day: date
    transaction_type: InvestmentTxnTypeStr
    units: Decimal
    amount_native_paise: int
    fx_rate_to_inr: Decimal


def _price_keys(instruments: Sequence[Instrument]) -> dict[int, str]:
    """Canonical price key of each ``market`` instrument that has one."""
    keys: dict[int, str] = {}
    for inst in instruments:
        if inst.pricing_mode != "market":
            continue
        raw = price_key_for(inst)
        if raw is None:
            continue
        try:
            keys[inst.id] = resolve_price_key(raw).price_key
        except UnsupportedPriceKey:
            logger.warning("price_book_unsupported_key", instrument_id=inst.id)
    return keys


def _stored_closes(
    session: Session, keys: dict[int, str], start: date, end: date
) -> dict[str, _Closes]:
    """Closes by price key: the window's rows, with one close before ``start`` as the seed."""
    if not keys:
        return {}
    wanted = set(keys.values())
    rows = session.execute(
        select(MarketInstrument.id, MarketInstrument.price_key, MarketInstrument.currency).where(
            MarketInstrument.price_key.in_(wanted)
        )
    ).all()
    by_id = {r.id: r for r in rows if r.currency in _CURRENCIES}
    if not by_id:
        return {}

    series = {r.id: _Closes(cast(CurrencyStr, r.currency), [], []) for r in by_id.values()}
    window = session.execute(
        select(
            MarketPriceHistory.instrument_id,
            MarketPriceHistory.nav_date,
            MarketPriceHistory.nav_micros,
        )
        .where(
            MarketPriceHistory.instrument_id.in_(by_id),
            MarketPriceHistory.nav_date >= start,
            MarketPriceHistory.nav_date <= end,
        )
        .order_by(MarketPriceHistory.instrument_id, MarketPriceHistory.nav_date)
    ).all()
    for row in window:
        series[row.instrument_id].days.append(row.nav_date)
        series[row.instrument_id].micros.append(row.nav_micros)
    for market_id, closes in series.items():
        if closes.days and closes.days[0] == start:
            continue
        seed = price_on(session, market_id, start - timedelta(days=1))
        if seed is not None:
            closes.days.insert(0, seed.day)
            closes.micros.insert(0, seed.nav_micros)
    return {by_id[market_id].price_key: closes for market_id, closes in series.items()}


def _fx_rows(session: Session, start: date, end: date) -> tuple[list[date], list[Decimal]]:
    """USD to INR rates from the one on or before ``start`` through ``end``, in one read."""
    pair = (FxRateQuote.from_currency == "USD", FxRateQuote.to_currency == "INR")
    seed_day = (
        select(func.max(FxRateQuote.date)).where(*pair, FxRateQuote.date <= start).scalar_subquery()
    )
    rows = session.execute(
        select(FxRateQuote.date, FxRateQuote.rate)
        .where(*pair, FxRateQuote.date <= end, FxRateQuote.date >= func.coalesce(seed_day, start))
        .order_by(FxRateQuote.date)
    ).all()
    return [r.date for r in rows], [r.rate for r in rows]


def _transactions(
    session: Session, user_id: UUID, instrument_ids: Sequence[int]
) -> dict[int, list[_Txn]]:
    """The user's transactions in these instruments, oldest first, across every account."""
    rows = session.execute(
        select(
            InvestmentTransaction.instrument_id,
            InvestmentTransaction.date,
            InvestmentTransaction.transaction_type,
            InvestmentTransaction.units,
            InvestmentTransaction.amount_native_paise,
            InvestmentTransaction.fx_rate_to_inr,
        )
        .where(
            InvestmentTransaction.user_id == user_id,
            InvestmentTransaction.instrument_id.in_(instrument_ids),
        )
        .order_by(InvestmentTransaction.date, InvestmentTransaction.id)
    ).all()
    grouped: dict[int, list[_Txn]] = defaultdict(list)
    for row in rows:
        grouped[row.instrument_id].append(_Txn(*row[1:]))
    return grouped


def _trade_series(txns: Sequence[_Txn]) -> tuple[list[date], list[Decimal], list[date]]:
    """The native trade price after each day that changed it, with the last priced trade's date.

    A day's priced trades (units and amount above 0) set the price to their amount over their
    units. A day with none but a zero-amount unit change, such as a bonus, scales the price by
    units before over units after, when both are above 0. A day with both is the priced trades
    alone: they were struck after the free units arrived.
    """
    days: list[date] = []
    prices: list[Decimal] = []
    as_ofs: list[date] = []
    units = Decimal(0)
    price: Decimal | None = None
    as_of: date | None = None
    for day, group in groupby(txns, key=lambda t: t.day):
        rows = list(group)
        before = units
        units += sum((UNIT_SIGN.get(t.transaction_type, 0) * t.units for t in rows), Decimal(0))
        priced = [t for t in rows if t.units > 0 and t.amount_native_paise > 0]
        if priced:
            amount = sum(t.amount_native_paise for t in priced)
            price = Decimal(amount) / (_PAISE * sum((t.units for t in priced), Decimal(0)))
            as_of = day
        elif price is not None and units != before and before > 0 and units > 0:
            price = price * before / units
        else:
            continue
        days.append(day)
        prices.append(price)
        as_ofs.append(cast(date, as_of))
    return days, prices, as_ofs
