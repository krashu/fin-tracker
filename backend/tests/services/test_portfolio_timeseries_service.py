"""Tests for portfolio timeseries service & financial math engine (Milestone 2 Phase 4)."""

from __future__ import annotations

import math
import statistics
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    Base,
    FxRateQuote,
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    User,
)
from app.services import portfolio_analytics_service as pas
from app.services.market_pricing import (
    PricePoint,
    ensure_instrument,
    upsert_prices,
)
from app.services.market_pricing.version import bump_prices_version
from app.services.portfolio_analytics_service import (
    DailyValuationPoint,
    TradeItem,
    calculate_portfolio_report,
    compute_period_performances,
    get_or_compute_portfolio_timeseries,
    invalidate_portfolio_cache,
)
from tests.price_fakes import StubValuer

STOCK = 1  # the instrument id the stub valuer and the trades agree on


@pytest.fixture
def mem_engine():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(mem_engine):
    return sessionmaker(bind=mem_engine)


@pytest.fixture
def session(sessions):
    with sessions() as s:
        yield s


def test_asymmetric_bod_inflow_prevents_denominator_blowup(session: Session):
    """Large buy on tiny balance ($V_{d-1}=1k, CF_{net}=10L$) must scale
    against deployed capital.
    """
    d0 = date(2026, 1, 1)
    d1 = date(2026, 1, 2)

    # Day 0: 1 unit at 1000
    # Day 1: Price dips to 985 (-1.5%)
    book = StubValuer({STOCK: {d0: 1000, d1: 985}})

    trades = [
        # Day 0: 1 share at 1000
        TradeItem(
            member="Self",
            instrument_id=STOCK,
            trade_date=d0,
            units=1.0,
            amount=1000.0,
        ),
        # Day 1: Large buy of 1000 shares at 1000 each = 10,00,000 INR
        TradeItem(
            member="Self",
            instrument_id=STOCK,
            trade_date=d1,
            units=1000.0,
            amount=1_000_000.0,
        ),
    ]

    report = calculate_portfolio_report(session, trades, book=book, end=d1, benchmark_key=None)

    assert len(report.daily_series) == 2
    d1_pt = report.daily_series[1]

    # Day 1 close: 1001 shares * 985 = 985,985
    # Capital deployed: V_{d-1} (1000) + CF_net (1,000,000) = 1,001,000
    # Loss: 985,985 - 1000 - 1,000,000 = -15,015
    # Daily return: -15,015 / 1,001,000 ≈ -1.5% (-0.015)
    # NOT -1,500% (-15.0) which would have inverted 1 + R_d!
    assert d1_pt.daily_return == pytest.approx(-0.015, abs=1e-3)
    assert 1.0 + d1_pt.daily_return > 0.0
    assert d1_pt.cumulative_twr == pytest.approx(-0.015, abs=1e-3)


