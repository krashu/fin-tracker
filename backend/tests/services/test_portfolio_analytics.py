"""Unit tests for portfolio analytics engine (ADR-0021)."""

from __future__ import annotations

import math
import statistics
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    Base,
    FxRateQuote,
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    User,
)
from app.models.account import CurrencyStr
from app.models.investment_transaction import InvestmentTxnTypeStr
from app.services.market_pricing import (
    PriceBook,
    PricePoint,
    ensure_instrument,
    upsert_prices,
)
from app.services.portfolio_analytics_service import (
    TradeItem,
    calculate_portfolio_report,
    compute_xirr,
    load_user_trades,
)
from tests.price_fakes import StubValuer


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


TCS, INFY, AAPL = 1, 2, 3  # instrument ids the stub valuer and the trades agree on


def test_compute_xirr():
    # Buy 100 on 2025-01-01, sell 110 on 2026-01-01 -> ~10% XIRR
    d1 = date(2025, 1, 1)
    d2 = date(2026, 1, 1)
    r = compute_xirr([d1, d2], [-100.0, 110.0])
    assert r is not None
    assert r == pytest.approx(0.10, rel=1e-2)

    # All positive flows -> None
    assert compute_xirr([d1, d2], [10.0, 20.0]) is None

    # Empty -> None
    assert compute_xirr([], []) is None


def test_portfolio_valuation_and_twr(session: Session):
    d1 = date(2026, 1, 1)
    d2 = date(2026, 1, 2)
    d3 = date(2026, 1, 3)

    # 1 unit at 1000 on d1, 1100 on d2, 1210 on d3 (10% daily growth)
    book = StubValuer({TCS: {d1: 1000, d2: 1100, d3: 1210}})

    trades = [
        TradeItem(
            member="User1",
            instrument_id=TCS,
            trade_date=d1,
            units=10.0,
            amount=10_000.0,  # 10 units at 1000
        )
    ]

    report = calculate_portfolio_report(session, trades, book=book, end=d3, benchmark_key=None)

    assert report.start_date == d1
    assert report.end_date == d3
    assert report.current_value == pytest.approx(12_100.0)  # 10 * 1210
    assert report.net_invested == pytest.approx(10_000.0)
    assert report.total_gain == pytest.approx(2_100.0)

    # TWR: from 10,000 to 12,100 with no mid-period cash flows = 21%
    assert report.twr_cumulative == pytest.approx(0.21, rel=1e-3)
    assert report.max_drawdown == pytest.approx(0.0)  # monotonic increase
    assert len(report.daily_series) == 3


def test_portfolio_benchmark_replay(session: Session):
    bench = ensure_instrument(session, "INDEX:NSEI")

    d1 = date(2025, 1, 1)
    d2 = date(2026, 1, 1)

    book = StubValuer({TCS: {d1: 100, d2: 120}})  # +20%
    upsert_prices(session, bench.id, [PricePoint(d1, 1000_0000), PricePoint(d2, 1050_0000)])  # +5%
    session.commit()

    trades = [
        TradeItem(
            member="User1",
            instrument_id=TCS,
            trade_date=d1,
            units=10.0,
            amount=1000.0,
        )
    ]

    report = calculate_portfolio_report(
        session, trades, book=book, end=d2, benchmark_key="INDEX:NSEI"
    )

    assert report.current_value == pytest.approx(1200.0)
    assert report.benchmark_current_value == pytest.approx(1050.0)
    assert report.alpha is not None
    assert report.alpha > 0.0  # stock outperformed benchmark


