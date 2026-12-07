"""The price sync: which keys it tracks and which are due (ADR-0022 rules 8, 9 and 10), and the
run itself (rules 1, 9 to 13 and 16).

June 2026 is in EDT: Mon 2026-06-22 ... Fri 2026-06-26, Sat 06-27, Sun 06-28.
"""

from __future__ import annotations

import sqlite3
import ssl
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import BUSINESS_TZ
from app.core.db import make_engine
from app.models import (
    Benchmark,
    FxRateQuote,
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    MarketInstrument,
    MarketPriceHistory,
    PriceSyncRun,
    User,
)
from app.models.base import Base
from app.models.instrument import AssetClassStr, ExchangeStr, PricingModeStr
from app.models.investment_transaction import InvestmentTxnTypeStr
from app.models.market_pricing import PriceSyncTriggerStr
from app.parsers import AmfiNavRow
from app.services.market_pricing import (
    AmfiBulkClient,
    FetchResult,
    HostGate,
    HostPolicy,
    PricePoint,
    RateLimited,
    TransientUpstreamError,
    apply_fetch_result,
    default_host_policies,
)
from app.services.market_pricing.store import ensure_instrument, get_instrument, upsert_prices
from app.services.market_pricing.sync import (
    BACKFILL_CAP,
    DueKey,
    KeyRole,
    KeyState,
    PriceSources,
    SyncResult,
    TrackedKey,
    _amfi_pace,
    attempt_for,
    clear_rate_limit_stops,
    due,
    key_states,
    sync_prices,
    tracked_keys,
)
from app.services.market_pricing.version import prices_version
from tests.price_fakes import FakeProvider, SimClock

PREV_FRI = date(2026, 6, 19)
MON, TUE, WED, THU, FRI, SAT, SUN = (
    date(2026, 6, 22),
    date(2026, 6, 23),
    date(2026, 6, 24),
    date(2026, 6, 25),
    date(2026, 6, 26),
    date(2026, 6, 27),
    date(2026, 6, 28),
)
NEXT_MON = date(2026, 6, 29)
NEXT_TUE = NEXT_MON + timedelta(days=1)
NEXT_WED = NEXT_MON + timedelta(days=2)

INF_ISIN = "INF209KA12Z1"


def ist(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=BUSINESS_TZ)


# ---------------------------------------------------------------------------
# tracked_keys (rule 8)
# ---------------------------------------------------------------------------


def _account(session: Session, user_id: uuid.UUID) -> int:
    acc = InvestmentAccount(
        user_id=user_id,
        name="Portfolio",
        account_type="manual",
        provider="manual",
        external_account_ref="default",
        currency="INR",
        is_active=True,
    )
    session.add(acc)
    session.flush()
    return acc.id


def _instrument(
    session: Session,
    user_id: uuid.UUID,
    *,
    symbol: str,
    asset_class: AssetClassStr = "indian_equity",
    exchange: ExchangeStr = "NSE",
    isin: str | None = None,
    amfi_code: str | None = None,
    pricing_mode: PricingModeStr | None = None,
    archived_at: datetime | None = None,
) -> Instrument:
    extra = {"pricing_mode": pricing_mode} if pricing_mode else {}
    inst = Instrument(
        user_id=user_id,
        symbol=symbol,
        name=f"{symbol} name",
        asset_class=asset_class,
        currency="USD" if asset_class.startswith("us_") else "INR",
        exchange=exchange,
        isin=isin,
        amfi_code=amfi_code,
        archived_at=archived_at,
        **extra,
    )
    session.add(inst)
    session.flush()
    return inst


def _txn(
    session: Session,
    inst: Instrument,
    txn_type: InvestmentTxnTypeStr,
    units: str,
    on: date,
    *,
    account_id: int,
) -> None:
    session.add(
        InvestmentTransaction(
            user_id=inst.user_id,
            account_id=account_id,
            instrument_id=inst.id,
            date=on,
            transaction_type=txn_type,
            units=Decimal(units),
            amount_native_paise=0,
            fees_native_paise=0,
            fx_rate_to_inr=Decimal("1"),
        )
    )
    session.flush()


def _benchmark(session: Session, amfi_code: str, *, archived: bool = False) -> Benchmark:
    b = Benchmark(
        name=f"Bench {amfi_code}",
        kind="index_fund",
        amfi_code=amfi_code,
        currency="INR",
        archived_at=datetime(2026, 1, 1) if archived else None,
    )
    session.add(b)
    session.flush()
    return b


def _by_key(keys: list[TrackedKey]) -> dict[str, TrackedKey]:
    out = {k.price_key: k for k in keys}
    assert len(out) == len(keys), "one TrackedKey per price key"
    return out


def test_tracked_keys(session: Session, user: User) -> None:
    acc = _account(session, user.id)

    mf = _instrument(
        session, user.id, symbol="HDFCNIFTY", asset_class="indian_mf", exchange="MFCentral",
        isin=INF_ISIN,
    )  # fmt: skip
    _txn(session, mf, "buy", "10", date(2025, 1, 10), account_id=acc)

    sold = _instrument(session, user.id, symbol="TCS")
    _txn(session, sold, "buy", "5", date(2025, 2, 3), account_id=acc)
    _txn(session, sold, "sell", "5", date(2025, 8, 20), account_id=acc)

    fd = _instrument(session, user.id, symbol="SBIFD", asset_class="fd", exchange="OTHER")
    _txn(session, fd, "buy", "1", date(2025, 3, 1), account_id=acc)

    manual_share = _instrument(session, user.id, symbol="INFY", pricing_mode="manual")
    _txn(session, manual_share, "buy", "2", date(2025, 3, 1), account_id=acc)

    _instrument(session, user.id, symbol="RELIANCE")  # market, no transactions

    archived = _instrument(
        session, user.id, symbol="WIPRO", archived_at=datetime(2025, 12, 1)
    )  # fmt: skip
    _txn(session, archived, "buy", "3", date(2025, 4, 1), account_id=acc)
    _txn(session, archived, "sell", "3", date(2025, 6, 1), account_id=acc)

    no_key = _instrument(
        session, user.id, symbol="MYSTERY", asset_class="indian_mf", exchange="MFCentral"
    )
    _txn(session, no_key, "buy", "1", date(2025, 4, 1), account_id=acc)

    keys = _by_key(tracked_keys(session))

    assert keys[INF_ISIN] == TrackedKey(INF_ISIN, "open", None)
    assert keys["NSE:TCS"] == TrackedKey("NSE:TCS", "closed", date(2025, 8, 20))
    assert keys["NSE:WIPRO"] == TrackedKey("NSE:WIPRO", "closed", date(2025, 6, 1))
    for absent in ("NSE:INFY", "NSE:RELIANCE", "NSE:SBIFD"):
        assert absent not in keys
    # The only other key is the fallback index (no benchmark exists here).
    assert set(keys) == {INF_ISIN, "NSE:TCS", "NSE:WIPRO", "INDEX:NSEI"}


def test_tracked_keys_same_isin_across_users_is_one_open_key(session: Session, user: User) -> None:
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()
    acc_a = _account(session, user.id)
    acc_b = _account(session, other.id)

    held = _instrument(
        session, user.id, symbol="HDFCNIFTY", asset_class="indian_mf", exchange="MFCentral",
        isin=INF_ISIN,
    )  # fmt: skip
    _txn(session, held, "buy", "10", date(2025, 1, 10), account_id=acc_a)
    gone = _instrument(
        session, other.id, symbol="HDFCNIFTY", asset_class="indian_mf", exchange="MFCentral",
        isin=INF_ISIN,
    )  # fmt: skip
    _txn(session, gone, "buy", "4", date(2025, 1, 10), account_id=acc_b)
    _txn(session, gone, "sell", "4", date(2025, 9, 1), account_id=acc_b)

    keys = [k for k in tracked_keys(session) if k.price_key == INF_ISIN]
    assert keys == [TrackedKey(INF_ISIN, "open", None)]