def test_liquidation_gap_and_reentry(session: Session):
    """TWR index freezes during complete liquidation and resumes compounding on re-entry."""
    d1 = date(2026, 1, 1)
    d2 = date(2026, 1, 2)
    d3 = date(2026, 1, 3)
    d4 = date(2026, 1, 4)
    d5 = date(2026, 1, 5)

    # Prices:
    # d1: 100, d2: 120 (+20% gain, then sold 100%)
    # d3: 130 (dormant, 0 units held)
    # d4: 100 (re-enter with 10 units at 100)
    # d5: 110 (+10% gain on re-entry lot)
    book = StubValuer({STOCK: {d1: 100, d2: 120, d3: 130, d4: 100, d5: 110}})

    trades = [
        # d1: Buy 10 units at 100 = 1000
        TradeItem(member="Self", instrument_id=STOCK, trade_date=d1, units=10.0, amount=1000.0),
        # d2: Sell all 10 units at 120 = 1200
        TradeItem(member="Self", instrument_id=STOCK, trade_date=d2, units=-10.0, amount=-1200.0),
        # d4: Re-enter, buy 10 units at 100 = 1000
        TradeItem(member="Self", instrument_id=STOCK, trade_date=d4, units=10.0, amount=1000.0),
    ]

    report = calculate_portfolio_report(session, trades, book=book, end=d5, benchmark_key=None)
    series = {p.day: p for p in report.daily_series}

    # d1: Day 1 inception, return = 0
    assert series[d1].daily_return == pytest.approx(0.0)
    assert series[d1].cumulative_twr == pytest.approx(0.0)

    # d2: Sold at 120 (+20%)
    assert series[d2].daily_return == pytest.approx(0.20, abs=1e-3)
    assert series[d2].cumulative_twr == pytest.approx(0.20, abs=1e-3)
    assert series[d2].value == pytest.approx(0.0)

    # d3: Dormant day, value = 0, return = 0, TWR frozen at 20%
    assert series[d3].value == pytest.approx(0.0)
    assert series[d3].daily_return == pytest.approx(0.0)
    assert series[d3].cumulative_twr == pytest.approx(0.20, abs=1e-3)
    assert series[d3].is_invested is False

    # d4: Re-entry day, buys at close price 100, return = 0, TWR stays frozen at 20%
    assert series[d4].value == pytest.approx(1000.0)
    assert series[d4].daily_return == pytest.approx(0.0)
    assert series[d4].cumulative_twr == pytest.approx(0.20, abs=1e-3)
    assert series[d4].is_invested is True

    # d5: Grows from 100 to 110 (+10%)
    # Total cumulative TWR should compound: (1 + 0.20) * (1 + 0.10) - 1 = 1.32 - 1 = 32%
    assert series[d5].daily_return == pytest.approx(0.10, abs=1e-3)
    assert series[d5].cumulative_twr == pytest.approx(0.32, abs=1e-3)


def test_benchmark_leg_values_mpme_from_stored_closes(session: Session):
    """A benchmark with stored closes values the mPME leg from them, and days before its first
    close carry that close backwards, so a portfolio that starts earlier still replays."""
    bench = ensure_instrument(session, "AMFI:120716")
    d1 = date(2026, 1, 1)
    d3 = date(2026, 1, 3)
    d5 = date(2026, 1, 5)
    d6 = date(2026, 1, 6)

    # The benchmark's first stored close is d3; the portfolio starts on d1.
    upsert_prices(session, bench.id, [PricePoint(d3, 100_0000), PricePoint(d6, 150_0000)])
    session.commit()

    book = StubValuer({STOCK: {d: 100 for d in (d1, d3, d5, d6)}})
    trades = [
        TradeItem(member="Self", instrument_id=STOCK, trade_date=d1, units=10.0, amount=1_000.0),
    ]

    report = calculate_portfolio_report(
        session, trades, book=book, end=d6, benchmark_key="AMFI:120716"
    )
    series = {p.day: p for p in report.daily_series}

    # d1 and d2 precede the first close: priced at it (100), so 1000 buys 10 units.
    assert series[d1].benchmark_value == pytest.approx(1_000.0)
    assert series[date(2026, 1, 2)].benchmark_value == pytest.approx(1_000.0)
    assert series[d3].benchmark_value == pytest.approx(1_000.0)
    # d5 carries the d3 close forward; d6 is the second close (150).
    assert series[d5].benchmark_value == pytest.approx(1_000.0)
    assert series[d6].benchmark_value == pytest.approx(1_500.0)
    assert not any("no market prices" in n for n in report.notes)


def test_benchmark_leg_without_closes_notes_and_has_no_value(session: Session):
    d1 = date(2026, 1, 1)
    book = StubValuer({STOCK: {d1: 100}})
    trades = [
        TradeItem(member="Self", instrument_id=STOCK, trade_date=d1, units=10.0, amount=1_000.0),
    ]

    report = calculate_portfolio_report(
        session, trades, book=book, end=d1, benchmark_key="AMFI:120716"
    )

    assert "AMFI:120716: no market prices cached" in report.notes
    assert report.daily_series[0].benchmark_value == 0.0


