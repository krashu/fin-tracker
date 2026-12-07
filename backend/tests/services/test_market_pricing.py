"""Tests for market pricing models, store, query and ratelimit (ADR-0021, ADR-0022)."""

from __future__ import annotations

from datetime import date
from fractions import Fraction

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base
from app.services.market_pricing import (
    FetchResult,
    HostGate,
    HostPolicy,
    PricePoint,
    SplitEvent,
    UnsupportedPriceKey,
    apply_fetch_result,
    ensure_instrument,
    from_micros,
    latest_dates,
    mark_error,
    mark_not_found,
    price_on,
    record_point,
    resolve_price_key,
    split_adjust,
    split_factor,
    splits_for,
    to_micros,
    upsert_prices,
)
from tests.price_fakes import SimClock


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


# ---------------------------------------------------------------------------
# Symbols & Money tests
# ---------------------------------------------------------------------------


def test_symbols_resolution():
    res = resolve_price_key("INF879O01027")
    assert res.price_key == "INF879O01027"
    assert res.asset_class == "mf"
    assert res.source == "mfapi"
    assert res.currency == "INR"

    res_nse = resolve_price_key("NSE:TCS")
    assert res_nse.provider_symbol == "TCS.NS"
    assert res_nse.asset_class == "equity"
    assert res_nse.currency == "INR"

    res_us = resolve_price_key("NASDAQ:AAPL")
    assert res_us.provider_symbol == "AAPL"
    assert res_us.currency == "USD"

    res_fx = resolve_price_key("FX:USDINR")
    assert res_fx.provider_symbol == "USDINR=X"
    assert res_fx.currency == "INR"

    res_idx = resolve_price_key("INDEX:NSEI")
    assert res_idx.provider_symbol == "^NSEI"
    assert res_idx.currency == "INR"

    with pytest.raises(UnsupportedPriceKey):
        resolve_price_key("UNKNOWN:FOO")

    with pytest.raises(UnsupportedPriceKey):
        resolve_price_key("INVALID_ISIN")


@pytest.mark.parametrize(
    ("price_key", "provider_symbol", "currency"),
    [
        ("NSE:INFY", "INFY.NS", "INR"),
        ("BSE:RELIANCE", "RELIANCE.BO", "INR"),
        ("BSE:500325", "500325.BO", "INR"),
        ("NASDAQ:AAPL", "AAPL", "USD"),
        ("NYSE:BRK.B", "BRK-B", "USD"),  # Yahoo writes share classes with a dash
        ("YAHOO:VOO", "VOO", "USD"),
        ("NSE:GOLDBEES", "GOLDBEES.NS", "INR"),
    ],
)
def test_provider_symbol_mapping(price_key: str, provider_symbol: str, currency: str) -> None:
    res = resolve_price_key(price_key)

    assert (res.provider_symbol, res.currency) == (provider_symbol, currency)


def test_money_conversions():
    assert to_micros("100.50") == 1_005_000
    assert to_micros(100) == 1_000_000
    assert to_micros(Fraction(1, 2)) == 5000
    assert from_micros(1_005_000) == pytest.approx(100.50)

    with pytest.raises(ValueError):
        to_micros("abc")


# ---------------------------------------------------------------------------
# Store & Query tests
# ---------------------------------------------------------------------------


def test_ensure_instrument_and_upsert(session: Session):
    inst = ensure_instrument(session, "NSE:INFY")
    assert inst.id is not None
    assert inst.not_found_count == 0
    assert inst.last_error_category is None

    d1 = date(2026, 11, 1)
    d2 = date(2026, 11, 2)
    pts = [PricePoint(d1, 1500_0000), PricePoint(d2, 1520_0000)]
    written = upsert_prices(session, inst.id, pts)
    assert written == 2

    # Idempotent write: identical points write 0 rows
    assert upsert_prices(session, inst.id, pts) == 0

    # Query price_on LOCF
    p_on_1 = price_on(session, inst.id, d1)
    assert p_on_1 is not None and p_on_1.nav_micros == 1500_0000

    # Weekend / future LOCF
    p_on_weekend = price_on(session, inst.id, date(2026, 11, 3))
    assert p_on_weekend is not None and p_on_weekend.nav_micros == 1520_0000

    # Before earliest point
    p_before = price_on(session, inst.id, date(2026, 10, 31))
    assert p_before is None


def test_splits_and_adjustments(session: Session):
    inst = ensure_instrument(session, "NSE:SPLITCO")
    d1 = date(2026, 1, 10)
    split_date = date(2026, 1, 15)
    d2 = date(2026, 1, 20)

    res = FetchResult(
        points=[PricePoint(d1, 2000_0000), PricePoint(d2, 1000_0000)],
        splits=[SplitEvent(split_date, Fraction(2), Fraction(1))],
    )
    apply_fetch_result(session, inst, res)

    splits = splits_for(session, inst.id)
    assert len(splits) == 1
    assert split_factor(splits, d1, d2) == Fraction(2, 1)

    pts = [PricePoint(d1, 2000_0000), PricePoint(d2, 1000_0000)]
    adj = split_adjust(pts, splits, as_of=d2)
    # Price on d1 rebased to post-split basis: 2000 / 2 = 1000
    assert adj[0].nav_micros == 1000_0000
    assert adj[1].nav_micros == 1000_0000


