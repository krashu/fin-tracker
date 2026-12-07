"""Portfolio assessment and analytics engine (ADR-0021, PRD §F7/§F8/§F9, Milestone 2 Phase 4).

Pure Python implementation using `pyxirr` (no Polars dependency):
1. Daily portfolio valuation series (value, net invested, gain)
2. Asymmetric BOD/EOD True Daily Time-Weighted Return (TWR)
3. Cambridge Associates mPME counterfactual benchmark replay
4. Money-weighted annual return (XIRR)
5. Max drawdown & annualized volatility
6. Period performance breakdown (1M, 3M, 6M, 1Y, 3Y, 5Y, All)
7. Family member / account attribution
8. Epoch-and-prices-version cached timeseries
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from pyxirr import xirr as _pyxirr_xirr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.fiscal_year import fy_start_year
from app.core.log_config import get_logger
from app.models.instrument import Instrument
from app.models.investment_account import InvestmentAccount
from app.models.investment_transaction import InvestmentTransaction
from app.schemas.portfolio_timeseries import (
    PeriodPerformance,
    PortfolioTimeseriesPoint,
    PortfolioTimeseriesResponse,
    ScopeTypeStr,
)
from app.services.market_pricing import PriceBook, Valuation, daily_by_key
from app.services.market_pricing.version import prices_version

logger = get_logger(__name__)

_EPS = 1e-9
_UNITS_EPS = Decimal("1e-9")

# In-memory epoch cache for timeseries calculation results
_TIMESERIES_CACHE: dict[tuple[Any, ...], tuple[datetime, PortfolioTimeseriesResponse]] = {}
_USER_TX_EPOCHS: dict[UUID, int] = defaultdict(int)
# ``to_date`` is client-chosen, so the key space is open-ended; evict the oldest entry past this.
_TIMESERIES_CACHE_MAX = 256


def _cache_put(key: tuple[Any, ...], response: PortfolioTimeseriesResponse) -> None:
    _TIMESERIES_CACHE[key] = (clock.naive_utcnow(), response)
    while len(_TIMESERIES_CACHE) > _TIMESERIES_CACHE_MAX:
        oldest = min(_TIMESERIES_CACHE, key=lambda k: _TIMESERIES_CACHE[k][0])
        del _TIMESERIES_CACHE[oldest]


def _trim_from(
    response: PortfolioTimeseriesResponse, from_date: date | None
) -> PortfolioTimeseriesResponse:
    """The response limited to points on/after ``from_date``; the cached original is untouched."""
    if from_date is None:
        return response
    return response.model_copy(
        update={"points": [p for p in response.points if p.date >= from_date]}
    )


def bump_user_tx_epoch(user_id: UUID) -> None:
    """Increment user transaction epoch to invalidate memory cache."""
    _USER_TX_EPOCHS[user_id] += 1
    to_delete = [k for k in _TIMESERIES_CACHE if k[0] == user_id]
    for k in to_delete:
        _TIMESERIES_CACHE.pop(k, None)


def invalidate_portfolio_cache(user_id: UUID | None = None) -> None:
    """Clear memory cache globally or for a specific user."""
    if user_id is None:
        _TIMESERIES_CACHE.clear()
        _USER_TX_EPOCHS.clear()
    else:
        bump_user_tx_epoch(user_id)


@dataclass(frozen=True, slots=True)
class TradeItem:
    member: str
    instrument_id: int
    trade_date: date
    units: float  # + bought, - sold
    amount: float  # + paid in (cash outflow from investor), - taken out
    fees: float = 0.0
    dividend: float = 0.0


@dataclass(frozen=True, slots=True)
class DailyValuationPoint:
    day: date
    value: float
    net_invested: float
    gain: float
    daily_return: float  # R_t
    cumulative_twr: float
    net_cashflow: float = 0.0
    benchmark_value: float | None = None
    is_invested: bool = True


@dataclass(frozen=True, slots=True)
class BenchmarkReplayPoint:
    day: date
    units: float
    value: float
    price: float


@dataclass(frozen=True, slots=True)
class MemberAttribution:
    member: str
    current_value: float
    net_invested: float
    gain: float
    xirr: float | None
    weight: float  # share of total portfolio (0.0 to 1.0)


@dataclass(frozen=True, slots=True)
class MonthlyReturn:
    year: int
    month: int
    return_pct: float


@dataclass(slots=True)
class PortfolioReport:
    start_date: date
    end_date: date
    current_value: float
    net_invested: float
    total_gain: float
    xirr: float | None
    twr_cumulative: float
    twr_annualized: float | None
    max_drawdown: float
    volatility_annualized: float | None
    benchmark_key: str | None = None
    benchmark_current_value: float | None = None
    benchmark_xirr: float | None = None
    alpha: float | None = None
    daily_series: list[DailyValuationPoint] = field(default_factory=list)
    monthly_returns: list[MonthlyReturn] = field(default_factory=list)
    member_attributions: list[MemberAttribution] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def compute_xirr(dates: Sequence[date], amounts: Sequence[float]) -> float | None:
    """Compute annualised XIRR using pyxirr.

    Amounts follow investor perspective: negative for cash invested, positive for receipts.
    """
    cleaned_dates: list[date] = []
    cleaned_amounts: list[float] = []
    for d, a in zip(dates, amounts, strict=False):
        if abs(a) > _EPS:
            cleaned_dates.append(d)
            cleaned_amounts.append(a)

    if (
        not cleaned_amounts
        or all(a > 0 for a in cleaned_amounts)
        or all(a < 0 for a in cleaned_amounts)
    ):
        return None
    try:
        val = _pyxirr_xirr(cleaned_dates, cleaned_amounts)
        if val is None or math.isnan(val) or math.isinf(val):
            return None
        if val < -0.9999 or val > 100.0:
            return None
        return float(val)
    except Exception:
        return None


# The daily series has one point per calendar day (weekends carry the last price), so its
# returns annualise by calendar days, not trading days.
_DAYS_PER_YEAR = 365.0


class Valuer(Protocol):
    """What the report needs from prices: a per-unit INR value of an instrument on a day."""

    def value_on(self, instrument_id: int, day: date) -> Valuation | None: ...


class _NoPrices:
    """The valuer for a report with no trades, which never asks it for a value."""

    def value_on(self, instrument_id: int, day: date) -> Valuation | None:
        return None


def load_user_trades(
    session: Session,
    user_id: UUID,
    *,
    scope_type: str = "all",
    scope_id: int | None = None,
) -> list[TradeItem]:
    """Load and normalize user investment transactions into a trade stream."""
    inst_stmt = select(Instrument).where(Instrument.user_id == user_id)
    insts = session.scalars(inst_stmt).all()
    inst_map = {i.id: i for i in insts}

    acc_stmt = select(InvestmentAccount).where(InvestmentAccount.user_id == user_id)
    accounts = session.scalars(acc_stmt).all()
    # Account names aren't unique per user and the member label is the grouping key, so a
    # repeated name gets its id appended instead of merging two accounts into one member.
    name_counts = Counter(a.name for a in accounts)
    acc_map = {
        a.id: (a.name if name_counts[a.name] == 1 else f"{a.name} (#{a.id})") for a in accounts
    }

    txn_stmt = select(InvestmentTransaction).where(InvestmentTransaction.user_id == user_id)
    if scope_type == "account" and scope_id is not None and scope_id > 0:
        txn_stmt = txn_stmt.where(InvestmentTransaction.account_id == scope_id)

    txn_stmt = txn_stmt.order_by(InvestmentTransaction.date.asc(), InvestmentTransaction.id.asc())
    txns = session.scalars(txn_stmt).all()

    trades: list[TradeItem] = []
    for t in txns:
        inst = inst_map.get(t.instrument_id)
        if inst is None:
            continue
        member = acc_map.get(t.account_id, "Self")

        units = float(t.units)
        fx = float(t.fx_rate_to_inr)
        gross_paise = int(round(t.amount_native_paise * fx))
        fees_paise = int(round(t.fees_native_paise * fx))

        ttype = t.transaction_type
        if ttype in ("buy", "sip", "switch_in"):
            trades.append(
                TradeItem(
                    member=member,
                    instrument_id=t.instrument_id,
                    trade_date=t.date,
                    units=units,
                    amount=(gross_paise + fees_paise) / 100.0,
                    fees=fees_paise / 100.0,
                    dividend=0.0,
                )
            )
        elif ttype in ("sell", "switch_out"):
            trades.append(
                TradeItem(
                    member=member,
                    instrument_id=t.instrument_id,
                    trade_date=t.date,
                    units=-units,
                    amount=-(gross_paise - fees_paise) / 100.0,
                    fees=fees_paise / 100.0,
                    dividend=0.0,
                )
            )
        elif ttype == "dividend":
            trades.append(
                TradeItem(
                    member=member,
                    instrument_id=t.instrument_id,
                    trade_date=t.date,
                    units=0.0,
                    amount=0.0,
                    fees=0.0,
                    dividend=gross_paise / 100.0,
                )
            )
        elif ttype in ("bonus", "split"):
            trades.append(
                TradeItem(
                    member=member,
                    instrument_id=t.instrument_id,
                    trade_date=t.date,
                    units=units,
                    amount=0.0,
                    fees=0.0,
                    dividend=0.0,
                )
            )

    return trades


def calculate_portfolio_report(
    session: Session,
    trades: Sequence[TradeItem],
    *,
    book: Valuer,
    end: date | None = None,
    benchmark_key: str | None = "INDEX:NSEI",
    base_currency: str = "INR",
) -> PortfolioReport:
    """Analyze a portfolio given a stream of trades and reference pricing.

    Implements:
    - Asymmetric BOD Inflows / EOD Outflows True Daily TWR (W=1 Inflows, W=0 Outflows).
    - Every position valued through ``book`` (ADR-0022): market price, then manual valuation,
      then trade price, USD at that day's FX. An instrument with no value counts as 0 and is noted.
    - Cambridge Associates mPME counterfactual benchmark replay.
    - Continuous frozen TWR linking across zero-holdings liquidation gaps.
    """
    end_date = end or clock.today()
    if not trades:
        return PortfolioReport(
            start_date=end_date,
            end_date=end_date,
            current_value=0.0,
            net_invested=0.0,
            total_gain=0.0,
            xirr=None,
            twr_cumulative=0.0,
            twr_annualized=None,
            max_drawdown=0.0,
            volatility_annualized=None,
            benchmark_key=benchmark_key,
        )

    valid_trades = [t for t in trades if t.trade_date <= end_date]
    if not valid_trades:
        return PortfolioReport(
            start_date=end_date,
            end_date=end_date,
            current_value=0.0,
            net_invested=0.0,
            total_gain=0.0,
            xirr=None,
            twr_cumulative=0.0,
            twr_annualized=None,
            max_drawdown=0.0,
            volatility_annualized=None,
            benchmark_key=benchmark_key,
        )

    start_date = min(t.trade_date for t in valid_trades)
    notes: list[str] = []

    # Benchmark leg (INR index funds): the stored closes of the key (ADR-0022 rule 18). Days
    # before the first close carry that close backwards, so a portfolio that starts before the
    # benchmark's history still replays into it instead of reading 0.
    bench_prices: dict[date, float] | None = None
    if benchmark_key:
        closes = daily_by_key(session, benchmark_key, start_date, end_date)
        if closes:
            bench_prices = {day: float(close) for day, close in closes}
            first_day, first_close = closes[0]
            day = start_date
            while day < first_day:
                bench_prices[day] = float(first_close)
                day += timedelta(days=1)
        else:
            notes.append(f"{benchmark_key}: no market prices cached")

    # Instruments the book has no value for; each is noted and logged once and counts as 0.
    unpriced: set[int] = set()

    def value_inr(instrument_id: int, units: Decimal, d: date) -> float:
        """The position's INR value on ``d``: the whole paise of ``value_paise``, in rupees."""
        valuation = book.value_on(instrument_id, d)
        if valuation is None:
            if instrument_id not in unpriced:
                unpriced.add(instrument_id)
                logger.warning("valuation_missing", instrument_id=instrument_id, day=d)
            return 0.0
        return valuation.value_paise(units)[1] / 100.0

    def get_b_price_inr(d: date) -> float:
        if not benchmark_key or bench_prices is None:
            return 0.0
        return bench_prices.get(d, 0.0)

    # Group trades by date
    trades_by_date: dict[date, list[TradeItem]] = defaultdict(list)
    for t in valid_trades:
        trades_by_date[t.trade_date].append(t)

    current_units: dict[int, Decimal] = defaultdict(Decimal)
    daily_points: list[DailyValuationPoint] = []

    cum_net_invested = 0.0
    prev_value = 0.0
    cum_twr_factor = 1.0
    daily_returns: list[float] = []

    # Benchmark mPME state
    b_units = 0.0
    last_b_price = 0.0

    curr_day = start_date
    one_day = timedelta(days=1)

    while curr_day <= end_date:
        day_net_inflow = 0.0
        day_gross_inflow = 0.0
        day_dividend = 0.0

        # Pre-trade valuation today (V_{d, pre}) using existing units at today's prices
        pre_trade_val = 0.0
        for instrument_id, units in current_units.items():
            if abs(units) <= _UNITS_EPS:
                continue
            pre_trade_val += value_inr(instrument_id, units, curr_day)

        # Process trades on this day
        if curr_day in trades_by_date:
            for t in trades_by_date[curr_day]:
                current_units[t.instrument_id] += Decimal(str(t.units))
                day_net_inflow += t.amount
                if t.amount > 0:
                    day_gross_inflow += t.amount
                day_dividend += t.dividend
                cum_net_invested += t.amount

        # Value current units in INR
        day_value = 0.0
        for instrument_id, units in current_units.items():
            if abs(units) <= _UNITS_EPS:
                continue
            day_value += value_inr(instrument_id, units, curr_day)

        # Asymmetric BOD Inflows / EOD Outflows True Daily TWR
        # Denom_d = V_{d-1} + max(0, CF_net) if > 0 else CF_in_gross
        if (prev_value + max(0.0, day_net_inflow)) > _EPS:
            denom = prev_value + max(0.0, day_net_inflow)
        else:
            denom = max(0.0, day_gross_inflow)

        if denom > _EPS and (day_value > _EPS or prev_value > _EPS or day_gross_inflow > _EPS):
            daily_r = (day_value - prev_value - day_net_inflow + day_dividend) / denom
        else:
            # Zero-balance liquidation gap or uninvested period
            daily_r = 0.0

        daily_returns.append(daily_r)
        cum_twr_factor *= 1.0 + daily_r
        gain = day_value - cum_net_invested

        # Cambridge Associates mPME Benchmark Replay Step
        b_price_today = get_b_price_inr(curr_day)
        if b_price_today <= _EPS and last_b_price > _EPS:
            b_price_today = last_b_price
        if b_price_today > _EPS:
            last_b_price = b_price_today

        v_pre = pre_trade_val if pre_trade_val > _EPS else prev_value
        if day_net_inflow > _EPS:
            if b_price_today > _EPS:
                b_units += day_net_inflow / b_price_today
        elif day_net_inflow < -_EPS and v_pre > _EPS:
            # Proportional liquidation on outflow
            withdrawal_fraction = min(1.0, abs(day_net_inflow) / v_pre)
            b_units -= b_units * withdrawal_fraction

        day_benchmark_val = b_units * b_price_today if b_price_today > _EPS else 0.0

        daily_points.append(
            DailyValuationPoint(
                day=curr_day,
                value=day_value,
                net_invested=cum_net_invested,
                gain=gain,
                daily_return=daily_r,
                cumulative_twr=cum_twr_factor - 1.0,
                net_cashflow=day_net_inflow,
                benchmark_value=day_benchmark_val if benchmark_key else None,
                is_invested=(day_value > _EPS),
            )
        )

        prev_value = day_value
        curr_day += one_day

    # Portfolio XIRR Calculation
    xirr_dates: list[date] = []
    xirr_amounts: list[float] = []
    for t in valid_trades:
        if abs(t.amount) > _EPS:
            xirr_dates.append(t.trade_date)
            xirr_amounts.append(-t.amount)
        if t.dividend > _EPS:
            xirr_dates.append(t.trade_date)
            xirr_amounts.append(t.dividend)

    if prev_value > _EPS:
        xirr_dates.append(end_date)
        xirr_amounts.append(prev_value)

    portfolio_xirr = compute_xirr(xirr_dates, xirr_amounts)

    # Max Drawdown (unitized TWR peak-to-trough decline, GIPS standard)
    peak_twr = 1.0
    max_dd = 0.0
    for p in daily_points:
        twr_val = 1.0 + p.cumulative_twr
        if twr_val > peak_twr:
            peak_twr = twr_val
        elif peak_twr > _EPS:
            dd = (twr_val - peak_twr) / peak_twr
            if dd < max_dd:
                max_dd = dd

    # Annualized Volatility
    if len(daily_returns) > 1:
        mean_r = sum(daily_returns) / len(daily_returns)
        var_r = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
        annualized_vol: float | None = math.sqrt(var_r * _DAYS_PER_YEAR)
    else:
        annualized_vol = None

    # TWR Annualized
    total_days = (end_date - start_date).days
    cum_twr = cum_twr_factor - 1.0
    if total_days >= 365 and cum_twr > -1.0:
        annualized_twr: float | None = (1.0 + cum_twr) ** (365.0 / total_days) - 1.0
    else:
        annualized_twr = None

    # Benchmark XIRR & Alpha
    benchmark_xirr: float | None = None
    benchmark_val_terminal: float | None = None
    alpha: float | None = None

    if benchmark_key and daily_points:
        terminal_pt = daily_points[-1]
        benchmark_val_terminal = terminal_pt.benchmark_value
        if benchmark_val_terminal is not None and benchmark_val_terminal > _EPS:
            b_xirr_dates = [t.trade_date for t in valid_trades if abs(t.amount) > _EPS]
            b_xirr_amounts = [-t.amount for t in valid_trades if abs(t.amount) > _EPS]
            b_xirr_dates.append(end_date)
            b_xirr_amounts.append(benchmark_val_terminal)
            benchmark_xirr = compute_xirr(b_xirr_dates, b_xirr_amounts)
            if portfolio_xirr is not None and benchmark_xirr is not None:
                alpha = portfolio_xirr - benchmark_xirr

    # Monthly Returns Heatmap
    monthly_factors: dict[tuple[int, int], float] = defaultdict(lambda: 1.0)
    for p in daily_points:
        monthly_factors[(p.day.year, p.day.month)] *= 1.0 + p.daily_return

    monthly_returns: list[MonthlyReturn] = [
        MonthlyReturn(year=yr, month=mo, return_pct=factor - 1.0)
        for (yr, mo), factor in sorted(monthly_factors.items())
    ]

    # Member Attribution
    members = sorted({t.member for t in valid_trades})
    member_attributions: list[MemberAttribution] = []
    total_val = prev_value

    for m in members:
        m_trades = [t for t in valid_trades if t.member == m]
        m_units: dict[int, Decimal] = defaultdict(Decimal)
        m_net_inv = 0.0
        for t in m_trades:
            m_units[t.instrument_id] += Decimal(str(t.units))
            m_net_inv += t.amount

        m_val = 0.0
        for instrument_id, u in m_units.items():
            if abs(u) > _UNITS_EPS:
                m_val += value_inr(instrument_id, u, end_date)

        m_dates = [t.trade_date for t in m_trades if abs(t.amount) > _EPS]
        m_amounts = [-t.amount for t in m_trades if abs(t.amount) > _EPS]
        if m_val > _EPS:
            m_dates.append(end_date)
            m_amounts.append(m_val)
        m_xirr = compute_xirr(m_dates, m_amounts)

        weight = m_val / total_val if total_val > _EPS else 0.0
        member_attributions.append(
            MemberAttribution(
                member=m,
                current_value=m_val,
                net_invested=m_net_inv,
                gain=m_val - m_net_inv,
                xirr=m_xirr,
                weight=weight,
            )
        )

    notes.extend(f"instrument {i}: no price available" for i in sorted(unpriced))

    return PortfolioReport(
        start_date=start_date,
        end_date=end_date,
        current_value=prev_value,
        net_invested=cum_net_invested,
        total_gain=prev_value - cum_net_invested,
        xirr=portfolio_xirr,
        twr_cumulative=cum_twr,
        twr_annualized=annualized_twr,
        max_drawdown=max_dd,
        volatility_annualized=annualized_vol,
        benchmark_key=benchmark_key,
        benchmark_current_value=benchmark_val_terminal,
        benchmark_xirr=benchmark_xirr,
        alpha=alpha,
        daily_series=daily_points,
        monthly_returns=monthly_returns,
        member_attributions=member_attributions,
        notes=notes,
    )


