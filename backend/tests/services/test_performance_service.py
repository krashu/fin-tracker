"""Service tests for the portfolio-vs-benchmark scalar alpha (PRD §F8 view 5).

The load-bearing money math. The benchmark closes are hand-seeded into the price store (NOT
via the price sync) so the golden-number assertion is independent of fixture drift. Covers:
the golden 1-year counterfactual (alpha within 0.1%, PRD §Verification §4); forward
pricing on a gap date; the sign trap (buy adds units, sell removes); cache-stale clamp;
pre-inception clamp + partial; as_of-before-inception; no benchmark data; no portfolio
cashflows; the net-negative-units guard; staleness flagged-not-suppressed; multi-asset;
a hand-priced holding reporting its real valuation age; and the Friday→Monday /
Friday→Tuesday calendar arithmetic behind ``STALENESS_WARN_DAYS``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.models import (
    Benchmark,
    FxRateQuote,
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    User,
)
from app.models.instrument import AssetClassStr
from app.models.investment_transaction import InvestmentTxnTypeStr
from app.schemas.performance import STALENESS_WARN_DAYS
from app.services.market_pricing import PricePoint, ensure_instrument, to_micros, upsert_prices
from app.services.performance_service import compute_portfolio_performance

_BUY_ON = date(2025, 6, 19)
_AS_OF = date(2026, 6, 19)  # exactly 365 days after _BUY_ON


def _instrument(
    session: Session,
    user_id: UUID,
    *,
    symbol: str = "INF001",
    asset_class: AssetClassStr = "indian_mf",
    current_nav: Decimal | None = None,
    nav_updated_at: datetime | None = None,
) -> Instrument:
    inst = Instrument(
        user_id=user_id,
        symbol=symbol,
        name=f"{symbol} Fund",
        asset_class=asset_class,
        currency="INR",
        exchange="MFCentral",
        current_nav=current_nav,
        # A hand-set NAV is a manual valuation only from its own date (ADR-0022 rule 4).
        nav_updated_at=nav_updated_at
        if nav_updated_at is not None or current_nav is None
        else datetime(2025, 1, 1),
    )
    session.add(inst)
    session.flush()
    return inst


def _default_account_id(session: Session, user_id: UUID) -> int:
    acc = session.scalar(select(InvestmentAccount).where(InvestmentAccount.user_id == user_id))
    if acc is None:
        acc = InvestmentAccount(
            user_id=user_id,
            name="Default Portfolio",
            account_type="manual",
            provider="manual",
            external_account_ref="default",
            currency="INR",
            is_active=True,
        )
        session.add(acc)
        session.flush()
    return acc.id


def _txn(
    session: Session,
    user_id: UUID,
    instrument_id: int,
    *,
    txn_type: InvestmentTxnTypeStr,
    units: Decimal = Decimal("0"),
    amount_paise: int = 0,
    price: Decimal | None = None,
    on: date = _BUY_ON,
    account_id: int | None = None,
) -> InvestmentTransaction:
    aid = account_id if account_id is not None else _default_account_id(session, user_id)
    txn = InvestmentTransaction(
        user_id=user_id,
        account_id=aid,
        instrument_id=instrument_id,
        date=on,
        transaction_type=txn_type,
        units=units,
        price_per_unit_native=price,
        amount_native_paise=amount_paise,
        fees_native_paise=0,
        fx_rate_to_inr=Decimal("1"),
    )
    session.add(txn)
    session.flush()
    return txn


def _benchmark(session: Session, *, amfi_code: str = "100", name: str = "Nifty 50") -> Benchmark:
    b = Benchmark(name=name, kind="index_fund", amfi_code=amfi_code, currency="INR")
    session.add(b)
    session.flush()
    return b


def _nav(session: Session, benchmark_id: int, on: date, nav: str) -> None:
    """Store one close of the benchmark's ``AMFI:<code>`` key, as the price sync would."""
    benchmark = session.get(Benchmark, benchmark_id)
    assert benchmark is not None
    market = ensure_instrument(session, f"AMFI:{benchmark.amfi_code}")
    upsert_prices(session, market.id, [PricePoint(on, to_micros(Decimal(nav)))])
    session.flush()


