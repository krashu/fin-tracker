"""PriceBook: one per-unit value for an instrument on a day (ADR-0022 rules 4 and 5)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
import structlog.testing
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import FxRateQuote, Instrument, InvestmentAccount, InvestmentTransaction, User
from app.models.account import CurrencyStr
from app.models.investment_transaction import InvestmentTxnTypeStr
from app.services.holdings_service import compute_holdings
from app.services.market_pricing import (
    PriceBook,
    PricePoint,
    daily_by_key,
    ensure_instrument,
    upsert_prices,
)
from app.services.net_worth_service import compute_net_worth_timeline
from app.services.portfolio_analytics_service import (
    get_or_compute_portfolio_timeseries,
    invalidate_portfolio_cache,
)

# 2026-03-06 is a Friday, so the 7th and 8th are the weekend.
START = date(2026, 3, 1)
END = date(2026, 3, 10)


def _account(session: Session, user_id: uuid.UUID, ref: str = "A1") -> InvestmentAccount:
    acc = InvestmentAccount(
        user_id=user_id,
        name=f"Broker {ref}",
        account_type="demat",
        provider="zerodha",
        external_account_ref=ref,
        currency="INR",
    )
    session.add(acc)
    session.flush()
    return acc


def _instrument(
    session: Session,
    user_id: uuid.UUID,
    symbol: str,
    *,
    asset_class: str = "indian_equity",
    exchange: str = "NSE",
    currency: CurrencyStr = "INR",
    mode: str | None = None,
    nav: str | None = None,
    nav_on: date | None = None,
) -> Instrument:
    inst = Instrument(
        user_id=user_id,
        symbol=symbol,
        name=symbol,
        asset_class=asset_class,
        exchange=exchange,
        currency=currency,
        current_nav=Decimal(nav) if nav is not None else None,
        nav_updated_at=datetime(nav_on.year, nav_on.month, nav_on.day) if nav_on else None,
    )
    if mode is not None:
        inst.pricing_mode = mode  # ty: ignore[invalid-assignment]
    session.add(inst)
    session.flush()
    return inst


def _txn(
    session: Session,
    acc: InvestmentAccount,
    inst: Instrument,
    day: date,
    kind: InvestmentTxnTypeStr,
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
            fees_native_paise=0,
            fx_rate_to_inr=Decimal(fx),
        )
    )
    session.flush()


def _closes(session: Session, key: str, closes: dict[date, int]) -> None:
    mi = ensure_instrument(session, key)
    upsert_prices(session, mi.id, [PricePoint(d, micros) for d, micros in closes.items()])


def _fx(session: Session, rates: dict[date, str]) -> None:
    for day, rate in rates.items():
        session.add(
            FxRateQuote(
                date=day, from_currency="USD", to_currency="INR", rate=Decimal(rate), source="t"
            )
        )
    session.flush()


def _book(session: Session, user: User, *insts: Instrument, start=START, end=END) -> PriceBook:
    return PriceBook.load(session, user_id=user.id, instruments=insts, start=start, end=end)


def test_source_order(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    tcs = _instrument(session, user.id, "TCS", nav="120", nav_on=date(2026, 3, 3))
    _txn(session, acc, tcs, date(2026, 3, 1), "buy", "10", 100_000)  # 100.00 a unit
    _closes(session, "NSE:TCS", {date(2026, 3, 5): 150_0000})
    # Manual mode ignores the store even though it holds a close.
    infy = _instrument(session, user.id, "INFY", mode="manual", nav="130", nav_on=date(2026, 3, 4))
    _txn(session, acc, infy, date(2026, 3, 1), "buy", "10", 90_000)  # 90.00 a unit
    _closes(session, "NSE:INFY", {date(2026, 3, 2): 999_0000})
    book = _book(session, user, tcs, infy)

    trade = book.value_on(tcs.id, date(2026, 3, 2))
    assert trade is not None
    assert (trade.source, trade.price_native, trade.as_of) == ("trade", Decimal(100), START)

    manual = book.value_on(tcs.id, date(2026, 3, 4))
    assert manual is not None
    assert (manual.source, manual.price_native, manual.as_of) == (
        "manual",
        Decimal(120),
        date(2026, 3, 3),
    )

    market = book.value_on(tcs.id, date(2026, 3, 5))
    assert market is not None
    assert (market.source, market.price_native, market.as_of) == (
        "market",
        Decimal(150),
        date(2026, 3, 5),
    )
    carried = book.value_on(tcs.id, date(2026, 3, 9))
    assert carried is not None
    assert (carried.price_native, carried.as_of) == (Decimal(150), date(2026, 3, 5))
    assert market.fx_to_inr == Decimal(1)
    assert market.price_inr == Decimal(150)

    # The close on the 2nd never shows: trade price until the valuation date, then manual.
    before_manual = book.value_on(infy.id, date(2026, 3, 3))
    after_manual = book.value_on(infy.id, date(2026, 3, 10))
    assert before_manual is not None and after_manual is not None
    assert (before_manual.source, before_manual.price_native) == ("trade", Decimal(90))
    assert (after_manual.source, after_manual.price_native) == ("manual", Decimal(130))
    assert book.latest(tcs.id) == book.value_on(tcs.id, END)


def test_store_wins_over_newer_manual_valuation(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    tcs = _instrument(session, user.id, "TCS", nav="120", nav_on=date(2026, 3, 8))
    _txn(session, acc, tcs, date(2026, 3, 1), "buy", "10", 100_000)
    _closes(session, "NSE:TCS", {date(2026, 3, 5): 150_0000})
    book = _book(session, user, tcs)

    v = book.value_on(tcs.id, date(2026, 3, 9))
    assert v is not None
    assert (v.source, v.price_native, v.as_of) == ("market", Decimal(150), date(2026, 3, 5))


def test_manual_valuation_applies_from_its_date(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    fd = _instrument(
        session, user.id, "BONDX", asset_class="bond", nav="120", nav_on=date(2026, 3, 4)
    )
    _txn(session, acc, fd, date(2026, 3, 1), "buy", "10", 100_000)
    book = _book(session, user, fd)

    assert fd.pricing_mode == "manual"
    day_before = book.value_on(fd.id, date(2026, 3, 3))
    on_day = book.value_on(fd.id, date(2026, 3, 4))
    later = book.value_on(fd.id, END)
    assert day_before is not None and on_day is not None and later is not None
    assert (day_before.source, day_before.price_native) == ("trade", Decimal(100))
    assert (on_day.source, on_day.price_native, on_day.as_of) == (
        "manual",
        Decimal(120),
        date(2026, 3, 4),
    )
    assert (later.source, later.price_native) == ("manual", Decimal(120))


def test_nav_without_valuation_date_is_not_a_manual_valuation(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    fd = _instrument(session, user.id, "BONDX", asset_class="bond", nav="120")
    _txn(session, acc, fd, date(2026, 3, 1), "buy", "10", 100_000)

    v = _book(session, user, fd).value_on(fd.id, END)
    assert v is not None
    assert (v.source, v.price_native) == ("trade", Decimal(100))


def test_fx_from_fx_rates(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    aapl = _instrument(
        session, user.id, "AAPL", asset_class="us_equity", exchange="NASDAQ", currency="USD"
    )
    _txn(session, acc, aapl, date(2026, 3, 1), "buy", "1", 18_000, fx="79")
    _closes(session, "NASDAQ:AAPL", {date(2026, 3, 1): 180_0000, date(2026, 3, 6): 200_0000})
    _fx(session, {date(2026, 3, 3): "80", date(2026, 3, 6): "80.5"})
    book = _book(session, user, aapl)

    # Before the first stored rate: the rate stamped on the newest trade up to that day.
    first = book.value_on(aapl.id, date(2026, 3, 2))
    assert first is not None
    assert (first.currency, first.price_native, first.fx_to_inr) == ("USD", Decimal(180), 79)
    assert first.price_inr == Decimal(180 * 79)

    mid = book.value_on(aapl.id, date(2026, 3, 4))
    assert mid is not None
    assert mid.fx_to_inr == Decimal(80)

    # Sunday: Friday's close at Friday's rate.
    sunday = book.value_on(aapl.id, date(2026, 3, 8))
    assert sunday is not None
    assert (sunday.price_native, sunday.fx_to_inr, sunday.as_of) == (
        Decimal(200),
        Decimal("80.5"),
        date(2026, 3, 6),
    )
    assert sunday.price_inr == Decimal("16100")

    # A window that starts after the stored rows still reads the rate and close before it.
    late = _book(session, user, aapl, start=date(2026, 3, 8), end=date(2026, 3, 9))
    v = late.value_on(aapl.id, date(2026, 3, 9))
    assert v is not None
    assert (v.price_native, v.fx_to_inr) == (Decimal(200), Decimal("80.5"))


def test_usd_value_without_any_fx_returns_none(session: Session, user: User) -> None:
    aapl = _instrument(
        session, user.id, "AAPL", asset_class="us_equity", exchange="NASDAQ", currency="USD"
    )
    _closes(session, "NASDAQ:AAPL", {date(2026, 3, 1): 180_0000})

    assert _book(session, user, aapl).value_on(aapl.id, date(2026, 3, 2)) is None


def test_usd_trade_price_uses_day_fx_not_stamped_fx(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    aapl = _instrument(
        session, user.id, "AAPL", asset_class="us_equity", exchange="NASDAQ", currency="USD"
    )
    _txn(session, acc, aapl, date(2026, 3, 1), "buy", "10", 200_000, fx="79")
    _fx(session, {date(2026, 3, 2): "82"})

    v = _book(session, user, aapl).value_on(aapl.id, date(2026, 3, 3))
    assert v is not None
    assert (v.source, v.price_native, v.fx_to_inr) == ("trade", Decimal(200), Decimal(82))
    assert v.price_inr == Decimal(16400)


def test_bonus_scales_trade_price(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    a = _instrument(session, user.id, "AAA", mode="manual")
    _txn(session, acc, a, date(2026, 3, 1), "buy", "10", 100_000)
    _txn(session, acc, a, date(2026, 3, 3), "bonus", "10", 0)
    # The priced trade was struck after the bonus, so it alone sets the price.
    b = _instrument(session, user.id, "BBB", mode="manual")
    _txn(session, acc, b, date(2026, 3, 1), "buy", "10", 100_000)
    _txn(session, acc, b, date(2026, 3, 5), "buy", "5", 30_000)
    _txn(session, acc, b, date(2026, 3, 5), "bonus", "5", 0)
    book = _book(session, user, a, b)

    before = book.value_on(a.id, date(2026, 3, 2))
    after = book.value_on(a.id, date(2026, 3, 3))
    assert before is not None and after is not None
    assert before.price_native == Decimal(100)
    assert (after.price_native, after.as_of) == (Decimal(50), START)

    same_day = book.value_on(b.id, date(2026, 3, 5))
    assert same_day is not None
    assert (same_day.price_native, same_day.as_of) == (Decimal(60), date(2026, 3, 5))


def test_no_price_returns_none(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    bare = _instrument(session, user.id, "TCS")
    only_dividend = _instrument(session, user.id, "INFY", mode="manual")
    _txn(session, acc, only_dividend, date(2026, 3, 1), "dividend", "0", 5_000)
    book = _book(session, user, bare, only_dividend)

    assert book.value_on(bare.id, END) is None
    assert book.value_on(only_dividend.id, END) is None
    assert book.latest(bare.id) is None
    assert book.value_on(10_000, END) is None  # not loaded


def test_other_users_transactions_are_ignored(session: Session, user: User) -> None:
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()
    mine = _instrument(session, user.id, "TCS", mode="manual")
    theirs = _instrument(session, other.id, "TCS", mode="manual")
    _txn(session, _account(session, other.id), theirs, date(2026, 3, 1), "buy", "10", 500_000)

    book = _book(session, user, mine, theirs)

    assert book.value_on(mine.id, END) is None
    assert book.value_on(theirs.id, END) is None


def test_trades_across_accounts_set_one_price(session: Session, user: User) -> None:
    a1 = _account(session, user.id, "A1")
    a2 = _account(session, user.id, "A2")
    inst = _instrument(session, user.id, "TCS", mode="manual")
    _txn(session, a1, inst, date(2026, 3, 2), "buy", "10", 100_000)
    _txn(session, a2, inst, date(2026, 3, 2), "buy", "30", 360_000)

    v = _book(session, user, inst).value_on(inst.id, END)
    assert v is not None
    assert v.price_native == Decimal(115)  # (1000 + 3600) / 40 units


def test_daily_by_key_filled_and_observed(session: Session) -> None:
    _closes(
        session,
        "NSE:TCS",
        {date(2026, 3, 5): 140_0000, date(2026, 3, 6): 150_0000, date(2026, 3, 9): 160_0000},
    )

    filled = daily_by_key(session, "NSE:TCS", date(2026, 3, 7), date(2026, 3, 10))
    assert filled == [
        (date(2026, 3, 7), Decimal("150.0000")),
        (date(2026, 3, 8), Decimal("150.0000")),
        (date(2026, 3, 9), Decimal("160.0000")),
        (date(2026, 3, 10), Decimal("160.0000")),
    ]
    observed = daily_by_key(
        session, "NSE:TCS", date(2026, 3, 6), date(2026, 3, 10), observed_only=True
    )
    assert observed == [
        (date(2026, 3, 6), Decimal("150.0000")),
        (date(2026, 3, 9), Decimal("160.0000")),
    ]
    assert daily_by_key(session, "NSE:NOPE", START, END) == []
    assert daily_by_key(session, "not a key", START, END, observed_only=True) == []


def test_value_on_outside_window_raises(session: Session, user: User) -> None:
    inst = _instrument(session, user.id, "TCS")
    book = _book(session, user, inst)

    with pytest.raises(ValueError):
        book.value_on(inst.id, date(2026, 2, 28))
    with pytest.raises(ValueError):
        book.value_on(inst.id, date(2026, 3, 11))
    with pytest.raises(ValueError):
        _book(session, user, inst, start=END, end=START)


def test_load_query_count_is_bounded(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    insts = []
    for symbol in ("AAA", "BBB", "CCC"):
        inst = _instrument(session, user.id, symbol)
        _txn(session, acc, inst, date(2026, 1, 1), "buy", "10", 100_000)
        _closes(session, f"NSE:{symbol}", {date(2026, 1, 5): 100_0000, date(2026, 2, 5): 110_0000})
        insts.append(inst)
    aapl = _instrument(
        session, user.id, "AAPL", asset_class="us_equity", exchange="NASDAQ", currency="USD"
    )
    _txn(session, acc, aapl, date(2026, 1, 1), "buy", "1", 18_000, fx="79")
    _fx(session, {date(2026, 1, 2): "80"})
    insts.append(aapl)
    session.commit()

    statements: list[str] = []
    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", lambda *a: statements.append(a[2]))
    book = PriceBook.load(
        session, user_id=user.id, instruments=insts, start=date(2026, 1, 3), end=date(2026, 12, 31)
    )
    loaded = len(statements)
    for offset in range(0, 363):
        day = date.fromordinal(date(2026, 1, 3).toordinal() + offset)
        for inst in insts:
            book.value_on(inst.id, day)

    assert loaded <= 4 + 2 * 3  # four reads plus at most a seed seek per market instrument
    assert len(statements) == loaded


def test_holdings_twr_net_worth_agree(session: Session, user: User) -> None:
    """ADR-0022 rule 7: holdings, the last chart point and net worth value each position alike."""
    invalidate_portfolio_cache(user.id)
    day = date(2026, 3, 10)
    acc = _account(session, user.id)
    # Market: stored closes, 100 units at the 9th's 112.50.
    fund = _instrument(
        session,
        user.id,
        "INF879O01027",
        asset_class="indian_mf",
        exchange="MFCentral",
    )
    _txn(session, acc, fund, date(2026, 3, 1), "buy", "100", 1_000_000)
    _closes(session, "INF879O01027", {date(2026, 3, 5): 110_0000, date(2026, 3, 9): 112_5000})
    # Trade-priced: no closes, a $200 buy stamped at 79 and valued at the stored rates (83.5).
    aapl = _instrument(
        session, user.id, "AAPL", asset_class="us_equity", exchange="NASDAQ", currency="USD"
    )
    _txn(session, acc, aapl, date(2026, 3, 1), "buy", "10", 200_000, fx="79")
    _fx(session, {date(2026, 3, 2): "82", date(2026, 3, 8): "83.5"})
    # A bonus halves the trade price: 20 units at 50.
    infy = _instrument(session, user.id, "INFY", mode="manual")
    _txn(session, acc, infy, date(2026, 3, 1), "buy", "10", 100_000)
    _txn(session, acc, infy, date(2026, 3, 3), "bonus", "10", 0)
    # Bought, sold out, archived: no units, no value anywhere.
    gone = _instrument(session, user.id, "GONE", mode="manual")
    _txn(session, acc, gone, date(2026, 3, 1), "buy", "10", 50_000)
    _txn(session, acc, gone, date(2026, 3, 4), "sell", "10", 60_000)
    gone.archived_at = datetime(2026, 3, 5)
    session.flush()

    holdings = {h.symbol: h for h in compute_holdings(session, user_id=user.id, as_of=day)}
    assert set(holdings) == {"INF879O01027", "AAPL", "INFY"}
    assert holdings["INF879O01027"].current_value_inr_paise == 1_125_000
    assert holdings["AAPL"].current_value_inr_paise == 200_000 * 835 // 10
    assert holdings["INFY"].current_value_inr_paise == 100_000
    holdings_total = sum(h.current_value_inr_paise or 0 for h in holdings.values())

    series = get_or_compute_portfolio_timeseries(session, user.id, to_date=day, benchmark_key=None)
    chart_total = series.points[-1].portfolio_value_paise
    assert series.points[-1].date == day

    last = compute_net_worth_timeline(session, user_id=user.id, range_str="1M", as_of=day).points[
        -1
    ]
    net_worth_total = (
        last.indian_equity_paise
        + last.indian_mf_paise
        + last.us_equity_paise
        + last.debt_fd_paise
        + last.gold_paise
    )

    assert holdings_total == chart_total == net_worth_total


@pytest.mark.parametrize(
    ("units", "close_micros", "fx", "inr_paise"),
    [
        ("3", 2_133_350, "84.25", 5_392_042),  # holdings rounded $640.005 to cents first: 5,392,000
        ("1", 1_874_250, "83.5", 1_564_999),  # $187.425 at 83.5
    ],
)
def test_usd_sub_cent_close_agrees_exactly(
    session: Session, user: User, units: str, close_micros: int, fx: str, inr_paise: int
) -> None:
    """ADR-0022 rule 7 for a USD position: no tolerance, because each reader rounds the same way."""
    invalidate_portfolio_cache(user.id)  # the chart cache is keyed by user, and tests share one
    day = date(2026, 3, 10)
    acc = _account(session, user.id)
    aapl = _instrument(
        session, user.id, "AAPL", asset_class="us_equity", exchange="NASDAQ", currency="USD"
    )
    _txn(session, acc, aapl, date(2026, 3, 1), "buy", units, 20_000, fx="79")
    _closes(session, "NASDAQ:AAPL", {date(2026, 3, 9): close_micros})
    _fx(session, {date(2026, 3, 2): fx})

    (holding,) = compute_holdings(session, user_id=user.id, as_of=day)
    series = get_or_compute_portfolio_timeseries(session, user.id, to_date=day, benchmark_key=None)
    last = compute_net_worth_timeline(session, user_id=user.id, range_str="1M", as_of=day).points[
        -1
    ]

    assert series.points[-1].date == day
    assert holding.current_value_inr_paise is not None
    assert series.points[-1].portfolio_value_paise == holding.current_value_inr_paise
    assert last.us_equity_paise == holding.current_value_inr_paise
    assert holding.current_value_inr_paise == inr_paise


def test_unvalued_position_is_logged_once_in_each_sweep(session: Session, user: User) -> None:
    """A position the book cannot value counts as 0, and each sweep logs it once, no amounts."""
    invalidate_portfolio_cache(user.id)
    day = date(2026, 3, 10)
    acc = _account(session, user.id)
    fund = _instrument(session, user.id, "FD1", mode="manual")
    _txn(session, acc, fund, date(2026, 3, 1), "buy", "10", 100_000)
    # Only free units: nothing to take a trade price from, and manual mode skips the store.
    bonus_only = _instrument(session, user.id, "BONUS", mode="manual")
    _txn(session, acc, bonus_only, date(2026, 3, 2), "bonus", "5", 0)

    with structlog.testing.capture_logs() as logs:
        series = get_or_compute_portfolio_timeseries(
            session, user.id, to_date=day, benchmark_key=None
        )
        last = compute_net_worth_timeline(
            session, user_id=user.id, range_str="1M", as_of=day
        ).points[-1]

    assert series.points[-1].portfolio_value_paise == 100_000
    assert last.debt_fd_paise + last.indian_equity_paise == 100_000
    missing = [e for e in logs if e["event"] == "valuation_missing"]
    assert len(missing) == 2  # one per sweep, not one per day
    assert {frozenset(e) for e in missing} == {
        frozenset({"event", "log_level", "instrument_id", "day"})
    }
    assert {e["instrument_id"] for e in missing} == {bonus_only.id}


def test_buy_dated_after_the_valuation_day_is_in_no_reader(session: Session, user: User) -> None:
    """Holdings, the chart and net worth all leave a buy dated tomorrow out (rule 7)."""
    invalidate_portfolio_cache(user.id)
    day = date(2026, 3, 10)
    acc = _account(session, user.id)
    fund = _instrument(session, user.id, "FD1", mode="manual", nav="120", nav_on=date(2026, 3, 2))
    _txn(session, acc, fund, date(2026, 3, 1), "buy", "10", 100_000)
    _txn(session, acc, fund, date(2026, 3, 11), "buy", "5", 60_000)  # tomorrow
    # Only a future buy: not held yet.
    later = _instrument(session, user.id, "LATER", mode="manual", nav="50", nav_on=date(2026, 3, 2))
    _txn(session, acc, later, date(2026, 3, 11), "buy", "4", 20_000)

    holdings = compute_holdings(session, user_id=user.id, as_of=day)
    series = get_or_compute_portfolio_timeseries(session, user.id, to_date=day, benchmark_key=None)
    last = compute_net_worth_timeline(session, user_id=user.id, range_str="1M", as_of=day).points[
        -1
    ]

    assert [(h.symbol, h.net_units) for h in holdings] == [("FD1", Decimal(10))]
    assert holdings[0].current_value_inr_paise == 120_000
    assert series.points[-1].portfolio_value_paise == 120_000
    assert last.indian_equity_paise == 120_000