def test_cambridge_mpme_benchmark_replay_guarantees_non_negative(session: Session):
    """Cambridge Associates mPME proportional liquidation maintains non-negative benchmark units."""
    bench = ensure_instrument(session, "INDEX:NSEI")

    d1 = date(2026, 1, 1)
    d2 = date(2026, 1, 2)
    d3 = date(2026, 1, 3)

    # Stock grows 5x (100 -> 500), Benchmark grows 1.5x (1000 -> 1500)
    book = StubValuer({STOCK: {d1: 100, d2: 500, d3: 500}})
    upsert_prices(
        session,
        bench.id,
        [PricePoint(d1, 1000_0000), PricePoint(d2, 1500_0000), PricePoint(d3, 1500_0000)],
    )
    session.commit()

    trades = [
        # d1: Invest 10L (10,000 shares at 100)
        TradeItem(
            member="Self",
            instrument_id=STOCK,
            trade_date=d1,
            units=10_000.0,
            amount=1_000_000.0,
        ),
        # d2: Portfolio value is now 50L. Withdraw 25L in profits (sell 5,000 shares at 500)
        # In Long-Nickels, withdrawing 25L from 15L benchmark shorts it by -10L.
        # Under Cambridge mPME, withdrawing 50% of portfolio sells 50% of benchmark units.
        TradeItem(
            member="Self",
            instrument_id=STOCK,
            trade_date=d2,
            units=-5_000.0,
            amount=-2_500_000.0,
        ),
    ]

    report = calculate_portfolio_report(
        session, trades, book=book, end=d3, benchmark_key="INDEX:NSEI"
    )
    series = {p.day: p for p in report.daily_series}

    # d2 benchmark value must be positive
    assert series[d2].benchmark_value is not None
    assert series[d2].benchmark_value > 0.0

    # Benchmark initial units = 10L / 1000 = 1000 units.
    # At d2: benchmark before withdrawal = 1000 * 1500 = 15L.
    # Withdrawal of 25L out of 50L portfolio = 50% withdrawal fraction.
    # mPME sells 50% of benchmark units -> 500 units left.
    # 500 units * 1500 = 7.5L benchmark value!
    assert series[d2].benchmark_value == pytest.approx(750_000.0, rel=1e-3)
    assert series[d3].benchmark_value == pytest.approx(750_000.0, rel=1e-3)


def test_portfolio_timeseries_get_and_cache(session: Session):
    """Test get_or_compute_portfolio_timeseries with user DB rows, cache, and invalidation."""
    u_id = uuid.uuid4()
    user = User(id=u_id, email=f"test_{u_id.hex[:8]}@example.com", password_hash="dummy")
    session.add(user)
    session.flush()

    acc = InvestmentAccount(
        user_id=u_id,
        name="Zerodha Demat",
        account_type="demat",
        provider="zerodha",
        external_account_ref="DEMAT123",
        currency="INR",
    )
    session.add(acc)
    session.flush()

    inst = Instrument(
        user_id=u_id,
        symbol="HDFCBANK",
        name="HDFC Bank Ltd",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
    )
    session.add(inst)
    session.flush()

    market_inst = ensure_instrument(session, "NSE:HDFCBANK")
    d1 = date(2026, 1, 1)
    d2 = date(2026, 1, 2)
    upsert_prices(
        session,
        market_inst.id,
        [PricePoint(d1, 1500_0000), PricePoint(d2, 1650_0000)],
    )
    session.commit()

    txn = InvestmentTransaction(
        user_id=u_id,
        account_id=acc.id,
        instrument_id=inst.id,
        date=d1,
        transaction_type="buy",
        units=Decimal("10"),
        price_per_unit_native=Decimal("1500"),
        amount_native_paise=1500000,
        fees_native_paise=0,
        fx_rate_to_inr=Decimal("1.0"),
    )
    session.add(txn)
    session.commit()

    # First fetch: computes and caches
    invalidate_portfolio_cache(u_id)
    resp = get_or_compute_portfolio_timeseries(
        session,
        user_id=u_id,
        scope_type="all",
        to_date=d2,
        benchmark_key=None,
    )

    assert resp.scope == "all"
    assert len(resp.points) == 2
    assert resp.points[0].portfolio_value_paise == 1500000
    assert resp.points[1].portfolio_value_paise == 1650000
    # twr index at d1 is 100.0 (1,000,000 micros), at d2 is +10% -> 110.0 (1,100,000 micros)
    assert resp.points[0].twr_index_micros == 1_000_000
    assert resp.points[1].twr_index_micros == 1_100_000