def test_member_attribution(session: Session):
    d1 = date(2026, 1, 1)
    book = StubValuer({INFY: {d1: 100}})

    trades = [
        TradeItem(
            member="Alice",
            instrument_id=INFY,
            trade_date=d1,
            units=10.0,
            amount=1000.0,
        ),
        TradeItem(
            member="Bob",
            instrument_id=INFY,
            trade_date=d1,
            units=30.0,
            amount=3000.0,
        ),
    ]

    report = calculate_portfolio_report(session, trades, book=book, end=d1, benchmark_key=None)

    assert report.current_value == pytest.approx(4000.0)
    assert len(report.member_attributions) == 2

    alice = next(m for m in report.member_attributions if m.member == "Alice")
    bob = next(m for m in report.member_attributions if m.member == "Bob")

    assert alice.current_value == pytest.approx(1000.0)
    assert alice.weight == pytest.approx(0.25)

    assert bob.current_value == pytest.approx(3000.0)
    assert bob.weight == pytest.approx(0.75)


def _buy_rows(
    session: Session,
    *,
    symbol: str,
    exchange: str = "NSE",
    asset_class: str = "indian_equity",
    currency: CurrencyStr = "INR",
    rows: list[tuple[date, InvestmentTxnTypeStr, str, int, str]],
) -> tuple[uuid.UUID, Instrument]:
    """A user with one instrument and ``(day, type, units, amount_native_paise, fx)`` rows."""
    user_id = uuid.uuid4()
    session.add(User(id=user_id, email=f"t_{user_id.hex[:8]}@example.com", password_hash="x"))
    session.flush()
    acc = InvestmentAccount(
        user_id=user_id,
        name="Broker",
        account_type="demat",
        provider="zerodha",
        external_account_ref="A1",
        currency="INR",
    )
    inst = Instrument(
        user_id=user_id,
        symbol=symbol,
        name=symbol,
        asset_class=asset_class,
        currency=currency,
        exchange=exchange,
    )
    session.add_all([acc, inst])
    session.flush()
    for day, kind, units, amount_paise, fx in rows:
        session.add(
            InvestmentTransaction(
                user_id=user_id,
                account_id=acc.id,
                instrument_id=inst.id,
                date=day,
                transaction_type=kind,
                units=Decimal(units),
                price_per_unit_native=None,
                amount_native_paise=amount_paise,
                fees_native_paise=0,
                fx_rate_to_inr=Decimal(fx),
            )
        )
    session.commit()
    return user_id, inst


def _report_from_rows(
    session: Session, user_id: uuid.UUID, inst: Instrument, start: date, end: date
):
    book = PriceBook.load(session, user_id=user_id, instruments=[inst], start=start, end=end)
    trades = load_user_trades(session, user_id)
    return calculate_portfolio_report(session, trades, book=book, end=end, benchmark_key=None)


def test_bonus_day_keeps_the_trade_price_valuation_instead_of_zero(session: Session):
    """No market price at all: a 1:1 bonus (zero-cost units) must halve the per-unit trade
    price, so the position keeps its value. It used to be priced at 0 from the bonus day on."""
    d1, d2, d3 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    user_id, inst = _buy_rows(
        session,
        symbol="INFY",
        rows=[(d1, "buy", "10", 100_000, "1"), (d2, "bonus", "10", 0, "1")],
    )

    report = _report_from_rows(session, user_id, inst, d1, d3)

    values = {p.day: p.value for p in report.daily_series}
    assert values[d1] == pytest.approx(1_000.0)
    assert values[d2] == pytest.approx(1_000.0)  # 20 units x 50
    assert report.current_value == pytest.approx(1_000.0)


def test_bonus_and_buy_on_the_same_day_price_from_the_buy_only(session: Session):
    """A buy on a bonus day is at the post-bonus price, so it alone sets the trade price.
    Netting it with the zero-cost bonus units priced all 220 units at 100 / 120."""
    d1, d2, d3 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    user_id, inst = _buy_rows(
        session,
        symbol="INFY",
        rows=[
            (d1, "buy", "100", 100_000, "1"),
            (d2, "bonus", "100", 0, "1"),
            (d2, "buy", "20", 10_000, "1"),
        ],
    )

    report = _report_from_rows(session, user_id, inst, d1, d3)

    values = {p.day: p.value for p in report.daily_series}
    assert values[d2] == pytest.approx(1_100.0)  # 220 units x 5
    assert report.current_value == pytest.approx(1_100.0)