def test_tracked_keys_closed_activity_is_newest_over_instruments(
    session: Session, user: User
) -> None:
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()
    acc_a = _account(session, user.id)
    acc_b = _account(session, other.id)
    for owner, acc, sell_day in ((user, acc_a, date(2025, 6, 1)), (other, acc_b, date(2025, 9, 9))):
        inst = _instrument(session, owner.id, symbol="TCS")
        _txn(session, inst, "buy", "1", date(2025, 1, 1), account_id=acc)
        _txn(session, inst, "sell", "1", sell_day, account_id=acc)

    assert [k for k in tracked_keys(session) if k.price_key == "NSE:TCS"] == [
        TrackedKey("NSE:TCS", "closed", date(2025, 9, 9))
    ]


def test_tracked_keys_units_follow_unit_sign(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    inst = _instrument(session, user.id, symbol="TCS")
    _txn(session, inst, "buy", "10", date(2025, 1, 1), account_id=acc)
    _txn(session, inst, "bonus", "2", date(2025, 2, 1), account_id=acc)
    _txn(session, inst, "dividend", "99", date(2025, 3, 1), account_id=acc)  # no units effect
    _txn(session, inst, "sell", "12", date(2025, 4, 1), account_id=acc)
    assert _by_key(tracked_keys(session))["NSE:TCS"].role == "closed"

    _txn(session, inst, "sip", "0.5", date(2025, 5, 1), account_id=acc)
    assert _by_key(tracked_keys(session))["NSE:TCS"] == TrackedKey("NSE:TCS", "open", None)


def test_tracked_keys_benchmarks(session: Session, user: User) -> None:
    assert [k.price_key for k in tracked_keys(session)] == ["INDEX:NSEI"]
    assert tracked_keys(session)[0].role == "benchmark"

    _benchmark(session, "120716")
    _benchmark(session, "999999", archived=True)
    keys = _by_key(tracked_keys(session))
    assert keys == {"AMFI:120716": TrackedKey("AMFI:120716", "benchmark", None)}


def test_tracked_keys_archived_benchmark_alone_keeps_the_index(session: Session) -> None:
    _benchmark(session, "999999", archived=True)
    assert tracked_keys(session) == [TrackedKey("INDEX:NSEI", "benchmark", None)]


def test_tracked_keys_role_precedence(session: Session, user: User) -> None:
    acc = _account(session, user.id)
    _benchmark(session, "120716")
    # An open holding of the benchmark scheme: open beats benchmark.
    held = _instrument(
        session, user.id, symbol="NIFTYFUND", asset_class="indian_mf", exchange="MFCentral",
        amfi_code="120716",
    )  # fmt: skip
    _txn(session, held, "buy", "10", date(2025, 1, 10), account_id=acc)
    assert _by_key(tracked_keys(session))["AMFI:120716"] == TrackedKey("AMFI:120716", "open", None)


def test_tracked_keys_closed_holding_of_a_benchmark_is_a_benchmark(
    session: Session, user: User
) -> None:
    acc = _account(session, user.id)
    _benchmark(session, "120716")
    gone = _instrument(
        session, user.id, symbol="NIFTYFUND", asset_class="indian_mf", exchange="MFCentral",
        amfi_code="120716",
    )  # fmt: skip
    _txn(session, gone, "buy", "10", date(2025, 1, 10), account_id=acc)
    _txn(session, gone, "sell", "10", date(2025, 6, 10), account_id=acc)
    assert _by_key(tracked_keys(session))["AMFI:120716"] == TrackedKey(
        "AMFI:120716", "benchmark", None
    )


def test_tracked_keys_query_count_is_fixed(session: Session, user: User) -> None:
    from sqlalchemy import event

    acc = _account(session, user.id)
    _benchmark(session, "120716")

    def count_for(n: int) -> int:
        for i in range(n):
            inst = _instrument(session, user.id, symbol=f"SYM{n}X{i}")
            _txn(session, inst, "buy", "1", date(2025, 1, 1), account_id=acc)
        statements: list[str] = []

        def on_execute(_conn, _cur, statement, *_args):  # noqa: ANN001, ANN202
            statements.append(statement)

        bind = session.get_bind()
        event.listen(bind, "before_cursor_execute", on_execute)
        try:
            tracked_keys(session)
        finally:
            event.remove(bind, "before_cursor_execute", on_execute)
        return len(statements)

    assert count_for(2) == count_for(12)


# ---------------------------------------------------------------------------
# key_states
# ---------------------------------------------------------------------------


def test_key_states(session: Session) -> None:
    new = TrackedKey("NSE:NEWCO", "open", None)
    stored = TrackedKey("NSE:TCS", "open", None)
    dead = TrackedKey("NSE:GONE", "closed", date(2025, 1, 1))

    tcs = ensure_instrument(session, "NSE:TCS")
    upsert_prices(
        session,
        tcs.id,
        [PricePoint(date(2026, 6, 19), 3_000_000), PricePoint(date(2026, 6, 23), 3_100_000)],
    )
    tcs.last_attempt_for = date(2026, 6, 23)
    gone = ensure_instrument(session, "NSE:GONE")
    gone.upstream_dead = True
    session.flush()

    states = {s.key.price_key: s for s in key_states(session, [new, stored, dead])}

    assert states["NSE:NEWCO"] == KeyState(new, None, None, False)
    assert states["NSE:TCS"] == KeyState(stored, date(2026, 6, 23), date(2026, 6, 23), False)
    assert states["NSE:GONE"] == KeyState(dead, None, None, True)
    assert get_instrument(session, "NSE:NEWCO") is None  # reading creates no row


# ---------------------------------------------------------------------------
# due (rules 9 and 10)
# ---------------------------------------------------------------------------


def _state(
    key: str,
    *,
    role: KeyRole = "open",
    latest: date | None = None,
    attempt: date | None = None,
    dead: bool = False,
    last_activity: date | None = None,
) -> KeyState:
    return KeyState(TrackedKey(key, role, last_activity), latest, attempt, dead)


# (state, now, expected session_date or None when not due)
_DUE_CASES = [
    pytest.param(_state("NSE:TCS", latest=TUE), ist(WED, 16), WED, id="refresh-button-after-close"),
    pytest.param(
        _state("NSE:TCS", latest=TUE), ist(WED, 15, 30), None, id="before-publish-nothing-new"
    ),
    pytest.param(_state("NSE:TCS", latest=WED), ist(WED, 20), None, id="up-to-date"),
    # A holiday is not retried once its deadline has passed and the attempt was recorded.
    pytest.param(
        _state("NSE:TCS", latest=TUE, attempt=WED), ist(WED, 20), None, id="holiday-marked"
    ),
    pytest.param(
        _state("NSE:TCS", latest=TUE, attempt=None), ist(WED, 17), WED, id="holiday-not-yet-marked"
    ),
    pytest.param(
        _state("NSE:TCS", latest=TUE, attempt=TUE), ist(WED, 17), WED, id="older-attempt-retried"
    ),
    # US: at 08:00 IST on Tuesday the Monday session is the target.
    pytest.param(_state("NASDAQ:AAPL", latest=MON), ist(TUE, 8), None, id="us-already-have-monday"),
    pytest.param(
        _state("NASDAQ:AAPL", latest=PREV_FRI, attempt=MON), ist(TUE, 8), None, id="us-attempted"
    ),
    pytest.param(_state("NASDAQ:AAPL", latest=PREV_FRI), ist(TUE, 8), MON, id="us-missing-monday"),
    # AMFI publishes at 21:00: the morning run targets the previous evening's NAV.
    pytest.param(
        _state("AMFI:120716", latest=date(2026, 6, 18)),
        ist(MON, 11),
        PREV_FRI,
        id="amfi-morning-takes-friday",
    ),
    pytest.param(
        _state("AMFI:120716", latest=PREV_FRI), ist(MON, 20), None, id="amfi-not-yet-published"
    ),
    # A closed position is due only up to its last activity.
    pytest.param(
        _state("NSE:TCS", role="closed", latest=WED, last_activity=WED),
        ist(NEXT_MON, 16),
        None,
        id="closed-complete",
    ),
    pytest.param(
        _state("NSE:TCS", role="closed", latest=TUE, last_activity=WED),
        ist(NEXT_MON, 16),
        WED,
        id="closed-due-up-to-last-activity",
    ),
    pytest.param(
        _state("NSE:TCS", role="closed", latest=THU, last_activity=SUN),
        ist(NEXT_MON, 16),
        FRI,
        id="closed-sunday-activity-targets-friday",
    ),
    pytest.param(
        _state("NSE:TCS", role="closed", latest=PREV_FRI, last_activity=date(2026, 6, 1)),
        ist(NEXT_MON, 16),
        None,
        id="closed-long-ago",
    ),
    pytest.param(
        _state("NSE:TCS", role="closed", latest=None, last_activity=WED),
        ist(NEXT_MON, 16),
        WED,
        id="closed-backfill-up-to-last-activity",
    ),
    # An open key with no stored close is a backfill, due at the latest session.
    pytest.param(_state("NSE:TCS", latest=None), ist(WED, 20), WED, id="backfill"),
    pytest.param(
        _state("NSE:TCS", latest=None, attempt=WED), ist(WED, 20), None, id="backfill-attempted"
    ),
    pytest.param(_state("NSE:TCS", latest=None, dead=True), ist(WED, 20), None, id="dead"),
]


@pytest.mark.parametrize(("state", "now", "expected"), _DUE_CASES)
def test_due_rules(state: KeyState, now: datetime, expected: date | None) -> None:
    plan = due([state], now)
    if expected is None:
        assert plan.keys == []
        assert plan.capped is False
        return
    assert plan.keys == [DueKey(state, expected, backfill=state.latest_close is None)]


@pytest.mark.parametrize(
    ("price_key", "session", "newest", "now", "expected"),
    [
        # NSE holiday: S = Wed, newest = Tue.
        ("NSE:TCS", WED, TUE, ist(WED, 19), WED),
        ("NSE:TCS", WED, TUE, ist(WED, 16), None),
        ("NSE:TCS", WED, WED, ist(WED, 16), WED),  # got the close: marked at once
        ("NSE:TCS", WED, THU, ist(WED, 16), WED),  # newer than S counts too
        ("NSE:TCS", WED, None, ist(WED, 16), None),
        ("NSE:TCS", WED, None, ist(WED, 18), WED),  # exactly at the deadline
        # An evening MF run does not mark an unpublished session.
        ("AMFI:120716", MON, PREV_FRI, ist(MON, 22), None),
        ("AMFI:120716", MON, PREV_FRI, ist(TUE, 10, 30), MON),
        ("AMFI:120716", MON, MON, ist(MON, 22), MON),
        # US deadline: 06:00 IST on S+1.
        ("NASDAQ:AAPL", MON, PREV_FRI, ist(TUE, 5), None),
        ("NASDAQ:AAPL", MON, PREV_FRI, ist(TUE, 6), MON),
        ("YAHOO:BRK-B", MON, PREV_FRI, ist(TUE, 7), MON),
    ],
)
def test_attempt_for(
    price_key: str, session: date, newest: date | None, now: datetime, expected: date | None
) -> None:
    assert attempt_for(price_key, session, newest, now) == expected


def test_attempt_for_accepts_naive_utc_now() -> None:
    # 2026-06-24 13:00 UTC is 18:30 IST, after the NSE deadline for Wed.
    assert attempt_for("NSE:TCS", WED, TUE, datetime(2026, 6, 24, 13, 0)) == WED
    assert attempt_for("NSE:TCS", WED, TUE, datetime(2026, 6, 24, 11, 0, tzinfo=UTC)) is None


# ---------------------------------------------------------------------------
# cap and order (rule 10)
# ---------------------------------------------------------------------------

_NOW = ist(WED, 20)


def _cap_states() -> list[KeyState]:
    out = [
        # Two refresh keys (open), one date behind.
        _state("NSE:REFA", latest=TUE),
        _state("NSE:REFB", latest=MON),
    ]
    out += [_state(f"NSE:OPEN{i}", latest=None) for i in (3, 1, 2)]
    out += [_state(f"AMFI:12071{i}", role="benchmark", latest=None) for i in (7, 6)]
    out += [
        _state(f"NSE:OLD{i}", role="closed", latest=None, last_activity=date(2026, 6, 1))
        for i in (1, 2)
    ]
    return out


def test_backfill_cap_and_order() -> None:
    plan = due(_cap_states(), _NOW, cap=4)

    assert [d.state.key.price_key for d in plan.keys] == [
        "NSE:REFA",
        "NSE:REFB",
        "NSE:OPEN1",
        "NSE:OPEN2",
        "NSE:OPEN3",
        "AMFI:120716",
    ]
    assert [d.backfill for d in plan.keys] == [False, False, True, True, True, True]
    assert plan.capped is True

    everything = due(_cap_states(), _NOW, cap=10)
    assert [d.state.key.price_key for d in everything.keys] == [
        "NSE:REFA",
        "NSE:REFB",
        "NSE:OPEN1",
        "NSE:OPEN2",
        "NSE:OPEN3",
        "AMFI:120716",
        "AMFI:120717",
        "NSE:OLD1",
        "NSE:OLD2",
    ]
    assert everything.capped is False


def test_cap_defaults_to_backfill_cap() -> None:
    states = [_state(f"NSE:K{i:03d}", latest=None) for i in range(BACKFILL_CAP + 3)]
    plan = due(states, _NOW)
    assert len(plan.keys) == BACKFILL_CAP
    assert plan.capped is True


def test_refresh_keys_are_never_capped() -> None:
    states = [_state(f"NSE:K{i:03d}", latest=TUE) for i in range(6)]
    plan = due(states, _NOW, cap=1)
    assert len(plan.keys) == 6
    assert plan.capped is False


def test_dead_keys_are_not_due_and_use_no_cap_slot() -> None:
    states = [
        _state("NSE:DEAD1", latest=None, dead=True),
        _state("NSE:DEAD2", latest=None, dead=True),
        _state("NSE:LIVE1", latest=None),
        _state("NSE:LIVE2", latest=None),
    ]
    plan = due(states, _NOW, cap=2)
    assert [d.state.key.price_key for d in plan.keys] == ["NSE:LIVE1", "NSE:LIVE2"]
    assert plan.capped is False


# ---------------------------------------------------------------------------
# sync_prices (rules 1, 9 to 13 and 16)
# ---------------------------------------------------------------------------

SAT_MORNING = datetime(2026, 6, 27, 6, 0)  # 11:30 IST: NSE and AMFI have published Fri
FRI_EVENING = datetime(2026, 6, 26, 16, 0)  # 21:30 IST: AMFI has just published Fri
ISIN_A = "INF209KA12Z1"
ISIN_B = "INF179K01YV8"
NAVALL_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;"
    "Scheme Name;Net Asset Value;Date"
)