def compute_period_performances(
    daily_points: list[DailyValuationPoint],
    trades: Sequence[TradeItem],
    as_of: date,
) -> list[PeriodPerformance]:
    """Compute performance breakdown over rolling standard periods."""
    if not daily_points:
        return []

    earliest_date = daily_points[0].day
    fy_start = date(fy_start_year(as_of), 4, 1)

    periods_config = [
        ("FYTD", fy_start),
        ("1M", as_of - timedelta(days=30)),
        ("3M", as_of - timedelta(days=91)),
        ("6M", as_of - timedelta(days=182)),
        ("1Y", date(as_of.year - 1, as_of.month, min(as_of.day, 28))),
        ("3Y", date(as_of.year - 3, as_of.month, min(as_of.day, 28))),
        ("5Y", date(as_of.year - 5, as_of.month, min(as_of.day, 28))),
        ("all", earliest_date),
    ]

    results: list[PeriodPerformance] = []

    for label, target_start in periods_config:
        period_start = max(target_start, earliest_date)
        if period_start > as_of:
            continue

        window_points = [p for p in daily_points if period_start <= p.day <= as_of]
        if not window_points:
            continue

        end_pt = window_points[-1]

        # TWR over window: I_end / I_{anchor} - 1
        # Anchor strictly to the last available point before period_start (GIPS standard)
        prev_pts = [p for p in daily_points if p.day < period_start]
        prev_pt = prev_pts[-1] if prev_pts else None
        prev_twr_index = (1.0 + prev_pt.cumulative_twr) if prev_pt else 1.0
        end_twr_index = 1.0 + end_pt.cumulative_twr

        twr_pct = (end_twr_index / prev_twr_index) - 1.0 if prev_twr_index > _EPS else None

        window_days = (as_of - period_start).days
        if window_days >= 365 and twr_pct is not None and twr_pct > -1.0:
            twr_annualized = (1.0 + twr_pct) ** (365.0 / window_days) - 1.0
        else:
            twr_annualized = None

        active_days = sum(1 for p in window_points if p.is_invested)

        # Max Drawdown across window relative to period entry (unitized TWR)
        peak_twr = 1.0
        max_dd = 0.0
        for p in window_points:
            curr_index = (1.0 + p.cumulative_twr) / prev_twr_index if prev_twr_index > _EPS else 1.0
            if curr_index > peak_twr:
                peak_twr = curr_index
            elif peak_twr > _EPS:
                dd = (curr_index - peak_twr) / peak_twr
                if dd < max_dd:
                    max_dd = dd

        # Volatility
        returns = [p.daily_return for p in window_points]
        if len(returns) > 1:
            mean_r = sum(returns) / len(returns)
            var_r = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
            vol = math.sqrt(var_r * _DAYS_PER_YEAR)
        else:
            vol = None

        # Window XIRR
        xirr_dates: list[date] = []
        xirr_amounts: list[float] = []
        start_val = prev_pt.value if prev_pt else 0.0
        if start_val > _EPS:
            xirr_dates.append(period_start)
            xirr_amounts.append(-start_val)

        for t in trades:
            if period_start <= t.trade_date <= as_of and abs(t.amount) > _EPS:
                xirr_dates.append(t.trade_date)
                xirr_amounts.append(-t.amount)

        if end_pt.value > _EPS:
            xirr_dates.append(as_of)
            xirr_amounts.append(end_pt.value)

        p_xirr = compute_xirr(xirr_dates, xirr_amounts)

        # Window Benchmark XIRR & Alpha
        b_xirr: float | None = None
        alpha_val: float | None = None
        if (
            end_pt.benchmark_value is not None
            and end_pt.benchmark_value > _EPS
            and (start_val > _EPS or len(xirr_dates) > 1)
        ):
            b_dates: list[date] = []
            b_amounts: list[float] = []
            start_b_val = prev_pt.benchmark_value if (prev_pt and prev_pt.benchmark_value) else 0.0
            if start_b_val > _EPS:
                b_dates.append(period_start)
                b_amounts.append(-start_b_val)
            for t in trades:
                if period_start <= t.trade_date <= as_of and abs(t.amount) > _EPS:
                    b_dates.append(t.trade_date)
                    b_amounts.append(-t.amount)
            b_dates.append(as_of)
            b_amounts.append(end_pt.benchmark_value)
            b_xirr = compute_xirr(b_dates, b_amounts)
            if p_xirr is not None and b_xirr is not None:
                alpha_val = p_xirr - b_xirr

        results.append(
            PeriodPerformance(
                period=label,
                start_date=period_start,
                end_date=as_of,
                twr_pct=twr_pct,
                twr_annualized=twr_annualized,
                xirr=p_xirr,
                benchmark_xirr=b_xirr,
                alpha=alpha_val,
                max_drawdown=max_dd,
                volatility_annualized=vol,
                active_days=active_days,
            )
        )

    return results


