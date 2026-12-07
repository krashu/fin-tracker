"""Unit tests for Net Worth & Cashflow Waterfall engine (PRD §F8 View 4 & Wealth Analytics)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.core import clock
from app.models import (
    Account,
    Category,
    FxRateQuote,
    Instrument,
    InvestmentTransaction,
    PeerContact,
    PeerEntry,
    Transaction,
    User,
)
from app.services.category_service import (
    get_or_create_investment_transfer_category,
)
from app.services.investment_account_service import get_or_create_default_investment_account
from app.services.market_pricing import PricePoint, ensure_instrument, upsert_prices
from app.services.net_worth_service import (
    _compute_investment_forward_sweep,
    compute_cashflow_waterfall,
    compute_net_worth_summary,
    compute_net_worth_timeline,
)
from app.services.portfolio_analytics_service import get_or_compute_portfolio_timeseries


def _make_account(
    session: Session,
    user: User,
    *,
    name: str = "HDFC Bank",
    account_type: str = "bank",
    opening_balance_paise: int = 0,
) -> Account:
    acct = Account(
        user_id=user.id,
        name=name,
        type=account_type,
        opening_balance_paise=opening_balance_paise,
    )
    session.add(acct)
    session.flush()
    return acct


def _make_txn(
    session: Session,
    user: User,
    account: Account,
    *,
    txn_date: date,
    amount_paise: int,
    txn_type: str = "spend",
    category_id: int | None = None,
    confirmed: bool = True,
) -> Transaction:
    txn = Transaction(
        user_id=user.id,
        account_id=account.id,
        date=txn_date,
        amount_paise=amount_paise,
        transaction_type=txn_type,
        category_id=category_id,
        merchant_raw="Merchant",
        merchant_normalized="merchant",
        fingerprint=uuid.uuid4().hex,
        source="manual",
        confirmed_at=clock.naive_utcnow() if confirmed else None,
    )
    session.add(txn)
    session.flush()
    return txn


def _make_peer_entry(
    session: Session,
    user: User,
    contact: PeerContact,
    *,
    entry_date: date,
    amount_paise: int,
    direction: str,
) -> PeerEntry:
    entry = PeerEntry(
        user_id=user.id,
        contact_id=contact.id,
        date=entry_date,
        amount_paise=amount_paise,
        direction=direction,
    )
    session.add(entry)
    session.flush()
    return entry


def test_empty_user_net_worth_summary(session: Session, user: User) -> None:
    today = date(2026, 6, 1)
    summary = compute_net_worth_summary(session, user_id=user.id, as_of=today)
    assert summary.as_of == today
    assert summary.net_worth_paise == 0
    assert summary.assets_paise == 0
    assert summary.liabilities_paise == 0
    assert summary.delta_30d_paise == 0
    assert summary.delta_30d_pct is None
    assert summary.delta_1y_paise == 0
    assert summary.delta_1y_pct is None
    assert summary.breakdown.bank_cash_paise == 0
    assert summary.breakdown.indian_equity_paise == 0
    assert summary.breakdown.peer_receivables_paise == 0
    assert summary.breakdown.peer_payables_paise == 0


def test_bank_overdraft_correctly_reduces_net_worth(session: Session, user: User) -> None:
    """Overdraft on bank/cash account legitimately reduces net worth and surfaces as liability."""
    today = date(2026, 6, 1)
    acct = _make_account(
        session, user, name="SBI Overdraft", account_type="bank", opening_balance_paise=100_000
    )
    # Spend ₹1500 (150,000 paise) so balance becomes -₹500 (-50,000 paise)
    _make_txn(session, user, acct, txn_date=date(2026, 5, 15), amount_paise=-150_000)

    summary = compute_net_worth_summary(session, user_id=user.id, as_of=today)
    assert summary.net_worth_paise == -50_000
    assert summary.assets_paise == 0
    assert summary.liabilities_paise == 50_000
    assert summary.breakdown.bank_cash_paise == -50_000

    timeline = compute_net_worth_timeline(session, user_id=user.id, range_str="1M", as_of=today)
    last_pt = timeline.points[-1]
    assert last_pt.net_worth_paise == -50_000
    assert last_pt.assets_paise == 0
    assert last_pt.liabilities_paise == 50_000
    assert last_pt.bank_cash_paise == -50_000


def test_credit_card_spending_does_not_reduce_net_worth_as_liability(
    session: Session, user: User
) -> None:
    """Credit cards are spend channels, not liabilities; strictly excluded from net worth."""
    today = date(2026, 6, 1)
    _make_account(
        session, user, name="HDFC Savings", account_type="bank", opening_balance_paise=200_000
    )
    card = _make_account(
        session, user, name="Amazon ICICI", account_type="credit_card", opening_balance_paise=0
    )

    # Card spend ₹500
    _make_txn(session, user, card, txn_date=date(2026, 5, 20), amount_paise=-50_000)

    summary = compute_net_worth_summary(session, user_id=user.id, as_of=today)
    # Bank cash remains ₹2000, card spend does NOT reduce net worth or add liability
    assert summary.net_worth_paise == 200_000
    assert summary.assets_paise == 200_000
    assert summary.liabilities_paise == 0
    assert summary.breakdown.bank_cash_paise == 200_000


def test_peer_debt_net_receivables_and_payables(session: Session, user: User) -> None:
    """Net receivables add to assets; net payables count as liabilities (ADR-0017)."""
    today = date(2026, 6, 1)
    _make_account(session, user, name="HDFC", account_type="bank", opening_balance_paise=500_000)

    contact_alice = PeerContact(user_id=user.id, name="Alice")
    contact_bob = PeerContact(user_id=user.id, name="Bob")
    session.add_all([contact_alice, contact_bob])
    session.flush()

    # User gave Alice ₹1,000 (100,000 paise) -> Alice owes user (Receivable)
    _make_peer_entry(
        session,
        user,
        contact_alice,
        entry_date=date(2026, 5, 10),
        amount_paise=100_000,
        direction="you_gave",
    )

    # Bob gave user ₹400 (40,000 paise) -> User owes Bob (Payable)
    _make_peer_entry(
        session,
        user,
        contact_bob,
        entry_date=date(2026, 5, 12),
        amount_paise=40_000,
        direction="you_got",
    )

    summary = compute_net_worth_summary(session, user_id=user.id, as_of=today)
    # Bank = ₹5000, Receivables = ₹1000, Payables = ₹400
    # Assets = 5000 + 1000 = ₹6000 (600,000 paise)
    # Liabilities = ₹400 (40,000 paise)
    # Net Worth = 600,000 - 40,000 = 560,000 paise
    assert summary.breakdown.peer_receivables_paise == 100_000
    assert summary.breakdown.peer_payables_paise == 40_000
    assert summary.assets_paise == 600_000
    assert summary.liabilities_paise == 40_000
    assert summary.net_worth_paise == 560_000


def _hold(
    session: Session,
    user: User,
    *,
    symbol: str,
    asset_class: str,
    exchange: str,
    currency: str,
    buy_day: date,
    units: str,
    amount_native_paise: int,
    fx: str = "1",
    closes: dict[date, int] | None = None,
) -> Instrument:
    """One instrument with a buy and, optionally, stored closes (micros) under its price key."""
    acct = get_or_create_default_investment_account(session, user_id=user.id)
    inst = Instrument(
        user_id=user.id,
        symbol=symbol,
        name=symbol,
        asset_class=asset_class,
        currency=currency,
        exchange=exchange,
    )
    session.add(inst)
    session.flush()
    session.add(
        InvestmentTransaction(
            user_id=user.id,
            account_id=acct.id,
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
    if closes:
        market = ensure_instrument(session, f"{exchange}:{symbol}")
        upsert_prices(session, market.id, [PricePoint(d, m) for d, m in closes.items()])
    session.flush()
    return inst


def test_net_worth_today_equals_portfolio_last_point(session: Session, user: User) -> None:
    """ADR-0022 rule 7: the investments in today's net worth and the last point of the portfolio
    series agree to 1 paisa for each position, here for a share and a USD position."""
    today = date(2026, 6, 1)
    buy = date(2026, 5, 28)
    for day, rate in ((buy, "83.5"), (today, "84.25")):
        session.add(
            FxRateQuote(
                date=day, from_currency="USD", to_currency="INR", rate=Decimal(rate), source="t"
            )
        )
    _hold(
        session,
        user,
        symbol="INFY",
        asset_class="indian_equity",
        exchange="NSE",
        currency="INR",
        buy_day=buy,
        units="7",
        amount_native_paise=70_000,
        closes={buy: 100_0000, today: 1234_5678},
    )
    _hold(
        session,
        user,
        symbol="AAPL",
        asset_class="us_equity",
        exchange="NASDAQ",
        currency="USD",
        buy_day=buy,
        units="3",
        amount_native_paise=60_000,
        fx="83.5",
        closes={buy: 200_0000, today: 213_3333},
    )

    timeline = compute_net_worth_timeline(session, user_id=user.id, range_str="1M", as_of=today)
    today_point = timeline.points[-1]
    investments = (
        today_point.indian_equity_paise
        + today_point.indian_mf_paise
        + today_point.us_equity_paise
        + today_point.debt_fd_paise
        + today_point.gold_paise
    )
    series = get_or_compute_portfolio_timeseries(
        session, user_id=user.id, to_date=today, benchmark_key=None
    )

    assert today_point.date == today
    assert investments > 0
    assert abs(investments - series.points[-1].portfolio_value_paise) <= 2  # 1 paisa x 2 positions


def test_multi_year_timeline_decimation_preserves_end_of_period_closing(
    session: Session, user: User
) -> None:
    """Decimation for multi-year ranges (3Y, 5Y, ALL) preserves exact closing values."""
    as_of = date(2026, 12, 31)
    bank = _make_account(
        session, user, name="HDFC Bank", account_type="bank", opening_balance_paise=100_000
    )

    # Add transactions spanning 3 years
    _make_txn(session, user, bank, txn_date=date(2024, 1, 15), amount_paise=50_000)
    _make_txn(session, user, bank, txn_date=date(2025, 6, 30), amount_paise=75_000)
    _make_txn(session, user, bank, txn_date=date(2026, 12, 31), amount_paise=25_000)

    # 3Y request -> weekly interval
    resp_3y = compute_net_worth_timeline(session, user_id=user.id, range_str="3Y", as_of=as_of)
    assert resp_3y.interval == "weekly"
    # End point must be exact closing date and amount
    assert resp_3y.points[-1].date == as_of
    assert resp_3y.points[-1].bank_cash_paise == 250_000
    assert resp_3y.points[-1].net_worth_paise == 250_000

    # 5Y request -> monthly interval
    resp_5y = compute_net_worth_timeline(session, user_id=user.id, range_str="5Y", as_of=as_of)
    assert resp_5y.interval == "monthly"
    assert resp_5y.points[-1].date == as_of
    assert resp_5y.points[-1].bank_cash_paise == 250_000
    assert resp_5y.points[-1].net_worth_paise == 250_000


def test_cashflow_waterfall_decomposition(session: Session, user: User) -> None:
    """Cashflow waterfall decomposes income -> expenses -> peer net -> investments -> surplus."""
    bank = _make_account(
        session, user, name="HDFC Bank", account_type="bank", opening_balance_paise=0
    )

    # Categories
    cat_salary = Category(user_id=user.id, name="Salary", kind="income", color="#10b981")
    cat_food = Category(
        user_id=user.id, name="Food & Dining", kind="spend", color="#f43f5e", nature="variable"
    )
    cat_rent = Category(
        user_id=user.id, name="Housing Rent", kind="spend", color="#e11d48", nature="variable"
    )
    inv_transfer_cat = get_or_create_investment_transfer_category(session, user_id=user.id)
    session.add_all([cat_salary, cat_food, cat_rent])
    session.flush()

    year = 2026
    # 1. Income: ₹1,00,000
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 1, 10),
        amount_paise=10_000_000,
        txn_type="income",
        category_id=cat_salary.id,
    )

    # 2. Living Expenses: Food ₹20,000, Rent ₹30,000
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 2, 1),
        amount_paise=-2_000_000,
        txn_type="spend",
        category_id=cat_food.id,
    )
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 2, 5),
        amount_paise=-3_000_000,
        txn_type="spend",
        category_id=cat_rent.id,
    )

    # 3. Peer lending: Lent ₹5,000, got back ₹2,000 -> Net lent -₹3,000
    contact = PeerContact(user_id=user.id, name="Dave")
    session.add(contact)
    session.flush()
    _make_peer_entry(
        session,
        user,
        contact,
        entry_date=date(2026, 3, 1),
        amount_paise=500_000,
        direction="you_gave",
    )
    _make_peer_entry(
        session,
        user,
        contact,
        entry_date=date(2026, 3, 15),
        amount_paise=200_000,
        direction="you_got",
    )

    # 4. Investment transfer: ₹25,000
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 4, 1),
        amount_paise=-2_500_000,
        txn_type="spend",
        category_id=inv_transfer_cat.id,
    )

    waterfall = compute_cashflow_waterfall(
        session, user_id=user.id, year=year, year_type="calendar"
    )

    assert waterfall.gross_income_paise == 10_000_000
    assert waterfall.total_living_expenses_paise == -5_000_000
    assert waterfall.peer_net_paise == -300_000
    assert waterfall.investment_transfers_paise == -2_500_000
    # Expected liquid surplus: 10,000,000 - 5,000,000 - 300,000 - 2,500,000 = 2,200,000 paise
    assert waterfall.net_liquid_surplus_paise == 2_200_000

    # Steps check
    step_labels = [s.label for s in waterfall.steps]
    assert "Gross Income" in step_labels
    assert "Housing Rent" in step_labels
    assert "Food & Dining" in step_labels
    assert "Peer Lending / Dues" in step_labels
    assert "Investment Additions" in step_labels
    assert "Net Liquid Surplus" in step_labels
    assert waterfall.steps[-1].cumulative_paise == 2_200_000


def test_cashflow_waterfall_fiscal_year(session: Session, user: User) -> None:
    """Fiscal year bounds apply correctly (1 Apr to 31 Mar)."""
    bank = _make_account(
        session, user, name="HDFC Bank", account_type="bank", opening_balance_paise=0
    )
    cat_salary = Category(user_id=user.id, name="Salary", kind="income", color="#10b981")
    session.add(cat_salary)
    session.flush()

    # Txn in March 2026 (FY 2025-26) vs April 2026 (FY 2026-27)
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 3, 20),
        amount_paise=5_000_000,
        txn_type="income",
        category_id=cat_salary.id,
    )
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 4, 10),
        amount_paise=7_000_000,
        txn_type="income",
        category_id=cat_salary.id,
    )

    # FY 2026 means 2026-04-01 to 2027-03-31
    wf_fy26 = compute_cashflow_waterfall(session, user_id=user.id, year=2026, year_type="fiscal")
    assert wf_fy26.start_date == date(2026, 4, 1)
    assert wf_fy26.end_date == date(2027, 3, 31)
    assert wf_fy26.gross_income_paise == 7_000_000

    # FY 2025 means 2025-04-01 to 2026-03-31
    wf_fy25 = compute_cashflow_waterfall(session, user_id=user.id, year=2025, year_type="fiscal")
    assert wf_fy25.start_date == date(2025, 4, 1)
    assert wf_fy25.end_date == date(2026, 3, 31)
    assert wf_fy25.gross_income_paise == 5_000_000


def test_cashflow_waterfall_keeps_same_named_active_and_archived_roots_separate(
    session: Session, user: User
) -> None:
    """Distinct root ids (archived vs active sharing a name) remain separate expense categories."""
    bank = _make_account(
        session, user, name="HDFC Bank", account_type="bank", opening_balance_paise=0
    )
    archived_travel = Category(
        user_id=user.id,
        name="Travel",
        kind="spend",
        color="#0e97c4",
        nature="variable",
        archived_at=clock.naive_utcnow(),
    )
    active_travel = Category(
        user_id=user.id,
        name="Travel",
        kind="spend",
        color="#2a78d6",
        nature="variable",
    )
    session.add_all([archived_travel, active_travel])
    session.flush()

    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 2, 10),
        amount_paise=-150_000,
        txn_type="spend",
        category_id=archived_travel.id,
    )
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 3, 10),
        amount_paise=-250_000,
        txn_type="spend",
        category_id=active_travel.id,
    )

    wf = compute_cashflow_waterfall(session, user_id=user.id, year=2026, year_type="calendar")
    assert len(wf.expense_categories) == 2
    by_id = {c.category_id: c.amount_paise for c in wf.expense_categories}
    assert by_id == {active_travel.id: -250_000, archived_travel.id: -150_000}


def test_forward_sweep_values_each_day_at_that_days_trade_price(
    session: Session, user: User
) -> None:
    """Without market prices the sweep falls back to the last trade price *as of each day*.
    It used to take the final trade price for the whole history (look-ahead)."""
    acct = get_or_create_default_investment_account(session, user_id=user.id)
    inst = Instrument(
        user_id=user.id,
        symbol="INFY",
        name="Infosys",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
    )
    session.add(inst)
    session.flush()
    for on, units, amount_paise in (
        (date(2020, 1, 1), "10", 100_000),  # 10 units at Rs 100
        (date(2024, 1, 1), "10", 300_000),  # 10 more at Rs 300
    ):
        session.add(
            InvestmentTransaction(
                user_id=user.id,
                account_id=acct.id,
                instrument_id=inst.id,
                date=on,
                transaction_type="buy",
                units=Decimal(units),
                price_per_unit_native=Decimal(amount_paise) / 100 / Decimal(units),
                amount_native_paise=amount_paise,
                fees_native_paise=0,
                fx_rate_to_inr=Decimal("1"),
            )
        )
    session.flush()

    breakdown = _compute_investment_forward_sweep(session, user.id, date(2024, 6, 1))

    assert breakdown[date(2021, 6, 1)].indian_equity_paise == 100_000  # 10 x Rs 100
    assert breakdown[date(2024, 6, 1)].indian_equity_paise == 600_000  # 20 x Rs 300 (last trade)


def test_archived_peer_contact_is_left_out_like_the_friends_summary(
    session: Session, user: User
) -> None:
    """ADR-0017 rule 9: an archived contact is hidden. ``get_peer_summary`` and the dashboard
    already skip it; net worth counted its balance, so the three screens disagreed."""
    live = PeerContact(user_id=user.id, name="Alice")
    archived = PeerContact(user_id=user.id, name="Bob", archived_at=datetime(2026, 5, 20))
    session.add_all([live, archived])
    session.flush()
    for contact in (live, archived):
        _make_peer_entry(
            session,
            user,
            contact,
            entry_date=date(2026, 5, 10),
            amount_paise=100_000,
            direction="you_gave",
        )

    summary = compute_net_worth_summary(session, user_id=user.id, as_of=date(2026, 6, 1))

    assert summary.breakdown.peer_receivables_paise == 100_000


def test_waterfall_excludes_transaction_linked_peer_splits(session: Session, user: User) -> None:
    """Bug 1: linked PeerEntry splits must not double-count against spend outflows."""
    bank = _make_account(
        session, user, name="HDFC Bank", account_type="bank", opening_balance_paise=100_000
    )
    food = Category(
        user_id=user.id,
        name="Food",
        kind="spend",
        nature="variable",
        color="#2a78d6",
        is_seeded=True,
    )
    friend = PeerContact(user_id=user.id, name="Aarav")
    session.add_all([food, friend])
    session.flush()

    txn = _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 4, 10),
        amount_paise=-60_000,
        txn_type="spend",
        category_id=food.id,
    )
    session.add_all(
        [
            PeerEntry(
                user_id=user.id,
                contact_id=friend.id,
                transaction_id=txn.id,
                date=date(2026, 4, 10),
                amount_paise=30_000,
                direction="you_gave",
            ),
            PeerEntry(
                user_id=user.id,
                contact_id=friend.id,
                transaction_id=None,
                date=date(2026, 4, 15),
                amount_paise=5_000,
                direction="you_gave",
            ),
        ]
    )
    session.commit()

    waterfall = compute_cashflow_waterfall(
        session, user_id=user.id, year=2026, year_type="calendar"
    )
    assert waterfall.total_living_expenses_paise == -60_000
    assert waterfall.peer_net_paise == -5_000


def test_net_worth_summary_deltas_use_exact_undecimated_30d_and_1y_points(
    session: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug 4d: 30d and 1y deltas must look up exact un-decimated daily points."""
    monkeypatch.setattr(clock, "today", lambda: date(2026, 12, 6))

    bank = _make_account(session, user, name="HDFC Bank", account_type="bank")
    income_cat = Category(
        user_id=user.id, name="Salary", kind="income", color="#16a34a", is_seeded=True
    )
    session.add(income_cat)
    session.flush()

    for txn_date, amt in (
        (date(2022, 1, 1), 100_000),  # >3Y span -> triggers monthly decimation in range=ALL
        (date(2025, 12, 6), 1_000_000),  # exact 1y ago
        (date(2026, 11, 6), 500_000),  # exact 30d ago
        (date(2026, 12, 6), 200_000),  # today
    ):
        _make_txn(
            session,
            user,
            bank,
            txn_date=txn_date,
            amount_paise=amt,
            txn_type="income",
            category_id=income_cat.id,
        )
    session.commit()

    summary = compute_net_worth_summary(session, user_id=user.id)
    assert summary.net_worth_paise == 1_800_000
    assert summary.delta_30d_paise == 200_000
    assert summary.delta_1y_paise == 700_000


def test_net_worth_timeline_all_ignores_archived_peer_for_start_date(
    session: Session, user: User
) -> None:
    """Bug 4a: range=ALL start_date must ignore PeerContact.archived_at IS NOT NULL entries."""
    bank = _make_account(session, user, name="HDFC Bank", account_type="bank")
    _make_txn(
        session,
        user,
        bank,
        txn_date=date(2026, 5, 15),
        amount_paise=100_000,
        txn_type="income",
    )
    archived = PeerContact(user_id=user.id, name="Old", archived_at=datetime(2026, 1, 1))
    session.add(archived)
    session.flush()
    _make_peer_entry(
        session,
        user,
        archived,
        entry_date=date(2020, 1, 1),
        amount_paise=50_000,
        direction="you_gave",
    )
    session.commit()

    timeline = compute_net_worth_timeline(
        session, user_id=user.id, range_str="ALL", as_of=date(2026, 6, 1)
    )
    assert timeline.start_date == date(2026, 5, 15)