def navall(*rows: str) -> str:
    return "\n".join([NAVALL_HEADER, *rows]) + "\n"


def pt(day: date, price: int = 100) -> PricePoint:
    return PricePoint(day, price * 10_000)


@pytest.fixture(autouse=True)
def _no_host_stops() -> Iterator[None]:
    clear_rate_limit_stops()
    yield
    clear_rate_limit_stops()


class Rig:
    """Everything ``sync_prices`` talks to, faked: providers, AMFI file, FX feed, clock, gate."""

    def __init__(self, session: Session, now: datetime = SAT_MORNING) -> None:
        self.session = session
        self.clock = SimClock(now)
        self.yahoo = FakeProvider("yahoo")
        self.mfapi = FakeProvider("mfapi")
        self.body: str | None = None  # the NAVAll file; None means AMFI answers 503
        self.amfi_status = 200
        self.amfi_requests = 0
        self.fx_requests: list[tuple[str, str, int]] = []  # from, to, yahoo calls so far
        gate = HostGate(
            default_host_policies(),
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            rng=lambda: 0.0,
        )
        self.sources = PriceSources(
            yahoo=self.yahoo,
            mfapi=self.mfapi,
            amfi=AmfiBulkClient(
                httpx.Client(transport=httpx.MockTransport(self._amfi)),
                ("https://amfi.test/NAVAll.txt",),
                monotonic=self.clock.monotonic,
            ),
            fx_client=httpx.Client(transport=httpx.MockTransport(self._fx)),
            fx_base_url="https://fx.test/v2",
            gate=gate,
        )
        user = User(id=uuid.uuid4())
        session.add(user)
        session.flush()
        self.user_id = user.id
        self.account = _account(session, user.id)
        # Without a benchmark the sync tracks INDEX:NSEI; give it a current close so it is
        # never due and tests see only the keys they add.
        seed_close(session, "INDEX:NSEI", FRI)
        session.commit()

    def _amfi(self, request: httpx.Request) -> httpx.Response:
        self.amfi_requests += 1
        if self.body is None:
            return httpx.Response(503)
        return httpx.Response(self.amfi_status, text=self.body)

    def _fx(self, request: httpx.Request) -> httpx.Response:
        start = request.url.params["from"]
        end = request.url.params["to"]
        self.fx_requests.append((start, end, len(self.yahoo.calls)))
        day, stop = date.fromisoformat(start), date.fromisoformat(end)
        items = []
        while day <= stop:
            if day.weekday() < 5:
                items.append({"date": day.isoformat(), "base": "USD", "quote": "INR", "rate": 83.5})
            day += timedelta(days=1)
        return httpx.Response(200, json=items)

    def hold(
        self,
        symbol: str,
        *,
        isin: str | None = None,
        amfi_code: str | None = None,
        usd: bool = False,
        bought: date = date(2026, 1, 5),
    ) -> Instrument:
        user_id = self.user_id
        if isin or amfi_code:
            inst = _instrument(
                self.session, user_id, symbol=symbol, asset_class="indian_mf",
                exchange="MFCentral", isin=isin, amfi_code=amfi_code,
            )  # fmt: skip
        elif usd:
            inst = _instrument(
                self.session, user_id, symbol=symbol, asset_class="us_equity", exchange="NASDAQ"
            )
        else:
            inst = _instrument(self.session, user_id, symbol=symbol)
        _txn(self.session, inst, "buy", "10", bought, account_id=self.account)
        self.session.commit()
        return inst

    def run(
        self,
        trigger: PriceSyncTriggerStr = "slot",
        *,
        stop: threading.Event | None = None,
        cap: int = BACKFILL_CAP,
    ) -> SyncResult:
        return sync_prices(
            trigger=trigger,
            session_factory=lambda: nullcontext(self.session),
            sources=self.sources,
            stop=stop,
            now=self.clock,
            cap=cap,
        )


