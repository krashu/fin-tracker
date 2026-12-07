"""The price sync end to end (ADR-0022): the real ``sync_prices``, the real readers and the real
create route, with fake providers, a fake FX feed and a fake clock. No server, no network.

The unit tests pin each rule alone (``test_price_sync``, ``test_price_book``,
``test_price_scheduler``, ``test_fx_service``). These three tests prove the pieces work together:

1. one sync turns flat trade-priced history into real history, and holdings, the chart and net
   worth agree on every position (rules 4, 5, 7 and 16);
2. an app that was off three weeks stamps a new USD trade with that day's rate, catches up every
   session, and backfills funds added while a run was in flight (rules 6, 9, 10, 13 and 14);
3. a first USD trade after a sync on an empty ``fx_rates`` table is stamped (rules 6 and 11).

The world is a file database, because scenario 2 runs the scheduler's worker thread next to the
request thread. June 2026 is in EDT: Sat 2026-06-06 and Sat 2026-06-27 are weekends.
"""

from __future__ import annotations

import asyncio
import threading
import time as wall
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_fx_fetcher, get_price_scheduler
from app.core import clock
from app.core.db import get_db, make_engine
from app.core.security import ACCESS_COOKIE_NAME, create_access_token
from app.main import app
from app.models import (
    Base,
    Benchmark,
    FxRateQuote,
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    MarketPriceHistory,
    User,
)
from app.services.fx_service import FxRefreshResult, refresh_fx_rates
from app.services.holdings_service import compute_holdings
from app.services.market_pricing import (
    AmfiBulkClient,
    HostGate,
    PricePoint,
    default_host_policies,
    resolve_price_key,
)
from app.services.market_pricing.scheduler import PriceScheduler
from app.services.market_pricing.sessions import (
    AMFI,
    NSE,
    calendar_for,
    latest_session,
    session_on_or_before,
)
from app.services.market_pricing.store import get_instrument
from app.services.market_pricing.sync import (
    PriceSources,
    SyncResult,
    clear_rate_limit_stops,
    sync_prices,
)
from app.services.net_worth_service import compute_net_worth_timeline
from app.services.portfolio_analytics_service import (
    get_or_compute_portfolio_timeseries,
    invalidate_portfolio_cache,
)
from tests.price_fakes import FakeProvider, SimClock

SAT_MORNING = datetime(2026, 6, 27, 6, 0)  # 11:30 IST: every feed has published Fri 06-26
THREE_WEEKS_EARLIER = datetime(2026, 6, 6, 6, 0)  # the same hour, Sat 06-06: Fri 06-05 is newest
HISTORY_START = date(2026, 5, 1)  # the first close the fake upstreams hold
FX_URL = "https://fx.test/v2"
ORIGIN = "http://localhost:3000"
MUTUAL_FUND = {"asset_class": "indian_mf", "exchange": "MFCentral"}
US_ETF = {"asset_class": "us_etf", "exchange": "NASDAQ"}

ISIN_A = "INF209KA12Z1"
ISIN_B = "INF179K01YV8"
ISIN_C = "INF846K01DP8"
BENCHMARK_CODE = "120716"


@pytest.fixture(autouse=True)
def _no_host_stops() -> Iterator[None]:
    clear_rate_limit_stops()
    yield
    clear_rate_limit_stops()


def fx(day: date) -> Decimal:
    """The fake FX feed's USD to INR rate on ``day``: a distinct value for every date."""
    return Decimal("80.00") + Decimal((day - date(2026, 1, 1)).days) / 100


def worth(units: str, close_micros: int, fx_rate: Decimal = Decimal(1)) -> int:
    """The paise value of ``units`` at a close, worked from the feed's own numbers."""
    value = Decimal(units) * Decimal(close_micros) / 10_000 * fx_rate * 100
    return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))


def expected_sessions(price_key: str, since: date, now: datetime) -> list[date]:
    """Every session of the key's calendar from ``since`` to the newest one published at ``now``."""
    cal = calendar_for(resolve_price_key(price_key))
    last = latest_session(cal, now)
    days = (since + timedelta(days=n) for n in range((last - since).days + 1))
    return [d for d in days if session_on_or_before(cal, d) == d]