def test_fytd_period_boundaries_indian_fiscal_year():
    """FYTD starts April 1 of the current Indian financial year (e.g. Nov 2026 -> 2026-04-01)."""
    d_pre = date(2026, 3, 31)
    d_apr1 = date(2026, 4, 1)
    d_nov = date(2026, 11, 29)

    points = [
        DailyValuationPoint(
            day=d_pre,
            value=100_000.0,
            net_invested=100_000.0,
            gain=0.0,
            daily_return=0.0,
            cumulative_twr=0.10,  # 1.10 index before FY start
        ),
        DailyValuationPoint(
            day=d_apr1,
            value=105_000.0,
            net_invested=100_000.0,
            gain=5_000.0,
            daily_return=0.05,
            cumulative_twr=0.155,
        ),
        DailyValuationPoint(
            day=d_nov,
            value=121_000.0,
            net_invested=100_000.0,
            gain=21_000.0,
            daily_return=0.10,
            cumulative_twr=0.21,  # 1.21 / 1.10 - 1 = +10.0% in FYTD
        ),
    ]

    periods = compute_period_performances(points, [], d_nov)
    fytd = next((p for p in periods if p.period == "FYTD"), None)
    assert fytd is not None
    assert fytd.start_date == date(2026, 4, 1)
    assert fytd.end_date == d_nov
    assert fytd.twr_pct == pytest.approx(0.10, abs=1e-4)

    # Jan-Mar falls into FY starting previous year (e.g. Feb 2026 -> 2025-04-01)
    d_feb = date(2026, 2, 15)
    feb_points = [
        DailyValuationPoint(
            day=date(2025, 3, 31),
            value=100_000.0,
            net_invested=100_000.0,
            gain=0.0,
            daily_return=0.0,
            cumulative_twr=0.0,
        ),
        DailyValuationPoint(
            day=date(2025, 4, 1),
            value=102_000.0,
            net_invested=100_000.0,
            gain=2_000.0,
            daily_return=0.02,
            cumulative_twr=0.02,
        ),
        DailyValuationPoint(
            day=d_feb,
            value=112_000.0,
            net_invested=100_000.0,
            gain=12_000.0,
            daily_return=0.05,
            cumulative_twr=0.12,
        ),
    ]
    feb_periods = compute_period_performances(feb_points, [], d_feb)
    feb_fytd = next((p for p in feb_periods if p.period == "FYTD"), None)
    assert feb_fytd is not None
    assert feb_fytd.start_date == date(2025, 4, 1)
    assert feb_fytd.twr_pct == pytest.approx(0.12, abs=1e-4)


def test_period_volatility_annualises_calendar_day_returns_by_365():
    """The series has one point per calendar day (weekends carry the last price), so its daily
    returns annualise by sqrt(365). sqrt(252) understated the figure by about 17%."""
    start = date(2026, 6, 1)
    returns = [0.0, 0.01, -0.01, 0.01, -0.01, 0.01, -0.01, 0.01]
    points = [
        DailyValuationPoint(
            day=start + timedelta(days=i),
            value=100_000.0,
            net_invested=100_000.0,
            gain=0.0,
            daily_return=r,
            cumulative_twr=0.0,
        )
        for i, r in enumerate(returns)
    ]

    periods = compute_period_performances(points, [], points[-1].day)

    whole = next(p for p in periods if p.period == "all")
    assert whole.volatility_annualized == pytest.approx(statistics.stdev(returns) * math.sqrt(365))