def seed_close(session: Session, key: str, day: date, price: int = 100) -> None:
    inst = ensure_instrument(session, key)
    upsert_prices(session, inst.id, [pt(day, price)])


def closes(session: Session, key: str) -> list[date]:
    inst = get_instrument(session, key)
    assert inst is not None
    return list(
        session.scalars(
            select(MarketPriceHistory.nav_date)
            .where(MarketPriceHistory.instrument_id == inst.id)
            .order_by(MarketPriceHistory.nav_date)
        )
    )


def market_row(session: Session, key: str) -> MarketInstrument:
    row = get_instrument(session, key)
    assert row is not None
    session.refresh(row)
    return row


@pytest.fixture
def rig(session: Session) -> Rig:
    return Rig(session)


def test_sync_writes_no_instrument_nav(rig: Rig, session: Session) -> None:
    inst = rig.hold("AAA")
    inst.current_nav = Decimal("12.5")
    inst.nav_updated_at = datetime(2026, 1, 1)
    session.commit()
    rig.yahoo.series["AAA.NS"] = [pt(THU, 101), pt(FRI, 102)]

    result = rig.run()

    assert closes(session, "NSE:AAA") == [THU, FRI]
    session.refresh(inst)
    assert inst.current_nav == Decimal("12.5")
    assert inst.nav_updated_at == datetime(2026, 1, 1)
    assert result.outcome == "ok"


def test_gap_fill_after_week_off(rig: Rig, session: Session) -> None:
    rig.hold("AAA")
    rig.hold("FUND", amfi_code="119551")
    seed_close(session, "NSE:AAA", PREV_FRI)
    seed_close(session, "AMFI:119551", PREV_FRI)
    session.commit()
    rig.yahoo.series["AAA.NS"] = [pt(PREV_FRI), pt(MON), pt(FRI)]
    rig.mfapi.series["119551"] = [pt(PREV_FRI), pt(MON), pt(THU), pt(FRI)]

    result = rig.run()

    overlap_start = PREV_FRI - timedelta(days=5)
    assert rig.yahoo.calls == [("AAA.NS", overlap_start)]
    assert rig.mfapi.calls == [("119551", overlap_start)]  # a multi-session gap skips the bulk
    assert rig.amfi_requests == 0
    assert closes(session, "NSE:AAA") == [PREV_FRI, MON, FRI]
    assert closes(session, "AMFI:119551") == [PREV_FRI, MON, THU, FRI]
    assert result.keys_fetched == 2


def test_amfi_bulk_path(rig: Rig, session: Session) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.hold("FUNDB", isin=ISIN_B)
    rig.hold("FUNDC", amfi_code="119551")
    for key in (ISIN_A, ISIN_B, "AMFI:119551"):
        seed_close(session, key, THU)
    session.commit()
    rig.body = navall(
        f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026",
        f"100002;{ISIN_B};-;Fund B;45.0000;26-Jun-2026",
        "119551;-;-;Fund C;7.5000;26-Jun-2026",
    )

    result = rig.run()

    assert rig.amfi_requests == 1
    assert rig.mfapi.calls == []
    for key in (ISIN_A, ISIN_B, "AMFI:119551"):
        assert closes(session, key) == [THU, FRI]
        assert market_row(session, key).last_attempt_for == FRI
    inst = get_instrument(session, ISIN_A)
    assert inst is not None
    assert (
        session.scalar(
            select(MarketPriceHistory.nav_micros).where(
                MarketPriceHistory.instrument_id == inst.id, MarketPriceHistory.nav_date == FRI
            )
        )
        == 123_456
    )
    assert market_row(session, ISIN_A).provider_symbol == "100001"
    assert (result.keys_fetched, result.rows_written) == (3, 3)