def test_golden_alpha_one_year(session: Session, user: User) -> None:
    """Buy ₹1000 → worth ₹1500 (portfolio +50%); the index doubled (+100%) over the
    same year → alpha ≈ −0.5, within the PRD §Verification §4 0.1% bar."""
    inst = _instrument(session, user.id, current_nav=Decimal("150"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")  # doubled over the year

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.portfolio_xirr is not None and abs(perf.portfolio_xirr - 0.5) < 0.001
    assert perf.benchmark_xirr is not None and abs(perf.benchmark_xirr - 1.0) < 0.001
    assert perf.alpha is not None and abs(perf.alpha - (-0.5)) < 0.001
    assert perf.portfolio_value_paise == 150_000
    assert perf.benchmark_value_paise == 200_000  # 10 units × NAV 200 × 100
    assert perf.value_gap_paise == -50_000
    assert perf.benchmark_unavailable_reason is None
    assert perf.partial is False
    assert perf.benchmark_cache_stale is False
    assert perf.is_multi_asset is False
    assert perf.is_fund_post_ter is True


def test_multi_cashflow_benchmark_xirr_pinned(session: Session, user: User) -> None:
    """Two buys a year apart into a benchmark compounding at a constant +100%/yr →
    benchmark money-weighted XIRR = 1.0 EXACTLY, independent of flow timing (every rupee
    compounds at the same rate). Pins the XIRR *vector*, not just terminal units, so an
    intermediate per-flow mis-pricing (right terminal, wrong NAV index) can't pass silently.

    Hand check at r=1.0: ₹1000·(1+r)^2 + ₹1000·(1+r) = 4000 + 2000 = ₹6000 = terminal."""
    on1, on2 = date(2024, 6, 19), date(2025, 6, 19)
    as_of = date(2026, 6, 19)
    inst = _instrument(session, user.id, current_nav=Decimal("200"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=on1,
    )  # at NAV 100 → 10 benchmark units
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("5"),
        amount_paise=100_000,
        price=Decimal("200"),
        on=on2,
    )  # at NAV 200 → 5 benchmark units
    b = _benchmark(session)
    _nav(session, b.id, on1, "100")
    _nav(session, b.id, on2, "200")  # ×2 over year 1
    _nav(session, b.id, as_of, "400")  # ×2 over year 2 → constant 100%/yr CAGR

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=as_of)

    assert perf.benchmark_value_paise == 600_000  # (10 + 5) units × NAV 400 × 100
    assert perf.benchmark_xirr is not None and abs(perf.benchmark_xirr - 1.0) < 0.001


def test_forward_pricing_uses_next_available_nav(session: Session, user: User) -> None:
    """A buy on a gap date prices at the NEXT NAV (≥ date), not the prior close."""
    inst = _instrument(session, user.id, current_nav=Decimal("200"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("5"),
        amount_paise=100_000,
        price=Decimal("200"),
        on=date(2025, 6, 21),
    )  # gap day
    b = _benchmark(session)
    _nav(session, b.id, date(2025, 6, 20), "100")  # prior — must NOT be used
    _nav(session, b.id, date(2025, 6, 23), "200")  # next — used (forward pricing)
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    # Next NAV 200 → 100000/200/100 = 5 units → terminal 5×200×100 = 100000.
    # Prior NAV 100 (the bug) would give 10 units → 200000.
    assert perf.benchmark_value_paise == 100_000


def test_sign_trap_buy_adds_sell_removes(session: Session, user: User) -> None:
    """Buy 20 units then sell 10 → net 10 benchmark units (buy adds, sell removes)."""
    inst = _instrument(session, user.id, current_nav=Decimal("100"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("20"),
        amount_paise=200_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="sell",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=date(2025, 9, 19),
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "100")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    # +20 − 10 = 10 units × NAV 100 × 100 = 100000.
    assert perf.benchmark_value_paise == 100_000


def test_cashflow_after_cache_clamps_and_flags_stale(session: Session, user: User) -> None:
    inst = _instrument(session, user.id, current_nav=Decimal("100"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=date(2025, 12, 1),
    )  # after the last cached NAV
    b = _benchmark(session)
    _nav(session, b.id, date(2025, 6, 19), "100")  # cache ends here

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.benchmark_cache_stale is True
    assert perf.benchmark_value_paise == 100_000  # clamped to the last cached NAV (100)


def test_pre_inception_clamps_and_flags_partial(session: Session, user: User) -> None:
    inst = _instrument(session, user.id, current_nav=Decimal("200"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=date(2024, 1, 1),
    )  # before the fund's earliest NAV
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")  # inception
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.partial is True
    assert perf.benchmark_xirr is not None  # still computed, just flagged
    assert perf.benchmark_value_paise == 200_000  # priced at inception NAV 100 → 10 units


def test_partial_and_cache_stale_flags_together(session: Session, user: User) -> None:
    """One buy pre-inception (partial) + one buy past the cache (cache_stale): both flags
    fire at once — guards a regression that drops one of the two assignment sites."""
    inst = _instrument(session, user.id, current_nav=Decimal("100"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=date(2024, 1, 1),
    )  # before the only cached NAV → partial
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=date(2026, 3, 1),
    )  # after the cache → cache_stale
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")  # lone cached NAV (2025-06-19)

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.partial is True
    assert perf.benchmark_cache_stale is True


def test_as_of_before_inception_is_unavailable(session: Session, user: User) -> None:
    early_as_of = date(2024, 12, 1)
    inst = _instrument(session, user.id, current_nav=Decimal("100"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=date(2024, 6, 1),
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")  # whole cache postdates early_as_of

    perf = compute_portfolio_performance(
        session, user_id=user.id, benchmark_id=b.id, as_of=early_as_of
    )

    assert perf.benchmark_xirr is None
    assert perf.benchmark_unavailable_reason == "as_of_before_inception"
    assert perf.alpha is None


def test_no_benchmark_data(session: Session, user: User) -> None:
    inst = _instrument(session, user.id, current_nav=Decimal("150"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    b = _benchmark(session)  # no NAV rows seeded

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.benchmark_xirr is None
    assert perf.benchmark_unavailable_reason == "no_benchmark_data"
    assert perf.benchmark_value_paise == 0
    assert perf.portfolio_xirr is not None  # portfolio leg still computed


def test_empty_portfolio_no_cashflows(session: Session, user: User) -> None:
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.portfolio_value_paise == 0
    assert perf.benchmark_xirr is None
    assert perf.benchmark_unavailable_reason == "no_portfolio_cashflows"
    assert perf.alpha is None


def test_negative_units_guard(session: Session, user: User) -> None:
    """A cash dividend exceeding the buy over-sells benchmark units → guarded, not garbage."""
    inst = _instrument(session, user.id, current_nav=Decimal("150"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    _txn(session, user.id, inst.id, txn_type="dividend", amount_paise=300_000, on=date(2025, 9, 1))
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "100")  # flat → +10 then −30 units = −20 net

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.benchmark_xirr is None
    assert perf.benchmark_unavailable_reason == "negative_units"
    assert perf.alpha is None


def test_staleness_flagged_but_alpha_computed(session: Session, user: User) -> None:
    """PRD §Verification §4: a stale portfolio leg flags staleness, still computes alpha."""
    stale = datetime(2026, 6, 14, tzinfo=UTC)  # 5 days before _AS_OF
    inst = _instrument(session, user.id, current_nav=Decimal("150"), nav_updated_at=stale)
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.nav_staleness_days == 5
    assert perf.alpha is not None  # shown, not suppressed


def test_staleness_is_the_age_of_the_books_price_date(session: Session, user: User) -> None:
    """The age comes from where PriceBook found the price, not from the stored NAV stamp.

    One fund holds a 40-day-old manual NAV but has a close 3 days old, so the book prices it
    from the close (age 3). Another is priced from a manual valuation 7 days old. A third is
    trade-priced and has no age. The oldest of the aged ones is 7.
    """
    closed = _instrument(
        session,
        user.id,
        symbol="INF879O01027",
        current_nav=Decimal("150"),
        nav_updated_at=datetime(2026, 5, 10),
    )
    manual = _instrument(
        session,
        user.id,
        symbol="INF002",
        current_nav=Decimal("150"),
        nav_updated_at=datetime(2026, 6, 12),
    )
    traded = _instrument(session, user.id, symbol="INF003", current_nav=None)
    for inst in (closed, manual, traded):
        _txn(
            session,
            user.id,
            inst.id,
            txn_type="buy",
            units=Decimal("10"),
            amount_paise=100_000,
            price=Decimal("100"),
            on=_BUY_ON,
        )
    market = ensure_instrument(session, "INF879O01027")
    upsert_prices(session, market.id, [PricePoint(date(2026, 6, 16), 160_0000)])
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.nav_staleness_days == 7  # the manual one; the closed fund is 3, the traded none
    assert perf.trade_priced_count == 1


def test_a_portfolio_of_trade_prices_has_no_staleness(session: Session, user: User) -> None:
    inst = _instrument(session, user.id, current_nav=None)
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.nav_staleness_days is None
    assert perf.portfolio_value_paise == 100_000


def test_hand_priced_holding_reports_its_real_valuation_age(session: Session, user: User) -> None:
    """PRD §Verification §4 (new bullet): an fd priced off a 90-day-old statement reads 90.

    The asset class is the point, not decoration. An ``fd`` has no price feed, so this is a
    holding the sync button can never correct. Before ``nav_as_of`` the manual write stamped
    the write instant, this number was 0, and the page therefore showed no caveat for exactly
    the holdings whose price only the user can refresh. Stamped through
    ``clock.as_valuation_stamp`` so the encoding is the route's, not a hand-rolled literal
    that could drift from it.
    """
    inst = _instrument(
        session,
        user.id,
        asset_class="fd",
        current_nav=Decimal("150"),
        nav_updated_at=clock.as_valuation_stamp(_AS_OF - timedelta(days=90)),
    )
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.nav_staleness_days == 90


def test_a_friday_nav_is_three_days_old_on_monday_and_four_on_tuesday(
    session: Session, user: User
) -> None:
    """The off-by-one behind B#50, pinned as arithmetic against the shared constant.

    The old UI gate was ``>= 3`` under a comment claiming it excluded "beyond a weekend's
    lag". Friday to Monday IS 3 calendar days, so every Indian-MF portfolio showed "NAVs
    are 3 days behind — refresh them" every Monday, and pressing sync returned
    stale_skipped and changed nothing all day. ``STALENESS_WARN_DAYS = 4`` is the smallest
    threshold that clears an ordinary Monday while still catching the Tuesday after a
    Monday market holiday.

    This asserts the two numbers and their relation to the constant. It does NOT assert
    the gate: nothing server-side applies the threshold — the API reports the raw age and
    the client compares — and there are no frontend tests (frontend/CLAUDE.md). Renaming
    the constant or changing 4 breaks this; a regression in the tsx would not.
    """
    friday, monday, tuesday = date(2026, 6, 19), date(2026, 6, 22), date(2026, 6, 23)
    inst = _instrument(
        session,
        user.id,
        current_nav=Decimal("150"),
        nav_updated_at=clock.as_valuation_stamp(friday),
    )
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, friday, "200")

    def perf_on(as_of: date):
        return compute_portfolio_performance(
            session, user_id=user.id, benchmark_id=b.id, as_of=as_of
        )

    perf_mon = perf_on(monday)
    assert perf_mon.nav_staleness_days == 3
    assert perf_mon.nav_staleness_days < STALENESS_WARN_DAYS  # an ordinary Monday must stay quiet
    assert perf_mon.benchmark_cache_stale is False  # ordinary Monday (3d lag) stays quiet

    perf_tue = perf_on(tuesday)
    assert perf_tue.nav_staleness_days == 4
    # Tuesday after a Monday holiday warns on both holdings and benchmark
    assert perf_tue.nav_staleness_days >= STALENESS_WARN_DAYS
    assert perf_tue.benchmark_cache_stale is True


def test_is_multi_asset_flag(session: Session, user: User) -> None:
    mf = _instrument(
        session, user.id, symbol="INF001", asset_class="indian_mf", current_nav=Decimal("150")
    )
    eq = _instrument(
        session, user.id, symbol="TCS", asset_class="indian_equity", current_nav=Decimal("200")
    )
    _txn(
        session,
        user.id,
        mf.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=_BUY_ON,
    )
    _txn(
        session,
        user.id,
        eq.id,
        txn_type="buy",
        units=Decimal("5"),
        amount_paise=100_000,
        price=Decimal("200"),
        on=_BUY_ON,
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.is_multi_asset is True


def _usd_holding(session: Session, user_id: UUID) -> Instrument:
    inst = Instrument(
        user_id=user_id,
        symbol="AAPL",
        name="Apple",
        asset_class="us_equity",
        currency="USD",
        exchange="NASDAQ",
        current_nav=Decimal("150"),
        nav_updated_at=datetime(_AS_OF.year, _AS_OF.month, _AS_OF.day, tzinfo=UTC),
    )
    session.add(inst)
    session.flush()
    aid = _default_account_id(session, user_id)
    session.add(
        InvestmentTransaction(
            user_id=user_id,
            account_id=aid,
            instrument_id=inst.id,
            date=_BUY_ON,
            transaction_type="buy",
            units=Decimal("10"),
            price_per_unit_native=Decimal("100"),
            amount_native_paise=100_000,
            fees_native_paise=0,
            fx_rate_to_inr=Decimal("80"),
        )
    )
    session.flush()
    return inst


def test_usd_holding_alpha_computed_no_guard(session: Session, user: User) -> None:
    """A USD holding no longer raises (the old INR guard is gone): cashflows are
    INR-normalised, so alpha is INR-vs-INR. $1000@80 → ₹80k in, worth ₹120k (50%);
    the INR index doubled (100%) → alpha ≈ −0.5. fx_staleness 0, fx_unavailable 0."""
    _usd_holding(session, user.id)
    session.add(
        FxRateQuote(
            date=_AS_OF, from_currency="USD", to_currency="INR", rate=Decimal("80"), source="seed"
        )
    )
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")
    session.flush()

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.portfolio_value_paise == 150_000 * 80  # USD value at the as-of rate, in INR
    assert perf.portfolio_xirr is not None and abs(perf.portfolio_xirr - 0.5) < 0.001
    assert perf.benchmark_xirr is not None and abs(perf.benchmark_xirr - 1.0) < 0.001
    assert perf.alpha is not None and abs(perf.alpha - (-0.5)) < 0.001
    assert perf.fx_unavailable_count == 0
    assert perf.fx_staleness_days == 0


def test_usd_holding_without_fx_rates_values_at_the_stamped_rate(
    session: Session, user: User
) -> None:
    """No fx_rates cached: the book carries the trade's stamped rate (80), so the USD holding is
    sourced and valued, not flagged unavailable, and nothing raises (ADR-0022 rule 5)."""
    _usd_holding(session, user.id)
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")
    session.flush()

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.fx_unavailable_count == 0
    assert perf.portfolio_value_paise == 150_000 * 80
    assert perf.portfolio_xirr is not None and abs(perf.portfolio_xirr - 0.5) < 0.001
    assert perf.alpha is not None
    assert perf.fx_staleness_days is None  # no cached rate to be stale


def test_holding_the_book_cannot_value_is_flagged_not_raised(session: Session, user: User) -> None:
    """Free units and no price anywhere: excluded from the sourced set (so no cashflows),
    flagged via fx_unavailable_count, and no exception."""
    inst = _instrument(session, user.id, current_nav=None)
    _txn(session, user.id, inst.id, txn_type="bonus", units=Decimal("10"), amount_paise=0)
    b = _benchmark(session)
    _nav(session, b.id, _BUY_ON, "100")
    _nav(session, b.id, _AS_OF, "200")
    session.flush()

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=_AS_OF)

    assert perf.fx_unavailable_count == 1
    assert perf.benchmark_unavailable_reason == "no_portfolio_cashflows"
    assert perf.alpha is None
    assert perf.nav_staleness_days is None


def test_short_duration_portfolio_suppresses_benchmark_alpha(session: Session, user: User) -> None:
    """ADR-0018 rule 5: Cashflow duration < 365d suppresses benchmark alpha."""
    as_of = date(2026, 4, 1)
    bought_on = date(2026, 1, 1)  # 90 days before as_of
    inst = _instrument(session, user.id, current_nav=Decimal("150"))
    _txn(
        session,
        user.id,
        inst.id,
        txn_type="buy",
        units=Decimal("10"),
        amount_paise=100_000,
        price=Decimal("100"),
        on=bought_on,
    )
    b = _benchmark(session)
    _nav(session, b.id, bought_on, "100")
    _nav(session, b.id, as_of, "200")
    session.flush()

    perf = compute_portfolio_performance(session, user_id=user.id, benchmark_id=b.id, as_of=as_of)

    assert perf.portfolio_xirr is None
    assert perf.benchmark_xirr is None
    assert perf.alpha is None
    assert perf.benchmark_unavailable_reason == "duration_too_short"
    assert perf.portfolio_value_paise == 150_000
    assert perf.benchmark_value_paise == 200_000
