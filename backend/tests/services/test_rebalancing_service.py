"""Tests for rebalancing service (Milestone 4 Phase 1, PRD §F7/§F8).

Covers:
- Target allocation CRUD and total bps validation (<= 10000)
- Drift solver: actual_bps, absolute drift, relative drift
- Swedroe 5/25 tolerance heuristic (absolute > 500 bps OR relative > 25.0%)
- Water-filling optimization (Mode A): partial cash, exact cash, surplus cash
- Tax-aware full rebalance (Mode B): lot ranking by tax drag, ELSS 3-year lock-in guard
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core import clock
from app.models import FxRateQuote, Instrument, InvestmentAccount, InvestmentTransaction, User
from app.schemas.rebalancing import (
    AllocationTargetBatchCreate,
    AllocationTargetCreate,
    AllocationTargetUpdate,
)
from app.services import holdings_service, rebalancing_service

# A hand-set ``current_nav`` is a manual valuation only from its own date (ADR-0022 rule 4).
_NAV_ON = datetime(2020, 1, 1)


@pytest.fixture()
def test_user(session: Session) -> User:
    u = User(email="investor-rebalance@example.com", password_hash="pw")
    session.add(u)
    session.flush()
    return u


@pytest.fixture()
def test_account(session: Session, test_user: User) -> InvestmentAccount:
    acc = InvestmentAccount(
        user_id=test_user.id,
        name="Zerodha Demat",
        account_type="demat",
        provider="zerodha",
        external_account_ref="DEMAT-123",
        currency="INR",
    )
    session.add(acc)
    session.flush()
    return acc


def test_target_crud_and_bps_validation(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    # 1. Create portfolio-wide target
    t1 = rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            account_id=None,
            target_type="asset_class",
            target_key="indian_equity",
            target_bps=6000,
            rebalance_threshold_bps=500,
        ),
    )
    assert t1.id is not None
    assert t1.target_bps == 6000

    # 2. Create second target
    t2 = rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            account_id=None,
            target_type="asset_class",
            target_key="gold",
            target_bps=3000,
        ),
    )
    assert t2.target_bps == 3000

    # 3. Third target exceeding 10000 bps -> 422
    with pytest.raises(HTTPException) as exc:
        rebalancing_service.create_target(
            session,
            user_id=test_user.id,
            target_in=AllocationTargetCreate(
                scope_type="all",
                account_id=None,
                target_type="asset_class",
                target_key="debt",
                target_bps=2000,  # 6000 + 3000 + 2000 = 11000 > 10000
            ),
        )
    assert exc.value.status_code == 422
    assert "exceeds 10000 bps" in exc.value.detail

    # 4. Duplicate target in same scope -> 409
    with pytest.raises(HTTPException) as exc_dup:
        rebalancing_service.create_target(
            session,
            user_id=test_user.id,
            target_in=AllocationTargetCreate(
                scope_type="all",
                account_id=None,
                target_type="asset_class",
                target_key="indian_equity",
                target_bps=500,
            ),
        )
    assert exc_dup.value.status_code == 409

    # 5. List targets
    targets = rebalancing_service.list_targets(session, user_id=test_user.id, scope_type="all")
    assert len(targets) == 2

    # 6. Update target
    updated = rebalancing_service.update_target(
        session,
        user_id=test_user.id,
        target_id=t2.id,
        target_in=AllocationTargetUpdate(target_bps=4000),
    )
    assert updated.target_bps == 4000

    # 7. Update exceeding 10000 bps -> 422
    with pytest.raises(HTTPException) as exc_up:
        rebalancing_service.update_target(
            session,
            user_id=test_user.id,
            target_id=t2.id,
            target_in=AllocationTargetUpdate(target_bps=5000),  # 6000 + 5000 = 11000
        )
    assert exc_up.value.status_code == 422

    # 8. Delete target
    rebalancing_service.delete_target(session, user_id=test_user.id, target_id=t2.id)
    assert (
        len(rebalancing_service.list_targets(session, user_id=test_user.id, scope_type="all")) == 1
    )


def test_batch_set_targets(session: Session, test_user: User) -> None:
    batch_in = AllocationTargetBatchCreate(
        scope_type="all",
        account_id=None,
        targets=[
            AllocationTargetCreate(
                scope_type="all",
                target_type="asset_class",
                target_key="indian_equity",
                target_bps=5000,
            ),
            AllocationTargetCreate(
                scope_type="all",
                target_type="asset_class",
                target_key="debt",
                target_bps=3000,
            ),
            AllocationTargetCreate(
                scope_type="all",
                target_type="asset_class",
                target_key="gold",
                target_bps=2000,
            ),
        ],
    )
    targets = rebalancing_service.batch_set_targets(
        session, user_id=test_user.id, batch_in=batch_in
    )
    assert len(targets) == 3
    assert sum(t.target_bps for t in targets) == 10000


def test_drift_solver_and_swedroe_5_25_tolerance(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """Tests absolute and relative drift evaluation under Swedroe 5/25 rule:
    - Absolute trigger: |actual_bps - target_bps| > 500 (5%)
    - Relative trigger: |actual_value - target_value| / target_value > 25.0%
    """
    # Create targets:
    # 1. Indian Equity: Target 60.00% (6000 bps)
    # 2. Gold: Target 10.00% (1000 bps)
    # 3. Debt: Target 30.00% (3000 bps)
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="indian_equity",
            target_bps=6000,
            rebalance_threshold_bps=500,
        ),
    )
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="gold",
            target_bps=1000,
            rebalance_threshold_bps=500,
        ),
    )
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="debt",
            target_bps=3000,
            rebalance_threshold_bps=500,
        ),
    )

    # Create instruments and transactions:
    # Portfolio Total = ₹1,00,000 (10000000 paise)
    # - Equity: ₹67,000 (67.00% -> +700 bps drift > 500 bps -> OUT via ABSOLUTE)
    # - Gold: ₹13,000 (13.00% -> +300 bps drift <= 500 bps, relative drift 30% -> OUT via RELATIVE)
    # - Debt: ₹20,000 (20.00% -> -1000 bps drift > 500 bps -> OUT via ABSOLUTE)
    eq_inst = Instrument(
        user_id=test_user.id,
        symbol="NIFTY50",
        name="Nifty Index Fund",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
        current_nav=Decimal("100.00"),
        nav_updated_at=_NAV_ON,
    )
    gold_inst = Instrument(
        user_id=test_user.id,
        symbol="GOLDBEES",
        name="Gold ETF",
        asset_class="gold",
        currency="INR",
        exchange="NSE",
        current_nav=Decimal("50.00"),
        nav_updated_at=_NAV_ON,
    )
    debt_inst = Instrument(
        user_id=test_user.id,
        symbol="LIQUID",
        name="Liquid Debt Fund",
        asset_class="bond",
        currency="INR",
        exchange="NSE",
        current_nav=Decimal("1000.00"),
        nav_updated_at=_NAV_ON,
    )
    session.add_all([eq_inst, gold_inst, debt_inst])
    session.flush()

    today = clock.today()
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=eq_inst.id,
            date=today,
            transaction_type="buy",
            units=Decimal("670.0"),  # 670 * 100 = ₹67,000
            price_per_unit_native=Decimal("100.00"),
            amount_native_paise=6700000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=gold_inst.id,
            date=today,
            transaction_type="buy",
            units=Decimal("260.0"),  # 260 * 50 = ₹13,000
            price_per_unit_native=Decimal("50.00"),
            amount_native_paise=1300000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=debt_inst.id,
            date=today,
            transaction_type="buy",
            units=Decimal("20.0"),  # 20 * 1000 = ₹20,000
            price_per_unit_native=Decimal("1000.00"),
            amount_native_paise=2000000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    session.flush()

    eval_res = rebalancing_service.evaluate_rebalancing(session, user_id=test_user.id)
    assert eval_res.total_portfolio_value_paise == 10000000
    assert eval_res.is_out_of_tolerance is True

    bucket_map = {b.target_key: b for b in eval_res.buckets}

    # Check Equity: 67% actual vs 60% target
    eq_b = bucket_map["indian_equity"]
    assert eq_b.actual_bps == 6700
    assert eq_b.drift_bps == 700
    assert eq_b.is_out_of_tolerance is True
    assert eq_b.action == "sell"

    # Check Gold: 13% actual vs 10% target. Drift is 300 bps (<= 500 bps),
    # but relative drift is (13000 - 10000) / 10000 = 30.0% (> 25.0%) -> triggers Swedroe relative!
    gold_b = bucket_map["gold"]
    assert gold_b.actual_bps == 1300
    assert gold_b.drift_bps == 300
    assert gold_b.relative_drift_pct == 30.0
    assert gold_b.is_out_of_tolerance is True
    assert gold_b.action == "sell"

    # Check Debt: 20% actual vs 30% target. Drift is -1000 bps -> triggers Swedroe absolute!
    debt_b = bucket_map["debt"]
    assert debt_b.actual_bps == 2000
    assert debt_b.drift_bps == -1000
    assert debt_b.is_out_of_tolerance is True
    assert debt_b.action == "buy"


def test_water_filling_inflow_algorithm() -> None:
    """Unit test for pure water-filling cash distribution."""
    # Bucket 1: current ₹10,000, target 50% (5000 bps)
    # Bucket 2: current ₹4,000, target 30% (3000 bps)
    # Bucket 3: current ₹6,000, target 20% (2000 bps)
    # Total current: ₹20,000
    # Inflow: ₹10,000 -> New total ₹30,000
    # Ideal targets: B1: ₹15,000 (deficit ₹5k), B2: ₹9,000 (deficit ₹5k), B3: ₹6,000 (deficit ₹0)
    # Total deficit: ₹10,000 == Inflow! Both B1 and B2 get ₹5,000 exactly!
    buckets = [(1, 1000000, 5000), (2, 400000, 3000), (3, 600000, 2000)]
    alloc = rebalancing_service.solve_water_filling(1000000, buckets, 10000)
    assert alloc[1] == 500000  # ₹5,000
    assert alloc[2] == 500000  # ₹5,000
    assert alloc[3] == 0

    # Partial inflow test: Inflow is only ₹3,000 (300000 paise)
    # Ratios:
    # B1 ratio: 10,000 / 15,000 = 0.667
    # B2 ratio: 4,000 / 9,000 = 0.444 (more severely underweight)
    # Water enters B2 first until it reaches B1's ratio!
    alloc_partial = rebalancing_service.solve_water_filling(300000, buckets, 10000)
    assert sum(alloc_partial.values()) == 300000
    # B2 should receive the majority of funds because it is more underweight
    assert alloc_partial[2] > alloc_partial[1]
    assert alloc_partial[3] == 0


def test_tax_aware_rebalance_elss_lock_and_tax_drag(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """Test Mode B: ELSS 3-year lock-in guard and lot ranking by tax drag."""
    today = clock.today()

    # Create target: Equity 40% (4000 bps), Debt 60% (6000 bps)
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="indian_equity",
            target_bps=4000,
            rebalance_threshold_bps=500,
        ),
    )
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="debt",
            target_bps=6000,
            rebalance_threshold_bps=500,
        ),
    )

    # ELSS Fund (Mirae Asset Tax Saver)
    elss_inst = Instrument(
        user_id=test_user.id,
        symbol="MIRAE-ELSS",
        name="Mirae Asset ELSS Tax Saver Fund",
        asset_class="indian_equity",
        currency="INR",
        exchange="MFCentral",
        current_nav=Decimal("200.00"),
        nav_updated_at=_NAV_ON,
    )
    # Normal Equity Fund (Nifty 50 ETF)
    nifty_inst = Instrument(
        user_id=test_user.id,
        symbol="NIFTYBEES",
        name="Nippon India Nifty 50 ETF",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
        current_nav=Decimal("250.00"),
        nav_updated_at=_NAV_ON,
    )
    session.add_all([elss_inst, nifty_inst])
    session.flush()

    # Lot 1: ELSS bought 1 year ago (LOCKED: < 3 years old) -> ₹50,000 value
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=elss_inst.id,
            date=today - timedelta(days=365),
            transaction_type="buy",
            units=Decimal("250.0"),
            price_per_unit_native=Decimal("150.00"),
            amount_native_paise=3750000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    # Lot 2: Nifty bought 2 years ago (LTCG, unlocked) -> 100 units @ 200 = cost 20k, value 25k
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=nifty_inst.id,
            date=today - timedelta(days=730),
            transaction_type="buy",
            units=Decimal("100.0"),
            price_per_unit_native=Decimal("200.00"),
            amount_native_paise=2000000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    # Lot 3: Nifty bought 20 days ago (Loss, unlocked) -> 100 units @ 280 = cost 28k, value 25k
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=nifty_inst.id,
            date=today - timedelta(days=20),
            transaction_type="buy",
            units=Decimal("100.0"),
            price_per_unit_native=Decimal("280.00"),
            amount_native_paise=2800000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    session.flush()

    # Rebalance plan Mode B
    plan = rebalancing_service.plan_rebalancing(
        session,
        user_id=test_user.id,
        mode="full_rebalance",
        inflow_paise=0,
        as_of=today,
    )
    assert plan.mode == "full_rebalance"
    assert len(plan.lot_sell_recommendations) > 0

    # Verify that NO ELSS lot is recommended for sale (statutory lock-in guardrail)
    for lot_rec in plan.lot_sell_recommendations:
        assert lot_rec.symbol != "MIRAE-ELSS", "Locked ELSS lot must not be recommended for sale!"

    # Verify that the loss lot (Rank 1) is recommended first before LTCG (Rank 2)
    first_lot = plan.lot_sell_recommendations[0]
    assert first_lot.gain_type == "loss"
    assert first_lot.tax_drag_rank == 1


def test_foreign_usd_assets_included_and_rebalanced(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """Verify that foreign USD assets are valued and included in rebalance drift evaluation."""
    today = clock.today()

    session.add(
        FxRateQuote(
            date=today,
            from_currency="USD",
            to_currency="INR",
            rate=Decimal("84.00"),
            source="seed",
        )
    )
    session.flush()

    # Create target: US Equity 50% (5000 bps), Indian Equity 50% (5000 bps)
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="us_equity",
            target_bps=5000,
            rebalance_threshold_bps=500,
        ),
    )
    rebalancing_service.create_target(
        session,
        user_id=test_user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type="asset_class",
            target_key="indian_equity",
            target_bps=5000,
            rebalance_threshold_bps=500,
        ),
    )

    # Add US stock (AAPL): 10 shares @ $150 = $1500. NAV = $200 -> $2000 value.
    # At rate 84, $2000 = ₹1,68,000 (16800000 paise).
    aapl = Instrument(
        user_id=test_user.id,
        symbol="AAPL",
        name="Apple Inc",
        asset_class="us_equity",
        currency="USD",
        exchange="NASDAQ",
        current_nav=Decimal("200.00"),
        nav_updated_at=_NAV_ON,
    )
    # Add Indian stock: 100 shares @ ₹1000 = ₹1,00,000 (10000000 paise).
    infy = Instrument(
        user_id=test_user.id,
        symbol="INFY",
        name="Infosys Ltd",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
        current_nav=Decimal("1000.00"),
        nav_updated_at=_NAV_ON,
    )
    session.add_all([aapl, infy])
    session.flush()

    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=aapl.id,
            date=today - timedelta(days=100),
            transaction_type="buy",
            units=Decimal("10.0"),
            price_per_unit_native=Decimal("150.00"),
            amount_native_paise=150000,  # 1500 USD cents
            fx_rate_to_inr=Decimal("84.00"),
        )
    )
    session.add(
        InvestmentTransaction(
            user_id=test_user.id,
            account_id=test_account.id,
            instrument_id=infy.id,
            date=today - timedelta(days=100),
            transaction_type="buy",
            units=Decimal("100.0"),
            price_per_unit_native=Decimal("1000.00"),
            amount_native_paise=10000000,
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    session.flush()

    eval_res = rebalancing_service.evaluate_rebalancing(
        session, user_id=test_user.id, scope_type="all", as_of=today
    )

    # Total portfolio should be AAPL (16800000) + INFY (10000000) = 26800000 paise
    assert eval_res.total_portfolio_value_paise == 26800000
    us_bucket = next(b for b in eval_res.buckets if b.target_key == "us_equity")
    assert us_bucket.actual_value_paise == 16800000
    assert us_bucket.actual_bps == 6269  # 168000 / 268000 = ~62.69%


def _target(session: Session, user: User, key: str, bps: int, target_type: str = "asset_class"):
    return rebalancing_service.create_target(
        session,
        user_id=user.id,
        target_in=AllocationTargetCreate(
            scope_type="all",
            target_type=target_type,
            target_key=key,
            target_bps=bps,
            rebalance_threshold_bps=500,
        ),
    )


def _hold(
    session: Session,
    user: User,
    account: InvestmentAccount,
    *,
    symbol: str,
    name: str,
    asset_class: str,
    units: str,
    nav: str,
    cost_per_unit: str,
    bought_on: date,
    exchange: str = "NSE",
) -> Instrument:
    inst = Instrument(
        user_id=user.id,
        symbol=symbol,
        name=name,
        asset_class=asset_class,
        currency="INR",
        exchange=exchange,
        current_nav=Decimal(nav),
        nav_updated_at=_NAV_ON,
    )
    session.add(inst)
    session.flush()
    session.add(
        InvestmentTransaction(
            user_id=user.id,
            account_id=account.id,
            instrument_id=inst.id,
            date=bought_on,
            transaction_type="buy",
            units=Decimal(units),
            price_per_unit_native=Decimal(cost_per_unit),
            amount_native_paise=int(Decimal(units) * Decimal(cost_per_unit) * 100),
            fx_rate_to_inr=Decimal("1.0"),
        )
    )
    session.flush()
    return inst


def test_slab_taxed_debt_lots_bought_after_april_2023_are_stcg_whatever_the_age(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """PRD section 50AA: bond/fd lots bought on/after 2023-04-01 are slab-taxed regardless of
    holding period. The check tested asset classes that don't exist, so it never fired."""
    today = clock.today()
    _target(session, test_user, "bond", 3000)
    _target(session, test_user, "indian_equity", 7000)
    _hold(
        session, test_user, test_account, symbol="OLDBOND", name="Old Bond", asset_class="bond",
        units="1000", nav="100", cost_per_unit="80", bought_on=date(2022, 1, 3),
    )  # fmt: skip
    _hold(
        session, test_user, test_account, symbol="NEWBOND", name="New Bond", asset_class="bond",
        units="1000", nav="100", cost_per_unit="80", bought_on=date(2024, 1, 3),
    )  # fmt: skip
    _hold(
        session, test_user, test_account, symbol="EQ", name="Equity Fund",
        asset_class="indian_equity", units="100", nav="100", cost_per_unit="90",
        bought_on=today - timedelta(days=800),
    )  # fmt: skip

    plan = rebalancing_service.plan_rebalancing(
        session, user_id=test_user.id, mode="full_rebalance", inflow_paise=0, as_of=today
    )

    by_symbol = {lot.symbol: lot.gain_type for lot in plan.lot_sell_recommendations}
    assert by_symbol["OLDBOND"] == "ltcg"
    assert by_symbol["NEWBOND"] == "stcg"