def test_evening_run_does_not_mark_unpublished_mf_session(session: Session) -> None:
    rig = Rig(session, FRI_EVENING)
    rig.hold("FUNDA", isin=ISIN_A)
    seed_close(session, ISIN_A, THU)
    session.commit()
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;100.0000;25-Jun-2026")  # Fri not in the file yet

    result = rig.run()

    assert rig.amfi_requests == 1
    assert closes(session, ISIN_A) == [THU]
    assert market_row(session, ISIN_A).last_attempt_for is None
    assert result.outcome == "ok"


def test_host_stops(rig: Rig, session: Session) -> None:
    rig.hold("AAA")
    rig.hold("BBB")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]
    rig.yahoo.series["BBB.NS"] = [pt(FRI)]
    rig.yahoo.failures["AAA.NS"] = [RateLimited("HTTP 429")]

    first = rig.run("slot")

    assert rig.yahoo.calls == [("AAA.NS", None)]  # BBB is skipped, not fetched
    assert (first.outcome, first.error_categories) == ("partial", ["rate_limited"])
    assert market_row(session, "NSE:AAA").last_error_category == "rate_limited"
    skipped = market_row(session, "NSE:BBB")
    assert (skipped.last_error_category, skipped.last_attempt_for) == (None, None)

    rig.run("nudge")  # the stop outlives the run
    assert rig.yahoo.calls == [("AAA.NS", None)]

    third = rig.run("manual")  # a user asking clears it
    assert rig.yahoo.calls == [("AAA.NS", None), ("AAA.NS", None), ("BBB.NS", None)]
    assert third.outcome == "ok"
    assert closes(session, "NSE:BBB") == [FRI]


def test_tls_failure_stops_the_host_for_one_run(rig: Rig, session: Session) -> None:
    rig.hold("AAA")
    rig.hold("BBB")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]
    rig.yahoo.series["BBB.NS"] = [pt(FRI)]
    rig.yahoo.failures["AAA.NS"] = [TransientUpstreamError("TLS failure", category="tls")]

    first = rig.run("slot")

    assert rig.yahoo.calls == [("AAA.NS", None)]
    assert first.error_categories == ["tls"]
    assert market_row(session, "NSE:AAA").last_attempt_for is None

    second = rig.run("nudge")
    assert rig.yahoo.calls[1:] == [("AAA.NS", None), ("BBB.NS", None)]
    assert second.outcome == "ok"
    assert closes(session, "NSE:AAA") == [FRI]


def test_amfi_block_sends_refreshes_to_mfapi(rig: Rig, session: Session) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.hold("FUNDC", amfi_code="119551")
    seed_close(session, ISIN_A, THU)
    seed_close(session, "AMFI:119551", THU)
    session.commit()
    rig.amfi_status = 403
    rig.body = navall()
    rig.mfapi.series["119551"] = [pt(THU), pt(FRI)]

    result = rig.run()

    # The ISIN key has no cached scheme code and the bulk is blocked: skipped. The code key
    # needs no bulk, so mfapi serves it.
    assert rig.mfapi.calls == [("119551", THU - timedelta(days=5))]
    assert closes(session, "AMFI:119551") == [THU, FRI]
    assert closes(session, ISIN_A) == [THU]
    assert rig.amfi_requests == 1
    assert (result.outcome, result.error_categories) == ("partial", ["rate_limited"])


def test_mf_backfill_resolves_the_isin_through_the_bulk(rig: Rig, session: Session) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026")
    rig.mfapi.series["100001"] = [pt(THU), pt(FRI)]

    rig.run()

    assert rig.mfapi.calls == [("100001", None)]
    assert closes(session, ISIN_A) == [THU, FRI]
    assert market_row(session, ISIN_A).provider_symbol == "100001"


def test_stop_between_keys(rig: Rig, session: Session) -> None:
    stop = threading.Event()

    class StoppingProvider(FakeProvider):
        def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
            stop.set()
            return super().fetch_history(symbol, start)

    rig.sources = replace(rig.sources, yahoo=StoppingProvider("yahoo"))
    yahoo = rig.sources.yahoo
    assert isinstance(yahoo, FakeProvider)
    rig.hold("AAA")
    rig.hold("BBB")
    yahoo.series["AAA.NS"] = [pt(FRI)]
    yahoo.series["BBB.NS"] = [pt(FRI)]

    result = rig.run(stop=stop)
    session.rollback()  # whatever the run did not commit is gone

    assert yahoo.calls == [("AAA.NS", None)]
    assert closes(session, "NSE:AAA") == [FRI]
    assert get_instrument(session, "NSE:BBB") is None  # never reached, never created
    assert (result.outcome, result.keys_due, result.keys_fetched) == ("stopped", 2, 1)
    run = session.get(PriceSyncRun, result.run_id)
    assert run is not None
    assert run.outcome == "stopped"


def test_fx_first_on_empty_table(rig: Rig, session: Session) -> None:
    rig.hold("NVDA", usd=True, bought=date(2026, 5, 4))
    rig.yahoo.series["NVDA"] = [pt(THU), pt(FRI)]

    result = rig.run()

    assert rig.fx_requests == [("2026-05-04", "2026-06-27", 0)]  # asked before any Yahoo call
    stored = set(session.scalars(select(FxRateQuote.date)))
    assert date(2026, 5, 4) in stored
    assert date(2026, 6, 26) in stored
    assert date(2026, 5, 9) not in stored  # a Saturday
    assert closes(session, "NASDAQ:NVDA") == [THU, FRI]
    assert result.outcome == "ok"


def test_fx_without_a_usd_trade_covers_thirty_days(rig: Rig) -> None:
    rig.hold("AAA")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]

    rig.run()

    assert rig.fx_requests == [("2026-05-28", "2026-06-27", 0)]


def test_fx_fills_holes(rig: Rig, session: Session) -> None:
    rig.hold("NVDA", usd=True, bought=date(2026, 6, 22))
    for day in (MON, WED):
        session.add(
            FxRateQuote(
                date=day, from_currency="USD", to_currency="INR", rate=Decimal("80"), source="seed"
            )
        )
    session.commit()
    rig.yahoo.series["NVDA"] = [pt(FRI)]

    rig.run()

    rates = {r.date: r.rate for r in session.scalars(select(FxRateQuote))}
    assert set(rates) == {MON, TUE, WED, THU, FRI}
    assert rates[MON] == rates[WED] == Decimal("80")  # stored rates are never rewritten
    assert rates[TUE] == Decimal("83.5")


def test_fx_failure_is_a_category_and_prices_still_sync(rig: Rig, session: Session) -> None:
    down = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
    rig.sources = replace(rig.sources, fx_client=down)
    rig.hold("AAA")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]

    result = rig.run()

    assert closes(session, "NSE:AAA") == [FRI]
    assert (result.outcome, result.error_categories) == ("partial", ["upstream"])