def test_upsert_writes_only_new_or_changed_prices(session: Session):
    inst = ensure_instrument(session, "NSE:INFY")
    d1, d2, d3 = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)
    pts = [PricePoint(d1, 1500_0000), PricePoint(d2, 1520_0000)]
    assert upsert_prices(session, inst.id, pts) == 2

    assert upsert_prices(session, inst.id, pts) == 0  # identical: nothing written

    corrected = [PricePoint(d1, 1501_0000)]
    assert upsert_prices(session, inst.id, corrected) == 1  # changed price overwrites
    stored = price_on(session, inst.id, d1)
    assert stored is not None and stored.nav_micros == 1501_0000

    assert upsert_prices(session, inst.id, [PricePoint(d3, 1530_0000)]) == 1  # new date inserts


def test_mark_not_found_makes_a_key_dead_on_the_third_answer(session: Session):
    inst = ensure_instrument(session, "NSE:GONE")

    assert mark_not_found(session, inst, "unknown symbol") is False
    assert mark_not_found(session, inst, "unknown symbol") is False
    assert inst.upstream_dead is False
    assert inst.not_found_count == 2
    assert inst.last_error_category == "not_found"

    assert mark_not_found(session, inst, "unknown symbol") is True
    assert inst.upstream_dead is True
    assert inst.not_found_count == 3


def test_mark_not_found_truncates_the_message(session: Session):
    inst = ensure_instrument(session, "NSE:GONE")
    mark_not_found(session, inst, "x" * 900)
    assert inst.last_error is not None and len(inst.last_error) == 500


def test_mark_error_records_category_and_message_without_counting_not_found(session: Session):
    inst = ensure_instrument(session, "NSE:SLOW")
    mark_error(session, inst, "rate_limited", "429 Too Many Requests")
    assert inst.last_error_category == "rate_limited"
    assert inst.last_error == "429 Too Many Requests"
    assert inst.not_found_count == 0
    assert inst.upstream_dead is False


def test_apply_fetch_result_clears_error_state(session: Session):
    inst = ensure_instrument(session, "NSE:RECOVER")
    mark_not_found(session, inst, "unknown symbol")
    mark_not_found(session, inst, "unknown symbol")
    mark_error(session, inst, "network", "connection reset")

    written = apply_fetch_result(
        session, inst, FetchResult(points=[PricePoint(date(2026, 11, 2), 100_0000)])
    )

    assert written == 1
    assert inst.not_found_count == 0
    assert inst.last_error_category is None
    assert inst.last_error is None


def test_record_point_writes_one_price(session: Session):
    inst = ensure_instrument(session, "NSE:ONE")
    point = PricePoint(date(2026, 11, 2), 100_0000)
    assert record_point(session, inst, point) == 1
    assert record_point(session, inst, point) == 0


def test_latest_dates_returns_the_newest_date_per_id_in_one_query(session: Session):
    a = ensure_instrument(session, "NSE:AAA")
    b = ensure_instrument(session, "NSE:BBB")
    empty = ensure_instrument(session, "NSE:EMPTY")
    upsert_prices(
        session,
        a.id,
        [PricePoint(date(2026, 11, 2), 1_0000), PricePoint(date(2026, 11, 5), 2_0000)],
    )
    upsert_prices(session, b.id, [PricePoint(date(2026, 11, 3), 3_0000)])
    ids = [a.id, b.id, empty.id]
    expected = {a.id: date(2026, 11, 5), b.id: date(2026, 11, 3)}
    session.commit()

    statements: list[str] = []

    @event.listens_for(session.get_bind(), "before_cursor_execute")
    def _count(_conn, _cursor, statement, *_args) -> None:  # noqa: ANN001 - SA event signature
        statements.append(statement)

    result = latest_dates(session, ids)

    assert result == expected
    assert len(statements) == 1
    assert latest_dates(session, []) == {}


# ---------------------------------------------------------------------------
# Rate limiting (pacing only)
# ---------------------------------------------------------------------------


def test_host_gate_paces_one_host_and_leaves_others_alone():
    clock = SimClock()
    gate = HostGate(
        {"yahoo": HostPolicy(min_interval_s=2.0, jitter_s=0.0)},
        default=HostPolicy(min_interval_s=5.0, jitter_s=0.0),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        rng=lambda: 0.0,
    )

    assert gate.wait_turn("yahoo") == 0.0  # first call goes straight through
    assert gate.wait_turn("yahoo") == pytest.approx(2.0)  # second waits the policy gap
    assert clock.slept == [pytest.approx(2.0)]

    assert gate.wait_turn("mfapi") == 0.0  # another host does not wait on yahoo
    assert clock.slept == [pytest.approx(2.0)]
    assert gate.seconds_until_slot("mfapi") == pytest.approx(5.0)  # but has its own gap