def test_a_holding_counts_in_one_bucket_the_most_specific_target(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """With targets 'equity' (group) and 'indian_mf' (exact) a mutual fund used to be summed
    into both, so allocated value exceeded the portfolio."""
    today = clock.today()
    equity = _target(session, test_user, "equity", 5000)
    mf = _target(session, test_user, "indian_mf", 5000)
    _hold(
        session, test_user, test_account, symbol="STOCK", name="A Stock",
        asset_class="indian_equity", units="100", nav="100", cost_per_unit="90",
        bought_on=today - timedelta(days=400),
    )  # fmt: skip
    _hold(
        session, test_user, test_account, symbol="FUND", name="A Fund", asset_class="indian_mf",
        units="100", nav="100", cost_per_unit="90", bought_on=today - timedelta(days=400),
        exchange="MFCentral",
    )  # fmt: skip

    ev = rebalancing_service.evaluate_rebalancing(session, user_id=test_user.id, as_of=today)

    buckets = {b.target_id: b for b in ev.buckets}
    assert buckets[equity.id].holding_count == 1
    assert buckets[mf.id].holding_count == 1
    assert buckets[equity.id].actual_value_paise == 1_000_000
    assert buckets[mf.id].actual_value_paise == 1_000_000


def test_tag_target_matches_whole_words_not_substrings(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """Tag 'gold' matched any name or symbol containing the letters, e.g. 'Goldman Sachs'."""
    today = clock.today()
    tag = _target(session, test_user, "gold", 5000, target_type="tag")
    _hold(
        session, test_user, test_account, symbol="GSNIFTY", name="Goldman Sachs Nifty 50 ETF",
        asset_class="indian_equity", units="100", nav="100", cost_per_unit="90",
        bought_on=today - timedelta(days=400),
    )  # fmt: skip
    _hold(
        session, test_user, test_account, symbol="GOLDBEES", name="Nippon India Gold BeES",
        asset_class="indian_equity", units="100", nav="100", cost_per_unit="90",
        bought_on=today - timedelta(days=400),
    )  # fmt: skip

    ev = rebalancing_service.evaluate_rebalancing(session, user_id=test_user.id, as_of=today)

    bucket = next(b for b in ev.buckets if b.target_id == tag.id)
    assert bucket.holding_count == 1


@pytest.mark.parametrize(
    ("key", "name", "expected"),
    [
        ("nifty", "HDFC Nifty50 Equal Weight Index Fund", True),
        ("midcap", "Motilal Oswal Nifty Midcap150 Index Fund", True),
        ("nifty50", "UTI Nifty50 Index Fund", True),
        ("nifty50", "Navi Nifty500 Index Fund", False),
        ("gold", "Goldman Sachs Nifty 50 ETF", False),
    ],
)
def test_tag_word_boundary_falls_between_letters_and_digits(
    key: str, name: str, expected: bool
) -> None:
    """Index-fund names glue the index size to the word ('Nifty50'), so a letter-digit edge
    is a word break; a digit-digit edge is not, so 'nifty50' still skips 'Nifty500'."""
    holding = SimpleNamespace(symbol="X", name=name)

    assert rebalancing_service._tag_matches(key, holding) is expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("asset_class", "targets", "winner"),
    [
        # Each case lists the less specific target first, so "first wins a tie" can't mask it.
        pytest.param(
            "indian_equity", [("tag", "nifty"), ("instrument", "niftybees")], 1, id="instrument>tag"
        ),
        pytest.param(
            "indian_equity", [("asset_class", "indian_equity"), ("tag", "nifty")], 1, id="tag>class"
        ),
        pytest.param(
            "us_etf", [("asset_class", "us_equity"), ("asset_class", "us_etf")], 1, id="class>us"
        ),
        pytest.param(
            "us_etf", [("asset_class", "equity"), ("asset_class", "us_equity")], 1, id="us>equity"
        ),
        pytest.param(
            "bond", [("asset_class", "debt"), ("asset_class", "bond")], 1, id="class>debt"
        ),
        pytest.param("indian_equity", [("tag", "gold"), ("tag", "nippon")], 0, id="tie:first"),
        pytest.param("indian_equity", [("tag", "nippon"), ("tag", "gold")], 0, id="tie:order"),
        pytest.param("gold", [("asset_class", "equity")], None, id="unclaimed"),
    ],
)
def test_each_holding_goes_to_its_most_specific_target(
    asset_class: str, targets: list[tuple[str, str]], winner: int | None
) -> None:
    """Precedence: instrument, tag, exact class, the us_equity group, then equity/debt; on a
    tie the first listed target wins. The buckets the user sees depend on this order."""
    holding = SimpleNamespace(
        symbol="NIFTYBEES",
        name="Nippon India Gold Nifty BeES",
        instrument_id=7,
        asset_class=asset_class,
    )
    built = [
        SimpleNamespace(id=i, target_type=t_type, target_key=key)
        for i, (t_type, key) in enumerate(targets)
    ]

    assigned = rebalancing_service.assign_holdings_to_targets([holding], built)  # type: ignore[list-item]

    owners = [target_id for target_id, held in assigned.items() if held]
    assert owners == ([] if winner is None else [winner])


@pytest.mark.parametrize("mode", ["inflow_only", "full_rebalance"])
def test_plan_refuses_targets_that_do_not_sum_to_100_percent(
    session: Session, test_user: User, test_account: InvestmentAccount, mode: str
) -> None:
    """With targets at 40% there is nowhere honest for the rest to go: the full rebalance sold
    Rs 40k of equity and routed the proceeds straight back into equity. evaluate still reports
    drift; only the plan needs a complete set."""
    today = clock.today()
    _target(session, test_user, "indian_equity", 4000)
    _hold(
        session, test_user, test_account, symbol="EQ", name="Equity Fund",
        asset_class="indian_equity", units="800", nav="100", cost_per_unit="90",
        bought_on=today - timedelta(days=800),
    )  # fmt: skip

    ev = rebalancing_service.evaluate_rebalancing(session, user_id=test_user.id, as_of=today)
    assert ev.buckets[0].action == "sell"

    with pytest.raises(HTTPException) as exc:
        rebalancing_service.plan_rebalancing(
            session, user_id=test_user.id, mode=mode, inflow_paise=100_000, as_of=today
        )

    assert exc.value.status_code == 422
    assert "100" in exc.value.detail


def _buy(
    session: Session,
    acc: InvestmentAccount,
    inst: Instrument,
    day: date,
    kind: str,
    units: str,
    amount_paise: int,
    fx: str = "1",
) -> None:
    session.add(
        InvestmentTransaction(
            user_id=acc.user_id,
            account_id=acc.id,
            instrument_id=inst.id,
            date=day,
            transaction_type=kind,
            units=Decimal(units),
            price_per_unit_native=None,
            amount_native_paise=amount_paise,
            fx_rate_to_inr=Decimal(fx),
        )
    )
    session.flush()


def test_usd_top_up_units_use_the_inr_price(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """A top-up of Rs 16,000 into a $100 share at 84 buys 16,000 / 8,400 units. It used to
    divide the INR amount by the dollar price and order 84 times too many."""
    as_of = date(2026, 3, 10)
    session.add(
        FxRateQuote(
            date=date(2026, 3, 9), from_currency="USD", to_currency="INR",
            rate=Decimal("84"), source="t",
        )
    )  # fmt: skip
    _target(session, test_user, "us_equity", 5000)
    _target(session, test_user, "indian_equity", 5000)
    aapl = Instrument(
        user_id=test_user.id, symbol="AAPL", name="Apple", asset_class="us_equity",
        currency="USD", exchange="NASDAQ",
    )  # fmt: skip
    infy = Instrument(
        user_id=test_user.id, symbol="INFY", name="Infosys", asset_class="indian_equity",
        currency="INR", exchange="NSE",
    )  # fmt: skip
    session.add_all([aapl, infy])
    session.flush()
    _buy(session, test_account, aapl, date(2026, 1, 5), "buy", "10", 100_000, fx="84")  # $100 each
    _buy(session, test_account, infy, date(2026, 1, 5), "buy", "100", 10_000_000)  # Rs 1,000 each

    plan = rebalancing_service.plan_rebalancing(
        session, user_id=test_user.id, mode="inflow_only", inflow_paise=1_600_000, as_of=as_of
    )

    [order] = [o for o in plan.recommended_orders if o.symbol == "AAPL"]
    assert order.action == "buy"
    assert order.amount_paise == 1_600_000
    assert order.current_nav == Decimal(100)  # still the native price, for display
    assert order.units == Decimal("1.90476190")


def test_unvalued_holding_gets_an_order_without_units_or_price(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """Free units and no price anywhere: the book has no value, so the order carries no units
    and no price instead of a 1.0 price."""
    as_of = date(2026, 3, 10)
    _target(session, test_user, "indian_mf", 5000)
    _target(session, test_user, "indian_equity", 5000)
    free = Instrument(
        user_id=test_user.id, symbol="FREE", name="Free Fund", asset_class="indian_mf",
        currency="INR", exchange="MFCentral",
    )  # fmt: skip
    infy = Instrument(
        user_id=test_user.id, symbol="INFY", name="Infosys", asset_class="indian_equity",
        currency="INR", exchange="NSE",
    )  # fmt: skip
    session.add_all([free, infy])
    session.flush()
    _buy(session, test_account, free, date(2026, 1, 5), "bonus", "5", 0)
    _buy(session, test_account, infy, date(2026, 1, 5), "buy", "100", 10_000_000)

    plan = rebalancing_service.plan_rebalancing(
        session, user_id=test_user.id, mode="inflow_only", inflow_paise=1_000_000, as_of=as_of
    )

    [order] = [o for o in plan.recommended_orders if o.symbol == "FREE"]
    assert order.instrument_id == free.id
    assert order.amount_paise > 0
    assert order.units is None
    assert order.current_nav is None


def test_rebalancing_ignores_a_buy_dated_after_the_valuation_day(
    session: Session, test_user: User, test_account: InvestmentAccount
) -> None:
    """A buy dated tomorrow is not a lot yet: holdings, the chart and net worth leave it out
    (ADR-0022 rule 7), so the sell plan cannot pick it either."""
    as_of = date(2026, 3, 10)
    _target(session, test_user, "indian_equity", 5000)
    _target(session, test_user, "gold", 5000)
    infy = Instrument(
        user_id=test_user.id, symbol="INFY", name="Infosys", asset_class="indian_equity",
        currency="INR", exchange="NSE",
    )  # fmt: skip
    gold = Instrument(
        user_id=test_user.id, symbol="GOLD", name="Gold", asset_class="gold",
        currency="INR", exchange="MFCentral",
    )  # fmt: skip
    session.add_all([infy, gold])
    session.flush()
    _buy(session, test_account, infy, date(2026, 1, 5), "buy", "100", 10_000_000)
    _buy(session, test_account, infy, date(2026, 3, 11), "buy", "100", 10_000_000)  # tomorrow
    _buy(session, test_account, gold, date(2026, 1, 5), "buy", "10", 1_000_000)

    lots, _ = holdings_service.get_open_lots_by_instrument(
        session, user_id=test_user.id, as_of=as_of
    )
    assert [lot.units for lot in lots[infy.id]] == [Decimal(100)]

    plan = rebalancing_service.plan_rebalancing(
        session, user_id=test_user.id, mode="full_rebalance", inflow_paise=0, as_of=as_of
    )

    sold = [r for r in plan.lot_sell_recommendations if r.symbol == "INFY"]
    assert sold
    assert all(r.acquired_on <= as_of for r in sold)
    assert sum(r.units for r in sold) <= Decimal(100)