def test_single_flight(rig: Rig, session: Session) -> None:
    rig.hold("AAA")
    inner: list[SyncResult] = []

    class ReentrantProvider(FakeProvider):
        def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
            inner.append(rig.run("manual"))  # a second run while this one holds the lock
            return super().fetch_history(symbol, start)

    yahoo = ReentrantProvider("yahoo")
    yahoo.series["AAA.NS"] = [pt(FRI)]
    rig.sources = replace(rig.sources, yahoo=yahoo)

    outer = rig.run()

    assert len(inner) == 1
    assert inner[0].already_running is True
    assert inner[0].run_id is None
    assert yahoo.calls == [("AAA.NS", None)]  # the second call fetched nothing
    assert outer.already_running is False
    assert session.scalar(select(func.count()).select_from(PriceSyncRun)) == 1


def test_prices_version_bumps_only_on_writes(rig: Rig, session: Session) -> None:
    rig.hold("AAA")
    seed_close(session, "NSE:AAA", FRI)
    session.commit()

    before = prices_version()
    rig.run()  # nothing due, but the FX range is empty, so rows land
    after_fx = prices_version()
    assert after_fx > before

    rig.run()  # nothing due and no new FX rate
    assert prices_version() == after_fx

    rig.hold("BBB")
    rig.yahoo.series["BBB.NS"] = [pt(FRI)]
    rig.run()
    assert prices_version() > after_fx


def _at(day: date, hour: int) -> datetime:
    """``ist(day, hour)`` as the naive UTC instant the sim clock holds."""
    return ist(day, hour).astimezone(UTC).replace(tzinfo=None)


def test_not_found_in_three_sessions_goes_dead(rig: Rig, session: Session) -> None:
    rig.hold("GONE")

    rig.run("slot")  # Sat: the Friday session
    assert market_row(session, "NSE:GONE").upstream_dead is False
    rig.clock.now = _at(NEXT_MON, 19)
    rig.run("slot")  # the Monday session
    assert market_row(session, "NSE:GONE").upstream_dead is False
    rig.clock.now = _at(NEXT_TUE, 19)
    rig.run("slot")  # the Tuesday session
    row = market_row(session, "NSE:GONE")
    assert (row.not_found_count, row.upstream_dead) == (3, True)
    assert row.last_error_category == "not_found"
    assert row.last_attempt_for == NEXT_TUE

    rig.clock.now = _at(NEXT_WED, 19)
    rig.run("slot")
    assert [c for c, _ in rig.yahoo.calls].count("GONE.NS") == 3  # a slot run leaves it alone


def test_a_not_found_counts_once_per_session(rig: Rig, session: Session) -> None:
    rig.hold("NEWCO")  # an IPO recorded before it lists

    for trigger in ("nudge", "boot", "manual"):
        rig.run(trigger)

    row = market_row(session, "NSE:NEWCO")
    assert len(rig.yahoo.calls) == 1  # the later runs found it already answered for Friday
    assert (row.not_found_count, row.upstream_dead) == (1, False)
    assert row.last_attempt_for == FRI

    rig.clock.now = _at(NEXT_MON, 19)
    rig.run("boot")
    assert market_row(session, "NSE:NEWCO").not_found_count == 2


def test_a_network_failure_does_not_settle_the_session(rig: Rig, session: Session) -> None:
    rig.hold("AAA")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]
    rig.yahoo.failures["AAA.NS"] = [TransientUpstreamError("down", category="network")]

    rig.run("manual")
    row = market_row(session, "NSE:AAA")
    assert (row.last_attempt_for, row.not_found_count) == (None, 0)

    rig.run("manual")  # still due: the next run fetches it
    assert closes(session, "NSE:AAA") == [FRI]


def test_a_manual_run_retries_dead_keys_and_a_success_revives_them(
    rig: Rig, session: Session
) -> None:
    rig.hold("NEWCO")
    dead = ensure_instrument(session, "NSE:NEWCO")
    dead.upstream_dead = True
    dead.not_found_count = 3
    dead.last_attempt_for = THU  # it last answered not-found for an earlier session
    session.commit()
    rig.yahoo.series["NEWCO.NS"] = [pt(FRI)]  # it has listed since

    for trigger in ("slot", "boot", "nudge"):
        result = rig.run(trigger)
        assert result.keys_due == 0
    assert rig.yahoo.calls == []
    assert market_row(session, "NSE:NEWCO").upstream_dead is True

    rig.run("manual")

    row = market_row(session, "NSE:NEWCO")
    assert (row.upstream_dead, row.not_found_count) == (False, 0)
    assert closes(session, "NSE:NEWCO") == [FRI]


def test_a_manual_run_leaves_a_still_missing_key_dead(rig: Rig, session: Session) -> None:
    rig.hold("GONE")
    dead = ensure_instrument(session, "NSE:GONE")
    dead.upstream_dead = True
    dead.not_found_count = 3
    session.commit()

    rig.run("manual")
    rig.run("manual")  # the same session: answered once already

    row = market_row(session, "NSE:GONE")
    assert (row.upstream_dead, row.not_found_count) == (True, 4)
    assert row.last_attempt_for == FRI
    assert len(rig.yahoo.calls) == 1


def test_an_mf_key_mfapi_lacks_but_navall_lists_gets_the_navall_row(
    rig: Rig, session: Session
) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026")  # mfapi lags on schemes
    held = ensure_instrument(session, ISIN_A)
    held.not_found_count = 2  # one more not-found would have killed it
    session.commit()

    first = rig.run("slot")
    second = rig.run("manual")

    row = market_row(session, ISIN_A)
    assert (row.upstream_dead, row.not_found_count, row.last_error_category) == (False, 0, None)
    assert row.provider_symbol == "100001"
    assert row.last_attempt_for == FRI
    assert closes(session, ISIN_A) == [FRI]
    assert rig.mfapi.calls == [("100001", None)]  # asked once, then the session was settled
    assert (first.outcome, first.error_categories) == ("ok", [])
    assert (second.outcome, second.keys_due) == ("ok", 0)


def test_a_navall_row_past_the_session_is_not_stored_and_not_counted(session: Session) -> None:
    rig = Rig(session, _at(THU, 20) + timedelta(minutes=30))  # before 21:00 IST: target is Wed
    rig.hold("FUNDA", isin=ISIN_A)
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;12.3456;25-Jun-2026")  # already Thu's NAV

    result = rig.run()

    row = market_row(session, ISIN_A)
    assert closes(session, ISIN_A) == []
    assert (row.not_found_count, row.upstream_dead) == (0, False)
    assert (result.outcome, result.error_categories) == ("ok", [])


def test_a_key_that_died_in_this_run_is_not_revived_in_it(rig: Rig, session: Session) -> None:
    class Forgetful(AmfiBulkClient):
        """A file whose listing disagrees between two lookups: the next one finds nothing."""

        hide_next = False

        def by_code(self, scheme_code: str) -> AmfiNavRow | None:
            if self.hide_next:
                self.hide_next = False
                return None
            return super().by_code(scheme_code)

    amfi = Forgetful(
        httpx.Client(transport=httpx.MockTransport(rig._amfi)),
        ("https://amfi.test/NAVAll.txt",),
        monotonic=rig.clock.monotonic,
    )

    class Hiding(FakeProvider):
        def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
            amfi.hide_next = True  # mfapi does not know it; the fallback lookup finds nothing
            return super().fetch_history(symbol, start)

    rig.sources = replace(rig.sources, mfapi=Hiding("mfapi"), amfi=amfi)
    rig.body = navall("119551;-;-;Fund C;7.5000;26-Jun-2026")
    rig.hold("FUND", amfi_code="119551")
    seed_close(session, "AMFI:119551", PREV_FRI)  # a multi-session gap goes to mfapi
    market = ensure_instrument(session, "AMFI:119551")
    market.not_found_count = 2
    session.commit()

    rig.run()

    row = market_row(session, "AMFI:119551")
    assert (row.upstream_dead, row.not_found_count) == (True, 3)