@dataclass(frozen=True)
class Held:
    symbol: str
    instrument_id: int
    account_id: int


@dataclass(frozen=True)
class Feed:
    price_key: str
    provider: FakeProvider
    symbol: str  # the provider's own name for the key
    base: int  # rupees or dollars
    salt: int


class World:
    """One user, one file database, the fake feeds, and the real code on top."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
        self.engine = make_engine(f"sqlite:///{tmp_path / 'e2e.db'}")
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        with self.factory() as session:
            user = User(id=uuid.uuid4())
            session.add(user)
            session.commit()
            self.user_id = user.id

        # The access token's expiry is checked against the real clock, so mint it before the
        # fake one is installed.
        self.client = TestClient(app, headers={"origin": ORIGIN})
        self.client.cookies.set(ACCESS_COOKIE_NAME, create_access_token(self.user_id))
        self.sim = SimClock(now)
        monkeypatch.setattr(clock, "utcnow", self.utc)

        self.yahoo = FakeProvider("yahoo")
        self.mfapi = FakeProvider("mfapi")
        self.funds: dict[str, str] = {}  # ISIN to scheme code, as NAVAll lists them
        self.feeds: list[Feed] = []
        self.fx_requests: list[tuple[str, str]] = []
        gate = HostGate(
            default_host_policies(),
            monotonic=self.sim.monotonic,
            sleep=self.sim.sleep,
            rng=lambda: 0.0,
        )
        self.sources = PriceSources(
            yahoo=self.yahoo,
            mfapi=self.mfapi,
            amfi=AmfiBulkClient(
                httpx.Client(transport=httpx.MockTransport(self._navall)),
                ("https://amfi.test/NAVAll.txt",),
                monotonic=self.sim.monotonic,
            ),
            fx_client=httpx.Client(transport=httpx.MockTransport(self._fx)),
            fx_base_url=FX_URL,
            gate=gate,
        )
        app.dependency_overrides[get_db] = self._get_db
        app.dependency_overrides[get_fx_fetcher] = lambda: self._fetch_fx

    def close(self) -> None:
        for dependency in (get_db, get_fx_fetcher, get_price_scheduler):
            app.dependency_overrides.pop(dependency, None)
        self.client.close()
        self.engine.dispose()

    def utc(self) -> datetime:
        return self.sim.now.replace(tzinfo=UTC)

    def today(self) -> date:
        return clock.today()

    # -- the fake upstreams ---------------------------------------------------

    def _get_db(self) -> Iterator[object]:
        session = self.factory()
        try:
            yield session
        finally:
            session.close()

    def _fx(self, request: httpx.Request) -> httpx.Response:
        start, end = request.url.params["from"], request.url.params["to"]
        self.fx_requests.append((start, end))
        day, stop = date.fromisoformat(start), date.fromisoformat(end)
        items = []
        while day <= stop:
            if day.weekday() < 5:  # Frankfurter publishes business days only
                items.append(
                    {"date": day.isoformat(), "base": "USD", "quote": "INR", "rate": float(fx(day))}
                )
            day += timedelta(days=1)
        return httpx.Response(200, json=items)

    def _fetch_fx(self, session, start: date, end: date) -> FxRefreshResult:  # noqa: ANN001
        """The route's ``FxFetcher``: the real fetch against the fake FX feed."""
        return refresh_fx_rates(
            session, client=self.sources.fx_client, base_url=FX_URL, start=start, end=end
        )

    def _navall(self, request: httpx.Request) -> httpx.Response:
        listed = latest_session(AMFI, self.sim.now).strftime("%d-%b-%Y")
        rows = [
            f"{code};{isin};-;Fund {code};10.0000;{listed}" for isin, code in self.funds.items()
        ]
        header = (
            "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;"
            "Scheme Name;Net Asset Value;Date"
        )
        return httpx.Response(200, text="\n".join([header, *rows]) + "\n")

    def feed(self, price_key: str, base: int) -> None:
        """Register an upstream that holds a close for every session of the key's calendar."""
        resolved = resolve_price_key(price_key)
        assert resolved.provider_symbol is not None
        provider = self.mfapi if resolved.source == "mfapi" else self.yahoo
        salt = len(self.feeds) * 211
        self.feeds.append(Feed(price_key, provider, resolved.provider_symbol, base, salt))

    def fund(self, isin: str, code: str, base: int) -> None:
        """A mutual fund that NAVAll lists under ``isin`` and mfapi serves under ``code``."""
        self.funds[isin] = code
        self.feed(f"AMFI:{code}", base)

    def publish(self) -> None:
        """Give every upstream the closes it holds at the fake clock's instant."""
        for feed in self.feeds:
            feed.provider.series[feed.symbol] = [
                PricePoint(day, self._close(feed, day))
                for day in expected_sessions(feed.price_key, HISTORY_START, self.sim.now)
            ]

    @staticmethod
    def _close(feed: Feed, day: date) -> int:
        """A close that differs from every neighbouring day, in micros (four decimals)."""
        return feed.base * 10_000 + ((day.toordinal() * 7919 + feed.salt) % 400) * 100

    def last_close(self, feed_symbol: str) -> int:
        provider = self.mfapi if feed_symbol in self.funds.values() else self.yahoo
        return provider.series[feed_symbol][-1].nav_micros

    # -- the user's data ------------------------------------------------------

    def instrument(self, symbol: str, **fields) -> int:
        fields.setdefault("asset_class", "indian_equity")
        fields.setdefault("exchange", "NSE")
        fields.setdefault("currency", "USD" if fields["asset_class"].startswith("us_") else "INR")
        with self.factory() as session:
            inst = Instrument(user_id=self.user_id, symbol=symbol, name=f"{symbol} name", **fields)
            session.add(inst)
            session.commit()
            return inst.id

    def account(self, name: str) -> int:
        with self.factory() as session:
            acc = InvestmentAccount(
                user_id=self.user_id,
                name=name,
                account_type="manual",
                provider="manual",
                external_account_ref=name,
                currency="INR",
                is_active=True,
            )
            session.add(acc)
            session.commit()
            return acc.id

    def hold(
        self, symbol: str, bought: date, units: str, price: str, fx_stamp: str = "1", **fields
    ) -> Held:
        """An instrument bought once, in an account of its own (so a chart can scope to it)."""
        instrument_id = self.instrument(symbol, **fields)
        account_id = self.account(symbol)
        with self.factory() as session:
            session.add(
                InvestmentTransaction(
                    user_id=self.user_id,
                    account_id=account_id,
                    instrument_id=instrument_id,
                    date=bought,
                    transaction_type="buy",
                    units=Decimal(units),
                    price_per_unit_native=Decimal(price),
                    amount_native_paise=int(Decimal(units) * Decimal(price) * 100),
                    fees_native_paise=0,
                    fx_rate_to_inr=Decimal(fx_stamp),
                )
            )
            session.commit()
        return Held(symbol, instrument_id, account_id)

    def post_buy(self, held: Held, on: date, units: str, price: str) -> httpx.Response:
        """A buy through ``POST /api/v1/investment-transactions``, which stamps its FX rate."""
        return self.client.post(
            "/api/v1/investment-transactions",
            json={
                "date": on.isoformat(),
                "instrument_id": held.instrument_id,
                "account_id": held.account_id,
                "transaction_type": "buy",
                "units": units,
                "price_per_unit_native": price,
                "amount_native_paise": int(Decimal(units) * Decimal(price) * 100),
            },
        )

    def sync(self, trigger: str = "slot", **kwargs) -> SyncResult:
        return sync_prices(
            trigger=trigger,  # ty: ignore[invalid-argument-type]
            session_factory=self.factory,
            sources=self.sources,
            now=self.sim,
            **kwargs,
        )

    # -- reading the store ----------------------------------------------------

    def stored(self, price_key: str) -> list[date]:
        with self.factory() as session:
            market = get_instrument(session, price_key)
            assert market is not None, f"{price_key} was never fetched"
            return list(
                session.scalars(
                    select(MarketPriceHistory.nav_date)
                    .where(MarketPriceHistory.instrument_id == market.id)
                    .order_by(MarketPriceHistory.nav_date)
                )
            )

    def fx_dates(self) -> list[date]:
        with self.factory() as session:
            return list(session.scalars(select(FxRateQuote.date).order_by(FxRateQuote.date)))

    def stamp(self, transaction_id: int) -> Decimal:
        with self.factory() as session:
            txn = session.get(InvestmentTransaction, transaction_id)
            assert txn is not None
            return txn.fx_rate_to_inr