def _seed_position(session: Session) -> uuid.UUID:
    """A user with 10 units bought on 2026-01-01 and prices for the next two days."""
    u_id = uuid.uuid4()
    session.add(User(id=u_id, email=f"t_{u_id.hex[:8]}@example.com", password_hash="x"))
    session.flush()
    acc = InvestmentAccount(
        user_id=u_id,
        name="Zerodha",
        account_type="demat",
        provider="zerodha",
        external_account_ref="D1",
        currency="INR",
    )
    inst = Instrument(
        user_id=u_id,
        symbol="HDFCBANK",
        name="HDFC Bank",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
    )
    session.add_all([acc, inst])
    session.flush()
    market = ensure_instrument(session, "NSE:HDFCBANK")
    upsert_prices(
        session,
        market.id,
        [PricePoint(date(2026, 1, d), 1500_0000 + d * 10_0000) for d in (1, 2, 3)],
    )
    session.add(
        InvestmentTransaction(
            user_id=u_id,
            account_id=acc.id,
            instrument_id=inst.id,
            date=date(2026, 1, 1),
            transaction_type="buy",
            units=Decimal("10"),
            price_per_unit_native=Decimal("1500"),
            amount_native_paise=1_500_000,
            fees_native_paise=0,
            fx_rate_to_inr=Decimal("1"),
        )
    )
    session.commit()
    invalidate_portfolio_cache(u_id)
    return u_id


def test_from_date_slices_the_cached_response_instead_of_keying_it(session: Session):
    """``from_date`` only trims the response, so it must not mint its own cache entry."""
    u_id = _seed_position(session)
    d3 = date(2026, 1, 3)

    full = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d3, benchmark_key=None
    )
    trimmed = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, from_date=date(2026, 1, 3), to_date=d3, benchmark_key=None
    )

    assert len(full.points) == 3
    assert [p.date for p in trimmed.points] == [d3]
    assert len(full.points) == 3  # the cached full response was not mutated by the trim
    assert len([k for k in pas._TIMESERIES_CACHE if k[0] == u_id]) == 1


def test_timeseries_cache_is_bounded(session: Session, monkeypatch: pytest.MonkeyPatch):
    u_id = _seed_position(session)
    monkeypatch.setattr(pas, "_TIMESERIES_CACHE_MAX", 2)

    for day in (1, 2, 3):
        get_or_compute_portfolio_timeseries(
            session, user_id=u_id, to_date=date(2026, 1, day), benchmark_key=None
        )

    assert len(pas._TIMESERIES_CACHE) <= 2


def _seed_user_with_buy(
    session: Session,
    *,
    instrument: dict,
    buy_day: date,
    units: str,
    amount_native_paise: int,
    fx: str = "1",
) -> tuple[uuid.UUID, Instrument]:
    """A user with one instrument (``instrument`` kwargs) and one buy on ``buy_day``."""
    u_id = uuid.uuid4()
    session.add(User(id=u_id, email=f"t_{u_id.hex[:8]}@example.com", password_hash="x"))
    session.flush()
    acc = InvestmentAccount(
        user_id=u_id,
        name="Broker",
        account_type="demat",
        provider="zerodha",
        external_account_ref="B1",
        currency="INR",
    )
    inst = Instrument(user_id=u_id, name=instrument["symbol"], **instrument)
    session.add_all([acc, inst])
    session.flush()
    session.add(
        InvestmentTransaction(
            user_id=u_id,
            account_id=acc.id,
            instrument_id=inst.id,
            date=buy_day,
            transaction_type="buy",
            units=Decimal(units),
            price_per_unit_native=None,
            amount_native_paise=amount_native_paise,
            fees_native_paise=0,
            fx_rate_to_inr=Decimal(fx),
        )
    )
    session.commit()
    invalidate_portfolio_cache(u_id)
    return u_id, inst


def test_cache_misses_on_new_prices(session: Session):
    """A sync that stores a new close bumps the prices version, so the next read computes again
    instead of serving the series built from the old close (ADR-0022 rule 16)."""
    u_id = _seed_position(session)
    d3 = date(2026, 1, 3)
    market = ensure_instrument(session, "NSE:HDFCBANK")

    first = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d3, benchmark_key=None
    )
    assert first.points[-1].portfolio_value_paise == 10 * 1530_00

    upsert_prices(session, market.id, [PricePoint(d3, 1600_0000)])
    session.commit()
    unchanged = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d3, benchmark_key=None
    )
    assert unchanged.points[-1].portfolio_value_paise == 10 * 1530_00  # same version: a hit

    bump_prices_version()
    refreshed = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d3, benchmark_key=None
    )
    assert refreshed.points[-1].portfolio_value_paise == 10 * 1600_00