def test_an_ambiguous_isin_is_recorded_without_counting_towards_dead(
    rig: Rig, session: Session
) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.body = navall(
        f"100001;{ISIN_A};-;Fund A growth;12.3456;26-Jun-2026",
        f"100002;{ISIN_A};-;Fund A other plan;45.0000;26-Jun-2026",
    )

    for day in (SAT, NEXT_MON, NEXT_TUE, NEXT_WED):  # four separate sessions
        rig.clock.now = _at(day, 19) if day != SAT else SAT_MORNING
        rig.run("slot")

    row = market_row(session, ISIN_A)
    assert row.last_error == "ISIN is listed under more than one AMFI scheme"
    assert row.last_error_category == "upstream"
    assert (row.not_found_count, row.upstream_dead) == (0, False)
    assert rig.mfapi.calls == []
    assert closes(session, ISIN_A) == []


def test_a_failed_navall_reload_after_the_run_leaves_dead_keys_alone(
    rig: Rig, session: Session
) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.hold("FUNDB", isin=ISIN_B)
    dead = ensure_instrument(session, ISIN_B)
    dead.upstream_dead = True
    dead.not_found_count = 3
    session.commit()
    rig.body = navall(
        f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026",
        f"100002;{ISIN_B};-;Fund B;45.0000;26-Jun-2026",
    )

    class Expiring(FakeProvider):
        def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
            rig.clock.advance(hours=7)  # the cached file is now stale
            rig.body = None  # and AMFI is down when the run tries to reload it
            return super().fetch_history(symbol, start)

    expiring = Expiring("mfapi")
    expiring.series["100001"] = [pt(FRI)]
    rig.sources = replace(rig.sources, mfapi=expiring)

    result = rig.run()

    assert closes(session, ISIN_A) == [FRI]
    assert market_row(session, ISIN_B).upstream_dead is True  # not revived, no crash
    assert result.outcome == "ok"


def test_bulk_revives_dead_mf_key(rig: Rig, session: Session) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    rig.hold("FUNDB", isin=ISIN_B)
    seed_close(session, ISIN_B, THU)
    dead = ensure_instrument(session, ISIN_A)
    dead.upstream_dead = True
    dead.not_found_count = 3
    session.commit()
    rig.body = navall(
        f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026",
        f"100002;{ISIN_B};-;Fund B;45.0000;26-Jun-2026",
    )

    rig.run()

    row = market_row(session, ISIN_A)
    assert (row.upstream_dead, row.not_found_count) == (False, 0)
    assert rig.amfi_requests == 1


def test_a_dead_key_alone_does_not_load_the_bulk(rig: Rig, session: Session) -> None:
    rig.hold("FUNDA", isin=ISIN_A)
    dead = ensure_instrument(session, ISIN_A)
    dead.upstream_dead = True
    dead.not_found_count = 3
    session.commit()
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026")

    rig.run()

    assert rig.amfi_requests == 0
    assert market_row(session, ISIN_A).upstream_dead is True


def test_a_successful_fetch_revives_a_dead_key(session: Session) -> None:
    dead = ensure_instrument(session, "NSE:AAA")
    dead.upstream_dead = True
    dead.not_found_count = 3

    apply_fetch_result(session, dead, FetchResult(points=[pt(FRI)]))

    assert (dead.upstream_dead, dead.not_found_count) == (False, 0)


def test_run_log_start_and_finish(rig: Rig, fresh_session: Session) -> None:
    rig.hold("AAA")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]
    seen: list[tuple[datetime | None, str | None]] = []

    class Peeking(FakeProvider):
        def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
            run = fresh_session.scalars(select(PriceSyncRun)).one()
            seen.append((run.finished_at, run.outcome))
            return super().fetch_history(symbol, start)

    peeking = Peeking("yahoo")
    peeking.series = rig.yahoo.series
    rig.sources = replace(rig.sources, yahoo=peeking)
    started = rig.clock.now

    result = rig.run("boot")

    assert seen == [(None, None)]  # committed at the start, unfinished while it runs
    fresh_session.expire_all()
    run = fresh_session.get(PriceSyncRun, result.run_id)
    assert run is not None
    assert (run.trigger, run.started_at, run.outcome) == ("boot", started, "ok")
    assert run.finished_at is not None
    assert run.finished_at >= started
    assert (run.keys_due, run.keys_fetched, run.rows_written) == (1, 1, 1)
    assert run.error_categories == ""


def test_an_unexpected_error_writes_failed_and_is_raised(rig: Rig, fresh_session: Session) -> None:
    rig.hold("AAA")
    rig.yahoo.failures["AAA.NS"] = [RuntimeError("bug")]

    with pytest.raises(RuntimeError, match="bug"):
        rig.run()

    run = fresh_session.scalars(select(PriceSyncRun)).one()
    assert run.outcome == "failed"
    assert run.finished_at is not None
    # the lock was released: the next run starts
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]
    assert rig.run().already_running is False


def test_nudge_fetches_only_new_keys(rig: Rig, session: Session) -> None:
    rig.hold("OLD")
    rig.hold("NEW")
    seed_close(session, "NSE:OLD", THU)
    session.commit()
    rig.yahoo.series["OLD.NS"] = [pt(FRI)]
    rig.yahoo.series["NEW.NS"] = [pt(FRI)]

    result = rig.run("nudge")

    assert rig.yahoo.calls == [("NEW.NS", None)]
    assert result.keys_due == 1


def test_nudge_skips_fx(rig: Rig, session: Session) -> None:
    # Stamping a USD write already ensures its FX dates, so a nudge only backfills prices.
    rig.hold("NVDA", usd=True, bought=date(2026, 6, 22))
    rig.yahoo.series["NVDA"] = [pt(FRI)]

    result = rig.run("nudge")

    assert rig.fx_requests == []
    assert closes(session, "NASDAQ:NVDA") == [FRI]
    assert result.outcome == "ok"


def test_cap_leaving_backfills_is_partial(rig: Rig) -> None:
    for symbol in ("AAA", "BBB"):
        rig.hold(symbol)
        rig.yahoo.series[f"{symbol}.NS"] = [pt(FRI)]

    result = rig.run(cap=1)

    assert (result.capped, result.keys_fetched, result.outcome) == (True, 1, "partial")


# ---------------------------------------------------------------------------
# No write lock across network I/O, bulk fallbacks, failure logs, stop, FX
# ---------------------------------------------------------------------------