def test_usd_trade_price_is_not_converted_to_inr_twice(session: Session):
    """A USD instrument with no market prices falls back to the trade price in dollars, and the
    book converts it once, at the day's fx_rates rate. Converting it again overvalued it 84x."""
    d1, d2 = date(2026, 1, 1), date(2026, 1, 2)
    for day in (d1, d2):
        session.add(
            FxRateQuote(
                date=day, from_currency="USD", to_currency="INR", rate=Decimal("84"), source="t"
            )
        )
    # 10 shares at $100 and 84 INR/USD: $1,000 paid, which is 84,000 INR.
    user_id, inst = _buy_rows(
        session,
        symbol="AAPL",
        exchange="NASDAQ",
        asset_class="us_equity",
        currency="USD",
        rows=[(d1, "buy", "10", 100_000, "84")],
    )

    report = _report_from_rows(session, user_id, inst, d1, d2)

    assert report.current_value == pytest.approx(84_000.0)


def test_an_unpriced_instrument_counts_as_zero_and_is_noted_once(session: Session):
    d1, d2 = date(2026, 1, 1), date(2026, 1, 2)
    trades = [
        TradeItem(member="U", instrument_id=TCS, trade_date=d1, units=10.0, amount=1_000.0),
        TradeItem(member="U", instrument_id=INFY, trade_date=d1, units=1.0, amount=500.0),
    ]
    book = StubValuer({TCS: {d1: 100}})  # nothing for INFY

    report = calculate_portfolio_report(session, trades, book=book, end=d2, benchmark_key=None)

    assert report.current_value == pytest.approx(1_000.0)
    assert [n for n in report.notes if "no price available" in n] == [
        f"instrument {INFY}: no price available"
    ]


def test_report_volatility_annualises_calendar_day_returns_by_365(session: Session):
    start = date(2026, 6, 1)
    days = [start + timedelta(days=i) for i in range(8)]
    book = StubValuer({TCS: {d: (100 if i % 2 == 0 else 101) for i, d in enumerate(days)}})
    trades = [
        TradeItem(member="U", instrument_id=TCS, trade_date=start, units=10.0, amount=1_000.0)
    ]

    report = calculate_portfolio_report(
        session, trades, book=book, end=days[-1], benchmark_key=None
    )

    returns = [p.daily_return for p in report.daily_series]
    assert report.volatility_annualized == pytest.approx(statistics.stdev(returns) * math.sqrt(365))


def test_same_named_investment_accounts_stay_separate_members(session: Session):
    """Account names aren't unique per user; grouping by name merged two accounts into one
    member in the attribution table."""
    user_id = uuid.uuid4()
    ids = []
    for ref in ("a", "b"):
        acc = InvestmentAccount(
            user_id=user_id,
            name="Zerodha",
            account_type="demat",
            provider="zerodha",
            external_account_ref=ref,
            currency="INR",
        )
        session.add(acc)
        session.flush()
        ids.append(acc.id)
    inst = Instrument(
        user_id=user_id,
        symbol="INFY",
        name="Infosys",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
    )
    session.add(inst)
    session.flush()
    for acc_id in ids:
        session.add(
            InvestmentTransaction(
                user_id=user_id,
                account_id=acc_id,
                instrument_id=inst.id,
                date=date(2026, 1, 1),
                transaction_type="buy",
                units=Decimal("10"),
                price_per_unit_native=Decimal("100"),
                amount_native_paise=100_000,
                fees_native_paise=0,
                fx_rate_to_inr=Decimal("1"),
            )
        )
    session.commit()

    trades = load_user_trades(session, user_id)

    assert len({t.member for t in trades}) == 2