@pytest.fixture
def world_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[datetime], World]]:
    made: list[World] = []

    def make(now: datetime) -> World:
        made.append(World(tmp_path, monkeypatch, now))
        return made[-1]

    yield make
    for world in made:
        world.close()


# ---------------------------------------------------------------------------
# 1. One sync makes history real, and the readers agree
# ---------------------------------------------------------------------------


def test_one_sync_makes_history_real_and_the_readers_agree(world_at) -> None:  # noqa: ANN001
    world = world_at(SAT_MORNING)
    uid = world.user_id
    today = world.today()
    assert today == date(2026, 6, 27)
    world.fund(ISIN_A, "100001", base=50)
    world.feed("NSE:RELIANCE", base=1200)
    world.feed("NASDAQ:QQQ", base=450)
    world.feed(f"AMFI:{BENCHMARK_CODE}", base=180)
    world.publish()

    fund = world.hold("HDFCNIFTY", date(2026, 5, 18), "100", "50", isin=ISIN_A, **MUTUAL_FUND)
    share = world.hold("RELIANCE", date(2026, 5, 19), "10", "1200")
    etf = world.hold("QQQ", date(2026, 5, 20), "3", "450", fx_stamp="79.5", **US_ETF)
    fd = world.hold(
        "SBIFD",
        date(2026, 5, 21),
        "1",
        "100000",
        asset_class="fd",
        exchange="OTHER",
        pricing_mode="manual",
        current_nav=Decimal("105000"),
        nav_updated_at=datetime(2026, 6, 1),
    )
    with world.factory() as session:
        session.add(Benchmark(name="Nifty 50 fund", kind="index_fund", amfi_code=BENCHMARK_CODE))
        session.commit()
    positions = {  # symbol: (where it is held, its bucket in net worth)
        fund.symbol: (fund, "indian_mf_paise"),
        share.symbol: (share, "indian_equity_paise"),
        etf.symbol: (etf, "us_equity_paise"),
        fd.symbol: (fd, "debt_fd_paise"),
    }
    bench_key = f"AMFI:{BENCHMARK_CODE}"

    def chart(session, scope: Held | None, benchmark_key: str | None = None):  # noqa: ANN001
        series = get_or_compute_portfolio_timeseries(
            session,
            uid,
            scope_type="account" if scope else "all",
            scope_id=scope.account_id if scope else None,
            to_date=today,
            benchmark_key=benchmark_key,
        )
        assert series.points[-1].date == today
        return series

    # Before the sync nothing is stored: a market position stays at its trade price, flat.
    invalidate_portfolio_cache(uid)
    with world.factory() as session:
        flat = chart(session, share).points
    assert len({p.portfolio_value_paise for p in flat}) == 1

    result = world.sync("slot")

    assert result.outcome == "ok"
    for key in (ISIN_A, "NSE:RELIANCE", "NASDAQ:QQQ", bench_key):
        assert world.stored(key) == expected_sessions(key, HISTORY_START, world.sim.now)

    with world.factory() as session:
        total_chart = chart(session, None, bench_key)
        net_worth = compute_net_worth_timeline(
            session, user_id=uid, range_str="1M", as_of=today
        ).points[-1]
        holdings = {h.symbol: h for h in compute_holdings(session, user_id=uid, as_of=today)}
        per_position_chart = {sym: chart(session, held) for sym, (held, _) in positions.items()}

    # History moves with the closes, for the whole portfolio, each market position and the
    # benchmark leg.
    assert len({p.portfolio_value_paise for p in total_chart.points}) > 10
    assert len({p.twr_index_micros for p in total_chart.points}) > 10
    assert (
        len({p.benchmark_value_paise for p in total_chart.points if p.benchmark_value_paise}) > 10
    )
    for symbol in (fund.symbol, share.symbol, etf.symbol):
        assert len({p.portfolio_value_paise for p in per_position_chart[symbol].points}) > 5

    # Each position, and the total, is one number in holdings, the chart and net worth, and it
    # is the number worked from the feeds' own last close and last rate.
    friday_fx = fx(session_on_or_before(NSE, today))
    expected = {
        fund.symbol: worth("100", world.last_close("100001")),
        share.symbol: worth("10", world.last_close("RELIANCE.NS")),
        etf.symbol: worth("3", world.last_close("QQQ"), friday_fx),
        fd.symbol: worth("1", 105_000 * 10_000),
    }
    for symbol, (_, bucket) in positions.items():
        value = holdings[symbol].current_value_inr_paise
        assert value == expected[symbol], symbol
        assert value == per_position_chart[symbol].points[-1].portfolio_value_paise, symbol
        assert value == getattr(net_worth, bucket), symbol
    total = sum(expected.values())
    assert sum(h.current_value_inr_paise or 0 for h in holdings.values()) == total
    assert total_chart.points[-1].portfolio_value_paise == total
    assert (
        net_worth.indian_mf_paise
        + net_worth.indian_equity_paise
        + net_worth.us_equity_paise
        + net_worth.debt_fd_paise
        + net_worth.gold_paise
    ) == total

    assert {s: h.price_source for s, h in holdings.items()} == {
        fund.symbol: "market",
        share.symbol: "market",
        etf.symbol: "market",
        fd.symbol: "manual",
    }