def _scope_metadata(
    session: Session,
    user_id: UUID,
    *,
    scope_type: str,
    scope_id: int | None,
    as_of: date,
    book: PriceBook | None,
) -> tuple[list[str], datetime | None, int | None]:
    """Compute asset-class scope and price freshness for the active scope.

    Freshness counts only instruments valued from a market close or a manual valuation: the
    newest and the oldest ``as_of`` of ``book.latest``. A trade-priced instrument has no
    valuation date to be fresh or stale, so it is left out.
    """
    inst_rows = session.scalars(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.archived_at.is_(None),
        )
    ).all()
    if not inst_rows:
        return [], None, None
    inst_by_id = {inst.id: inst for inst in inst_rows}

    txn_stmt = select(
        InvestmentTransaction.instrument_id,
        InvestmentTransaction.transaction_type,
        InvestmentTransaction.units,
    ).where(InvestmentTransaction.user_id == user_id)
    if scope_type == "account" and scope_id is not None and scope_id > 0:
        txn_stmt = txn_stmt.where(InvestmentTransaction.account_id == scope_id)

    net_units: dict[int, float] = defaultdict(float)
    traded_ids: set[int] = set()
    for inst_id, ttype, units in session.execute(txn_stmt).all():
        if inst_id not in inst_by_id:
            continue
        traded_ids.add(inst_id)
        u = float(units)
        if ttype in ("buy", "sip", "switch_in", "bonus", "split"):
            net_units[inst_id] += u
        elif ttype in ("sell", "switch_out"):
            net_units[inst_id] -= u

    held_ids = {iid for iid, u in net_units.items() if u > _EPS}
    active_ids = held_ids if held_ids else traded_ids
    scoped_insts = [inst_by_id[iid] for iid in active_ids if iid in inst_by_id]

    asset_classes: list[str] = sorted({str(inst.asset_class) for inst in scoped_insts})
    as_ofs: list[date] = []
    if book is not None:
        for inst in scoped_insts:
            valuation = book.latest(inst.id)
            if valuation is not None and valuation.source in ("market", "manual"):
                as_ofs.append(valuation.as_of)
    newest = max(as_ofs) if as_ofs else None
    last_nav_updated_at = clock.as_valuation_stamp(newest) if newest else None
    nav_staleness_days = (as_of - min(as_ofs)).days if as_ofs else None
    return asset_classes, last_nav_updated_at, nav_staleness_days