@pytest.fixture
def file_session(tmp_path) -> Iterator[Session]:  # noqa: ANN001
    """A session on a real SQLite file in WAL mode, so a second connection can contend for it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'sync.db'}")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


def _write_lock_is_free(db_file: str) -> bool:
    """Whether another connection could start a write right now (no waiting)."""
    conn = sqlite3.connect(db_file, timeout=0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        return True
    except sqlite3.OperationalError as exc:
        assert "locked" in str(exc)
        return False
    finally:
        conn.close()


def test_no_write_lock_is_held_while_a_feed_is_called(file_session: Session, tmp_path) -> None:  # noqa: ANN001
    """A new key is committed before any pacing or request, so a user's write is never blocked."""
    db_file = str(tmp_path / "sync.db")
    rig = Rig(file_session)
    seen: list[tuple[str, bool]] = []

    def probe(where: str) -> None:
        seen.append((where, _write_lock_is_free(db_file)))

    class Probing(FakeProvider):
        def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
            probe(self.name)
            return super().fetch_history(symbol, start)

    yahoo, mfapi = Probing("yahoo"), Probing("mfapi")
    yahoo.series["AAA.NS"] = [pt(FRI)]
    yahoo.series["BBB.NS"] = [pt(FRI)]
    yahoo.series["NVDA"] = [pt(FRI)]
    mfapi.series["100001"] = [pt(FRI)]

    def amfi(request: httpx.Request) -> httpx.Response:
        probe("amfi")
        return httpx.Response(200, text=navall(f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026"))

    def fx(request: httpx.Request) -> httpx.Response:
        probe("fx")
        return rig._fx(request)

    rig.sources = replace(
        rig.sources,
        yahoo=yahoo,
        mfapi=mfapi,
        amfi=AmfiBulkClient(
            httpx.Client(transport=httpx.MockTransport(amfi)),
            ("https://amfi.test/NAVAll.txt",),
            pace=lambda: rig.sources.gate.wait_turn("amfi"),
            monotonic=rig.clock.monotonic,
        ),
        fx_client=httpx.Client(transport=httpx.MockTransport(fx)),
    )
    rig.clock.on_sleep = lambda: probe("gate")
    rig.hold("AAA")
    rig.hold("BBB")  # the second Yahoo key waits for the gate
    rig.hold("NVDA", usd=True)
    rig.hold("FUNDA", isin=ISIN_A)

    result = rig.run("manual")

    assert result.keys_fetched == 4
    assert {where for where, _ in seen} == {"fx", "yahoo", "mfapi", "amfi", "gate"}
    assert [where for where, free in seen if not free] == []


def test_a_bulk_row_dated_after_the_target_session_is_not_stored_for_it(session: Session) -> None:
    """Thu evening before 21:00 IST: the target is Wed, but the file already carries Thu."""
    rig = Rig(session, ist(THU, 20, 30).astimezone(UTC).replace(tzinfo=None))
    rig.hold("FUND", amfi_code="119551")
    seed_close(session, "AMFI:119551", TUE)
    session.commit()
    rig.body = navall("119551;-;-;Fund C;7.5000;25-Jun-2026")
    rig.mfapi.series["119551"] = [pt(TUE), pt(WED), pt(THU)]

    result = rig.run()

    assert rig.mfapi.calls == [("119551", TUE - timedelta(days=5))]  # the usual overlap start
    assert closes(session, "AMFI:119551") == [TUE, WED, THU]  # Wed is not skipped
    assert market_row(session, "AMFI:119551").last_attempt_for == WED
    assert result.outcome == "ok"


def test_a_scheme_missing_from_the_bulk_falls_back_to_mfapi(rig: Rig, session: Session) -> None:
    rig.hold("FUND", amfi_code="119551")
    seed_close(session, "AMFI:119551", THU)
    session.commit()
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026")  # not our scheme
    rig.mfapi.series["119551"] = [pt(THU), pt(FRI)]

    result = rig.run()

    assert rig.mfapi.calls == [("119551", THU - timedelta(days=5))]
    assert closes(session, "AMFI:119551") == [THU, FRI]
    row = market_row(session, "AMFI:119551")
    assert (row.not_found_count, row.last_error_category) == (0, None)
    assert (result.outcome, result.error_categories) == ("ok", [])


def test_every_failed_key_is_logged(rig: Rig) -> None:
    rig.hold("GONE")
    rig.hold("SLOW")
    rig.yahoo.series["SLOW.NS"] = [pt(FRI)]
    rig.yahoo.failures["SLOW.NS"] = [TransientUpstreamError("x" * 900, category="upstream")]

    with structlog.testing.capture_logs() as logs:
        rig.run("manual")

    failed = {e["price_key"]: e for e in logs if e["event"] == "price_fetch_failed"}
    assert set(failed) == {"NSE:GONE", "NSE:SLOW"}
    assert failed["NSE:GONE"]["category"] == "not_found"
    assert failed["NSE:SLOW"]["category"] == "upstream"
    assert failed["NSE:SLOW"]["log_level"] == "warning"
    assert 0 < len(failed["NSE:SLOW"]["error"]) <= 200  # trimmed


def test_a_stop_during_a_gate_wait_skips_the_fetch(rig: Rig, session: Session) -> None:
    stop = threading.Event()
    rig.clock.on_sleep = stop.set  # the stop arrives while the run waits for Yahoo's turn
    rig.hold("AAA")
    rig.hold("BBB")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]
    rig.yahoo.series["BBB.NS"] = [pt(FRI)]

    result = rig.run(stop=stop)

    assert rig.yahoo.calls == [("AAA.NS", None)]  # BBB's turn came after the stop
    assert closes(session, "NSE:AAA") == [FRI]
    assert result.outcome == "stopped"
    assert market_row(session, "NSE:BBB").last_error_category is None


def test_a_stop_during_the_amfi_pause_skips_the_download(session: Session) -> None:
    rig = Rig(session)
    stop = threading.Event()
    rig.hold("FUNDA", isin=ISIN_A)
    rig.body = navall(f"100001;{ISIN_A};-;Fund A;12.3456;26-Jun-2026")
    rig.sources.gate.wait_turn("amfi")  # a download a moment ago: the next one must wait 30 s
    rig.sources = replace(
        rig.sources,
        amfi=AmfiBulkClient(
            httpx.Client(transport=httpx.MockTransport(rig._amfi)),
            ("https://amfi.test/NAVAll.txt",),
            pace=_amfi_pace(rig.sources.gate, stop),
            monotonic=rig.clock.monotonic,
        ),
    )
    rig.clock.on_sleep = stop.set

    result = rig.run(stop=stop)

    assert rig.amfi_requests == 0
    assert rig.mfapi.calls == []
    assert result.outcome == "stopped"


def test_the_gate_wait_ends_when_the_stop_event_is_set() -> None:
    gate = HostGate({"amfi": HostPolicy(min_interval_s=30.0, jitter_s=0.0)})
    stop = threading.Event()
    gate.wait_turn("amfi", stop)  # the first call goes straight through
    threading.Timer(0.05, stop.set).start()

    started = time.monotonic()
    gate.wait_turn("amfi", stop)  # would sleep 30 s

    assert time.monotonic() - started < 5.0
    assert stop.is_set()


def test_fx_tls_failure_is_a_tls_category(rig: Rig, session: Session) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("certificate verify failed") from ssl.SSLError("CERTIFICATE")

    rig.sources = replace(
        rig.sources, fx_client=httpx.Client(transport=httpx.MockTransport(refuse))
    )
    rig.hold("AAA")
    rig.yahoo.series["AAA.NS"] = [pt(FRI)]

    result = rig.run()

    assert closes(session, "NSE:AAA") == [FRI]
    assert (result.outcome, result.error_categories) == ("partial", ["tls"])


def test_fx_with_every_usd_trade_in_the_future_asks_for_today_only(session: Session) -> None:
    rig = Rig(session, FRI_EVENING)  # 21:30 IST on Fri 2026-06-26
    rig.hold("NVDA", usd=True, bought=date(2026, 7, 10))
    rig.yahoo.series["NVDA"] = [pt(FRI)]

    result = rig.run()

    assert rig.fx_requests == [("2026-06-26", "2026-06-26", 0)]
    assert result.error_categories == []