# ---------------------------------------------------------------------------
# 2. The app was off three weeks, then started to add trades
# ---------------------------------------------------------------------------


class GatedSync:
    """The scheduler's ``run``: the real sync, held open after it returns until released.

    The first run is held, so it is in flight (the scheduler is running) while the test adds
    trades. It has already read the instruments by then, as a real run would have.
    """

    def __init__(self, world: World) -> None:
        self.world = world
        self.calls: list[str] = []
        self.results: list[SyncResult] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, *, trigger: str, stop: threading.Event | None = None) -> SyncResult:
        self.calls.append(trigger)
        result = self.world.sync(trigger, stop=stop)
        self.results.append(result)
        if len(self.calls) == 1:
            self.entered.set()
            assert self.release.wait(10), "the held run was never released"
        return result


async def eventually(check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = wall.monotonic() + timeout
    while not check():
        assert wall.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def test_off_three_weeks_then_a_stamped_trade_a_catch_up_and_a_coalesced_follow_up(
    world_at,  # noqa: ANN001
) -> None:
    world = world_at(THREE_WEEKS_EARLIER)
    world.fund(ISIN_A, "100001", base=50)
    world.feed("NSE:RELIANCE", base=1200)
    world.feed("NASDAQ:QQQ", base=450)
    world.feed("INDEX:NSEI", base=24_000)
    world.publish()
    world.hold("HDFCNIFTY", date(2026, 5, 4), "100", "50", isin=ISIN_A, **MUTUAL_FUND)
    world.hold("RELIANCE", date(2026, 5, 5), "10", "1200")
    etf = world.hold("QQQ", date(2026, 5, 6), "3", "450", fx_stamp="79.5", **US_ETF)
    keys = [ISIN_A, "NSE:RELIANCE", "NASDAQ:QQQ", "INDEX:NSEI"]

    # The store as the app left it: closes and FX up to D.
    assert world.sync("slot").outcome == "ok"
    d = date(2026, 6, 5)
    assert [world.stored(key)[-1] for key in keys] == [d] * len(keys)
    assert world.fx_dates()[-1] == d

    # Three weeks pass. A USD trade dated yesterday is stamped with yesterday's rate: the
    # cached rate is three weeks old, so the route fetches before it stamps.
    world.sim.advance(days=21)
    world.publish()
    yesterday = world.today() - timedelta(days=1)
    assert yesterday == date(2026, 6, 26)
    resp = world.post_buy(etf, yesterday, "2", "460")
    assert resp.status_code == 201, resp.text
    trade_id = resp.json()["id"]
    assert world.stamp(trade_id) == fx(yesterday)
    assert world.stamp(trade_id) != fx(d)

    # The boot catch-up stores every closed session of the 21 days, for every key, and leaves
    # the stamp as it was (ADR-0016).
    caught_up = world.sync("boot")
    assert caught_up.outcome == "ok"
    for key in keys:
        stored = world.stored(key)
        assert stored == expected_sessions(key, HISTORY_START, world.sim.now), key
        assert [day for day in stored if day > d] == expected_sessions(
            key, d + timedelta(days=1), world.sim.now
        )
    assert world.stamp(trade_id) == fx(yesterday)

    # Two funds are added while a run is in flight, each with a nudge. The run in flight has
    # already planned without them; one follow-up run backfills both.
    world.fund(ISIN_B, "100002", base=80)
    world.fund(ISIN_C, "100003", base=120)
    world.publish()
    run = GatedSync(world)
    scheduler = PriceScheduler(
        mode="auto",
        refresh_at=time(10, 30),
        run=run,
        session_factory=world.factory,
        now=world.utc,
        boot_delay=0.01,
        follow_up_delay=0.05,
    )
    app.dependency_overrides[get_price_scheduler] = lambda: scheduler
    task = asyncio.create_task(scheduler.serve())
    try:
        await asyncio.sleep(0.15)
        assert run.calls == []  # the catch-up above is a good run since the latest slot

        scheduler.request("manual")
        await eventually(run.entered.is_set)
        new_funds = []
        for isin, symbol in ((ISIN_B, "FUNDB"), (ISIN_C, "FUNDC")):
            instrument_id = world.instrument(symbol, isin=isin, **MUTUAL_FUND)
            new = Held(symbol, instrument_id, etf.account_id)
            posted = await asyncio.to_thread(world.post_buy, new, yesterday, "10", "80")
            assert posted.status_code == 201, posted.text
            new_funds.append(isin)
        assert scheduler.state().running is True
        run.release.set()

        await eventually(lambda: len(run.results) == 2)
        await eventually(lambda: not scheduler.state().running)
        await asyncio.sleep(0.15)  # a second follow-up, if one were owed, would start by now
        assert run.calls == ["manual", "nudge"]
        assert run.results[0].keys_fetched == 0
        assert run.results[1].keys_fetched == 2
        for isin in new_funds:
            assert world.stored(isin) == expected_sessions(isin, HISTORY_START, world.sim.now)
    finally:
        run.release.set()
        scheduler.stop()
        await asyncio.wait_for(task, 5)


# ---------------------------------------------------------------------------
# 3. An empty fx_rates table
# ---------------------------------------------------------------------------


def test_first_usd_trade_after_a_sync_on_an_empty_fx_table(world_at) -> None:  # noqa: ANN001
    world = world_at(SAT_MORNING)
    world.feed("INDEX:NSEI", base=24_000)
    world.publish()
    etf = Held(
        "QQQ",
        world.instrument("QQQ", **US_ETF),
        world.account("Brokerage"),
    )
    assert world.fx_dates() == []

    assert world.sync("slot").outcome == "ok"

    friday = date(2026, 6, 26)
    assert world.fx_dates()[-1] == friday
    asked = len(world.fx_requests)
    resp = world.post_buy(etf, friday, "2", "460")
    assert resp.status_code == 201, resp.text
    assert world.stamp(resp.json()["id"]) == fx(friday)
    assert len(world.fx_requests) == asked  # the sync had already fetched the date