def test_twr_moves_with_market_prices(session: Session):
    """A market-mode fund with one buy and rising stored closes has a TWR index above 1 on its
    last point. The price-key map used to read nothing for it, so the index stayed at 1."""
    d1, d2, d3 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    u_id, _ = _seed_user_with_buy(
        session,
        instrument={
            "symbol": "INF879O01027",
            "asset_class": "indian_mf",
            "currency": "INR",
            "exchange": "MFCentral",
        },
        buy_day=d1,
        units="100",
        amount_native_paise=1_000_000,  # 100 units at 100.00
    )
    fund = ensure_instrument(session, "INF879O01027")
    upsert_prices(
        session,
        fund.id,
        [PricePoint(d1, 100_0000), PricePoint(d2, 105_0000), PricePoint(d3, 110_0000)],
    )
    session.commit()

    resp = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d3, benchmark_key=None
    )

    assert [p.twr_index_micros for p in resp.points] == [1_000_000, 1_050_000, 1_100_000]
    assert resp.points[-1].portfolio_value_paise == 1_100_000


def test_usd_position_uses_fx_rates_not_84(session: Session):
    """A USD position with stored closes is worth units x close x that day's fx_rates rate,
    not the old 84.0 fallback."""
    d1, d2 = date(2026, 1, 1), date(2026, 1, 2)
    for day, rate in ((d1, "90"), (d2, "92")):
        session.add(
            FxRateQuote(
                date=day, from_currency="USD", to_currency="INR", rate=Decimal(rate), source="t"
            )
        )
    u_id, _ = _seed_user_with_buy(
        session,
        instrument={
            "symbol": "AAPL",
            "asset_class": "us_equity",
            "currency": "USD",
            "exchange": "NASDAQ",
        },
        buy_day=d1,
        units="10",
        amount_native_paise=100_000,  # 10 shares at $100
        fx="90",
    )
    aapl = ensure_instrument(session, "NASDAQ:AAPL")
    upsert_prices(session, aapl.id, [PricePoint(d1, 100_0000), PricePoint(d2, 110_0000)])
    session.commit()

    resp = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d2, benchmark_key=None
    )

    # d1: 10 x $100 x 90; d2: 10 x $110 x 92 (INR paise)
    assert [p.portfolio_value_paise for p in resp.points] == [
        10 * 100 * 90 * 100,
        10 * 110 * 92 * 100,
    ]


def test_freshness_counts_market_and_manual_values_only(session: Session):
    """last_nav_updated_at and nav_staleness_days come from the book's valuation dates of held
    instruments priced from a market close or a manual valuation, not from trade-priced ones."""
    d1, d3 = date(2026, 1, 1), date(2026, 1, 3)
    u_id = _seed_position(session)  # HDFCBANK: closes through Jan 3, so market, as of Jan 3
    # A second holding with no close and no manual valuation is priced at its trade price.
    session.add(
        Instrument(
            user_id=u_id,
            symbol="ZZZ",
            name="Zzz",
            asset_class="indian_equity",
            currency="INR",
            exchange="NSE",
        )
    )
    session.flush()
    acc = session.scalars(select(InvestmentAccount).where(InvestmentAccount.user_id == u_id)).one()
    zzz = session.scalars(select(Instrument).where(Instrument.symbol == "ZZZ")).one()
    session.add(
        InvestmentTransaction(
            user_id=u_id,
            account_id=acc.id,
            instrument_id=zzz.id,
            date=d1,
            transaction_type="buy",
            units=Decimal("1"),
            price_per_unit_native=None,
            amount_native_paise=50_000,
            fees_native_paise=0,
            fx_rate_to_inr=Decimal("1"),
        )
    )
    session.commit()
    invalidate_portfolio_cache(u_id)

    resp = get_or_compute_portfolio_timeseries(
        session, user_id=u_id, to_date=d3 + timedelta(days=4), benchmark_key=None
    )

    assert resp.last_nav_updated_at == datetime(2026, 1, 3)
    assert resp.nav_staleness_days == 4