def _load_book(
    session: Session, user_id: UUID, trades: Sequence[TradeItem], end_date: date
) -> PriceBook | None:
    """A PriceBook over the instruments these trades touch, archived ones included.

    ``None`` when there are no trades. The window opens at the earliest trade, or at ``end_date``
    when every trade is later than that.
    """
    if not trades:
        return None
    ids = {t.instrument_id for t in trades}
    instruments = session.scalars(
        select(Instrument).where(Instrument.user_id == user_id, Instrument.id.in_(ids))
    ).all()
    start = min(min(t.trade_date for t in trades), end_date)
    return PriceBook.load(
        session, user_id=user_id, instruments=instruments, start=start, end=end_date
    )


def get_or_compute_portfolio_timeseries(
    session: Session,
    user_id: UUID,
    *,
    scope_type: ScopeTypeStr = "all",
    scope_id: int | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    benchmark_key: str | None = "INDEX:NSEI",
    benchmark_id: int | None = None,
    benchmark_name: str | None = "Nifty 50",
) -> PortfolioTimeseriesResponse:
    """High-performance compute-on-read timeseries generator with in-memory epoch cache."""
    resolved_scope_id = scope_id or 0
    end_date = to_date or clock.today()
    epoch = _USER_TX_EPOCHS.get(user_id, 0)
    # Read before the compute below: a sync that commits meanwhile makes the next read miss.
    version = prices_version()
    cache_key = (
        user_id,
        scope_type,
        resolved_scope_id,
        end_date,
        benchmark_id,
        benchmark_key,
        version,
        epoch,
    )

    if cache_key in _TIMESERIES_CACHE:
        _, resp = _TIMESERIES_CACHE[cache_key]
        return _trim_from(resp, from_date)

    trades = load_user_trades(
        session,
        user_id,
        scope_type=scope_type,
        scope_id=resolved_scope_id,
    )

    book = _load_book(session, user_id, trades, end_date)

    report = calculate_portfolio_report(
        session,
        trades,
        book=book or _NoPrices(),
        end=end_date,
        benchmark_key=benchmark_key,
    )

    asset_classes, last_nav_updated_at, nav_staleness_days = _scope_metadata(
        session,
        user_id,
        scope_type=scope_type,
        scope_id=resolved_scope_id,
        as_of=end_date,
        book=book,
    )

    if not report.daily_series:
        resp = PortfolioTimeseriesResponse(
            scope=scope_type,
            account_id=scope_id,
            start_date=end_date,
            end_date=end_date,
            benchmark_id=benchmark_id,
            benchmark_name=benchmark_name,
            asset_classes=asset_classes,
            last_nav_updated_at=last_nav_updated_at,
            nav_staleness_days=nav_staleness_days,
            points=[],
            periods=[],
        )
        _cache_put(cache_key, resp)
        return resp

    # Convert report daily_series to API points
    all_points: list[PortfolioTimeseriesPoint] = []
    for p in report.daily_series:
        # twr_index_micros: base 100.0 * 10^4 = 1,000,000
        twr_micros = int(round(1_000_000 * (1.0 + p.cumulative_twr)))
        bench_paise = int(round(p.benchmark_value * 100)) if p.benchmark_value is not None else None
        all_points.append(
            PortfolioTimeseriesPoint(
                date=p.day,
                portfolio_value_paise=int(round(p.value * 100)),
                invested_capital_paise=int(round(p.net_invested * 100)),
                twr_index_micros=twr_micros,
                benchmark_value_paise=bench_paise,
                daily_return=p.daily_return,
                net_cashflow_paise=int(round(p.net_cashflow * 100)),
                is_invested=p.is_invested,
            )
        )

    periods = compute_period_performances(report.daily_series, trades, end_date)

    response = PortfolioTimeseriesResponse(
        scope=scope_type,
        account_id=scope_id,
        start_date=all_points[0].date if all_points else end_date,
        end_date=end_date,
        benchmark_id=benchmark_id,
        benchmark_name=benchmark_name,
        asset_classes=asset_classes,
        last_nav_updated_at=last_nav_updated_at,
        nav_staleness_days=nav_staleness_days,
        points=all_points,
        periods=periods,
    )

    # Cache the full series; ``from_date`` only trims what this caller gets back.
    _cache_put(cache_key, response)
    return _trim_from(response, from_date)
