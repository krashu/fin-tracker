"""End-to-end tests for ``/api/v1/investment-transactions`` (PRD §F7).

Covers POST (per-type validators, server-stamped FX — INR→1, USD→cached rate, 422 when
uncached, extra="forbid" on a client-sent fx field — instrument-ownership 422, decimal-string
round-trip), GET (filters + date-range 422), PATCH (note-only), and DELETE (hard delete).
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_fx_fetcher
from app.main import app
from app.models import (
    Category,
    FxRateQuote,
    Instrument,
    InvestmentTransaction,
    RealisedLot,
    Transaction,
    User,
)
from app.services.fx_service import FxFetcher, FxRefreshResult


def _buy(instrument_id: int, **over: object) -> dict[str, object]:
    body: dict[str, object] = {
        "date": "2026-06-01",
        "instrument_id": instrument_id,
        "transaction_type": "buy",
        "units": "10",
        "price_per_unit_native": "100",
        "amount_native_paise": 100_000,
    }
    body.update(over)
    return body


def _reinvest(instrument_id: int, **over: object) -> dict[str, object]:
    """An IDCW reinvestment: ₹100 of dividend became 0.8 units at NAV ₹125."""
    body: dict[str, object] = {
        "date": "2025-12-19",
        "instrument_id": instrument_id,
        "amount_native_paise": 10_000,
        "units": "0.8",
        "price_per_unit_native": "125",
    }
    body.update(over)
    return body


def test_reinvestment_records_both_legs(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """D3: an IDCW dividend-reinvestment plan is recordable as a linked pair.

    Before this, no shape expressed "₹X of dividend became Y units at NAV Z on
    date D": ``dividend`` rejects units, and folding the units onto the dividend
    row would conflate income with acquisition — which is what breaks FIFO
    holding periods.
    """
    resp = client.post(
        "/api/v1/investment-transactions/reinvestment", json=_reinvest(instrument.id)
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()

    div, buy = body["dividend"], body["buy"]
    assert div["transaction_type"] == "dividend"
    assert div["units"] == "0"
    assert div["price_per_unit_native"] is None
    assert div["amount_native_paise"] == 10_000

    assert buy["transaction_type"] == "buy"
    assert buy["units"] == "0.8"
    assert buy["price_per_unit_native"] == "125"
    assert buy["amount_native_paise"] == 10_000

    assert div["date"] == buy["date"] == "2025-12-19"
    assert div["fx_rate_to_inr"] == buy["fx_rate_to_inr"] == "1"


def _post_reinvestment(client: TestClient, instrument_id: int, **over: object) -> dict[str, dict]:
    resp = client.post(
        "/api/v1/investment-transactions/reinvestment", json=_reinvest(instrument_id, **over)
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_reinvestment_writes_both_pair_directions(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """First-ever coverage of the pair column — and of the writer contract.

    Both directions must be set: the delete path keys on ``txn.pair_id``, so a
    one-directional link would leave a dangling composite FK when the pointed-at row
    is deleted first. ``div.id < buy.id`` is also load-bearing — same-date order is
    source order, carried by insertion order (ADR-0015 rule 3), so a date-ordered listing
    reads income → acquisition.
    """
    body = _post_reinvestment(client, instrument.id)
    div, buy = body["dividend"], body["buy"]

    assert div["pair_id"] == buy["id"]
    assert buy["pair_id"] == div["id"]
    assert div["id"] < buy["id"]


def test_list_exposes_non_null_pair_id_on_both_legs(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """The contract the /investments board's "↔ paired" badge reads.

    The delete tests above only cover ``pair_id`` arriving as NULL on the LIST endpoint;
    the badge needs the populated case. Without this a schema change that dropped
    ``pair_id`` from ``InvestmentTransactionRead`` would leave the board silently
    un-badged, rendering a reinvestment as two unrelated same-date rows again — the
    exact drift the pair exists to prevent.

    Also pins listing order (date desc, id desc), which is why the two legs render
    adjacent: the ``buy`` takes the higher id, so it lists first.
    """
    body = _post_reinvestment(client, instrument.id)

    rows = client.get("/api/v1/investment-transactions").json()
    assert [r["id"] for r in rows] == [body["buy"]["id"], body["dividend"]["id"]]
    by_id = {r["id"]: r for r in rows}
    assert by_id[body["buy"]["id"]]["pair_id"] == body["dividend"]["id"]
    assert by_id[body["dividend"]["id"]]["pair_id"] == body["buy"]["id"]


@pytest.mark.parametrize("leg", ["dividend", "buy"])
def test_delete_one_leg_unlinks_partner(
    client: TestClient, seeded_user: User, instrument: Instrument, leg: str
) -> None:
    """ADR-0002 rule 5: deleting one leg nulls the partner's ``pair_id``.

    With FK enforcement ON, a missing null-out raises IntegrityError (the composite
    same-user FK) rather than corrupting quietly, so this is a real guard.
    """
    body = _post_reinvestment(client, instrument.id)
    other = "buy" if leg == "dividend" else "dividend"
    assert client.delete(f"/api/v1/investment-transactions/{body[leg]['id']}").status_code == 204

    remaining = client.get("/api/v1/investment-transactions").json()
    assert [r["id"] for r in remaining] == [body[other]["id"]]
    assert remaining[0]["pair_id"] is None


def test_delete_both_legs_unwinds_cleanly(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """A full unwind leaves no dangling composite FK."""
    body = _post_reinvestment(client, instrument.id)
    for leg in ("dividend", "buy"):
        assert (
            client.delete(f"/api/v1/investment-transactions/{body[leg]['id']}").status_code == 204
        )
    assert client.get("/api/v1/investment-transactions").json() == []


def test_reinvestment_rejects_fees_and_non_positive_magnitudes(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """``extra="forbid"`` plus the field constraints, with no model_validator."""
    # A reinvestment carries no brokerage — a client fee fails loudly, never silently
    # capitalising into the lot.
    for over in (
        {"fees_native_paise": 100},
        {"amount_native_paise": 0},
        {"units": "0"},
        {"price_per_unit_native": "0"},
    ):
        resp = client.post(
            "/api/v1/investment-transactions/reinvestment", json=_reinvest(instrument.id, **over)
        )
        assert resp.status_code == 422, (over, resp.text)


def test_reinvestment_unknown_instrument_422(client: TestClient, seeded_user: User) -> None:
    resp = client.post("/api/v1/investment-transactions/reinvestment", json=_reinvest(999))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "instrument not found or archived"


def test_reinvestment_usd_without_cached_rate_422(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    """FX is resolved on this path too — once, for both legs."""
    inst = _usd_instrument(session, seeded_user)
    resp = client.post("/api/v1/investment-transactions/reinvestment", json=_reinvest(inst.id))
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "FX for 2025-12-19 isn't available yet; check the network or the proxy"
    )


def test_create_buy_roundtrips_decimals(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    resp = client.post("/api/v1/investment-transactions", json=_buy(instrument.id, units="10.5"))
    assert resp.status_code == 201
    body = resp.json()
    assert body["units"] == "10.5"  # decimal-as-string, not 10.5 float
    assert body["price_per_unit_native"] == "100"
    assert body["amount_native_paise"] == 100_000
    assert body["fx_rate_to_inr"] == "1"


def test_dividend_units_must_be_zero(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    resp = client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": instrument.id,
            "transaction_type": "dividend",
            "units": "5",
            "amount_native_paise": 5_000,
        },
    )
    assert resp.status_code == 422


def test_dividend_valid(client: TestClient, seeded_user: User, instrument: Instrument) -> None:
    resp = client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": instrument.id,
            "transaction_type": "dividend",
            "units": "0",
            "amount_native_paise": 5_000,
        },
    )
    assert resp.status_code == 201


def test_bonus_amount_must_be_zero(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    resp = client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": instrument.id,
            "transaction_type": "bonus",
            "units": "5",
            "amount_native_paise": 100,
        },
    )
    assert resp.status_code == 422


def test_sell_requires_price(client: TestClient, seeded_user: User, instrument: Instrument) -> None:
    resp = client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": instrument.id,
            "transaction_type": "sell",
            "units": "5",
            "amount_native_paise": 80_000,
        },
    )
    assert resp.status_code == 422


def test_switch_rejected_on_manual_entry(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    resp = client.post(
        "/api/v1/investment-transactions",
        json=_buy(instrument.id, transaction_type="switch_in"),
    )
    assert resp.status_code == 422


def test_fx_rate_field_rejected_by_extra_forbid(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    # fx_rate_to_inr is no longer a client field — the route server-stamps it. A body that
    # still sends it is rejected by extra="forbid".
    resp = client.post(
        "/api/v1/investment-transactions", json=_buy(instrument.id, fx_rate_to_inr="83.5")
    )
    assert resp.status_code == 422


def _sell(instrument_id: int, units: str, **over: object) -> dict[str, object]:
    body: dict[str, object] = {
        "date": "2026-06-02",
        "instrument_id": instrument_id,
        "transaction_type": "sell",
        "units": units,
        "price_per_unit_native": "150",
        "amount_native_paise": 150_000,
    }
    body.update(over)
    return body


def test_sell_exceeding_holdings_422(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """Selling more units than held is rejected at the write boundary (the
    read-model would only clamp+log an already-persisted oversell)."""
    client.post("/api/v1/investment-transactions", json=_buy(instrument.id, units="10"))
    resp = client.post("/api/v1/investment-transactions", json=_sell(instrument.id, units="15"))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "sell/switch_out exceeds available units for this instrument"


def test_partial_sell_ok(client: TestClient, seeded_user: User, instrument: Instrument) -> None:
    client.post("/api/v1/investment-transactions", json=_buy(instrument.id, units="10"))
    resp = client.post("/api/v1/investment-transactions", json=_sell(instrument.id, units="4"))
    assert resp.status_code == 201


def test_sell_exact_holdings_ok(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """Selling exactly the held quantity must pass (strict `>` guard, not `>=`)."""
    client.post("/api/v1/investment-transactions", json=_buy(instrument.id, units="10"))
    resp = client.post("/api/v1/investment-transactions", json=_sell(instrument.id, units="10"))
    assert resp.status_code == 201


def test_sell_may_draw_on_bonus_units(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """buy(10) + bonus(5) → a sell of 12 is ACCEPTED. Bonus units are sellable.

    Bonus units open a zero-cost lot in the ADR-0015 replay that every write runs; getting
    ``bonus`` wrong in ``holdings_service.UNIT_SIGN`` or ``_apply`` would 422 this
    legitimate sell.
    """
    client.post("/api/v1/investment-transactions", json=_buy(instrument.id, units="10"))
    bonus = client.post(
        "/api/v1/investment-transactions",
        # bonus is free units: no price, no cashflow (schema rule).
        json=_buy(
            instrument.id,
            units="5",
            transaction_type="bonus",
            price_per_unit_native=None,
            amount_native_paise=0,
        ),
    )
    assert bonus.status_code == 201, bonus.json()

    resp = client.post("/api/v1/investment-transactions", json=_sell(instrument.id, units="12"))
    assert resp.status_code == 201, resp.json()


def _usd_instrument(session: Session, user: User) -> Instrument:
    inst = Instrument(
        user_id=user.id,
        symbol="AAPL",
        name="Apple",
        asset_class="us_equity",
        currency="USD",
        exchange="NASDAQ",
    )
    session.add(inst)
    session.flush()
    return inst


def test_usd_create_stamps_cached_rate(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    # The route server-stamps fx_rate_to_inr from the USD→INR rate cached on/before the date.
    inst = _usd_instrument(session, seeded_user)
    session.add(
        FxRateQuote(
            date=date(2026, 6, 1),
            from_currency="USD",
            to_currency="INR",
            rate=Decimal("83.5"),
            source="seed",
        )
    )
    session.flush()

    resp = client.post("/api/v1/investment-transactions", json=_buy(inst.id))
    assert resp.status_code == 201
    assert resp.json()["fx_rate_to_inr"] == "83.5"


def test_usd_create_without_cached_rate_422(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    # USD instrument, no cached rate → the route 422s rather than mis-stamp 1.
    inst = _usd_instrument(session, seeded_user)
    resp = client.post("/api/v1/investment-transactions", json=_buy(inst.id))
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "FX for 2026-06-01 isn't available yet; check the network or the proxy"
    )


def _seed_usd_rate(session: Session, on: date, rate: str) -> None:
    session.add(
        FxRateQuote(
            date=on, from_currency="USD", to_currency="INR", rate=Decimal(rate), source="seed"
        )
    )
    session.flush()


def _use_fetcher(fetcher: FxFetcher) -> None:
    # The ``client`` fixture pops this override on teardown.
    app.dependency_overrides[get_fx_fetcher] = lambda: fetcher


def test_failed_fetch_with_gap_over_4_days_refuses(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    inst = _usd_instrument(session, seeded_user)
    _seed_usd_rate(session, date(2026, 5, 11), "83.5")  # 3 weeks before the trade
    calls: list[tuple[date, date]] = []

    def down(s: Session, start: date, end: date) -> FxRefreshResult:
        calls.append((start, end))
        return FxRefreshResult(fetch_errors=1)

    _use_fetcher(down)
    resp = client.post("/api/v1/investment-transactions", json=_buy(inst.id))

    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "FX for 2026-06-01 isn't available yet; check the network or the proxy"
    )
    assert calls == [(date(2026, 5, 12), date(2026, 6, 1))]
    assert session.scalar(select(InvestmentTransaction.id)) is None


def test_usd_create_commits_the_fetched_rates_with_the_row(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    inst = _usd_instrument(session, seeded_user)
    _seed_usd_rate(session, date(2026, 5, 11), "83.5")

    def fetcher(s: Session, start: date, end: date) -> FxRefreshResult:
        s.add(
            FxRateQuote(
                date=end, from_currency="USD", to_currency="INR", rate=Decimal("84"), source="t"
            )
        )
        s.flush()
        return FxRefreshResult(rates_inserted=1)

    _use_fetcher(fetcher)
    resp = client.post("/api/v1/investment-transactions", json=_buy(inst.id))

    assert resp.status_code == 201
    assert resp.json()["fx_rate_to_inr"] == "84"
    session.expire_all()
    assert session.scalar(select(FxRateQuote.rate).where(FxRateQuote.date == date(2026, 6, 1))) == (
        Decimal("84")
    )


def test_usd_trade_in_a_cached_hole_is_fetched_and_stamped_with_its_own_rate(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    inst = _usd_instrument(session, seeded_user)
    _seed_usd_rate(session, date(2026, 5, 11), "83.5")
    _seed_usd_rate(session, date(2026, 6, 29), "90")
    calls: list[tuple[date, date]] = []

    def fetcher(s: Session, start: date, end: date) -> FxRefreshResult:
        calls.append((start, end))
        s.add(
            FxRateQuote(
                date=end, from_currency="USD", to_currency="INR", rate=Decimal("84"), source="t"
            )
        )
        s.flush()
        return FxRefreshResult(rates_inserted=1)

    _use_fetcher(fetcher)
    resp = client.post("/api/v1/investment-transactions", json=_buy(inst.id))

    assert resp.status_code == 201
    assert resp.json()["fx_rate_to_inr"] == "84"
    assert calls == [(date(2026, 5, 12), date(2026, 6, 1))]


def test_usd_trade_dated_near_date_min_is_422_not_500(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    inst = _usd_instrument(session, seeded_user)
    resp = client.post("/api/v1/investment-transactions", json=_buy(inst.id, date="0001-01-05"))
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "FX for 0001-01-05 isn't available yet; check the network or the proxy"
    )


def test_inr_trade_never_fetches(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    calls: list[tuple[date, date]] = []

    def fetcher(s: Session, start: date, end: date) -> FxRefreshResult:
        calls.append((start, end))
        return FxRefreshResult(fetch_errors=1)

    _use_fetcher(fetcher)
    resp = client.post("/api/v1/investment-transactions", json=_buy(instrument.id))

    assert resp.status_code == 201
    assert resp.json()["fx_rate_to_inr"] == "1"
    assert calls == []


def test_unknown_instrument_422(client: TestClient, seeded_user: User) -> None:
    resp = client.post("/api/v1/investment-transactions", json=_buy(999))
    assert resp.status_code == 422
    assert "instrument" in resp.json()["detail"]


def test_over_precise_units_rejected(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    # 9 decimal places exceeds the 8dp storage scale — rejected at the boundary,
    # not silently rounded at bind.
    resp = client.post(
        "/api/v1/investment-transactions", json=_buy(instrument.id, units="1.123456789")
    )
    assert resp.status_code == 422


def test_list_filters_and_date_range(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    client.post("/api/v1/investment-transactions", json=_buy(instrument.id, date="2026-06-01"))
    client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-10",
            "instrument_id": instrument.id,
            "transaction_type": "dividend",
            "units": "0",
            "amount_native_paise": 5_000,
        },
    )
    # Newest-first ordering.
    all_rows = client.get("/api/v1/investment-transactions").json()
    assert [r["date"] for r in all_rows] == ["2026-06-10", "2026-06-01"]
    # Type filter.
    buys = client.get("/api/v1/investment-transactions?transaction_type=buy").json()
    assert len(buys) == 1 and buys[0]["transaction_type"] == "buy"
    # date_from > date_to → 422.
    bad = client.get("/api/v1/investment-transactions?date_from=2026-06-10&date_to=2026-06-01")
    assert bad.status_code == 422


def test_patch_note_only(client: TestClient, seeded_user: User, instrument: Instrument) -> None:
    tid = client.post("/api/v1/investment-transactions", json=_buy(instrument.id)).json()["id"]
    resp = client.patch(f"/api/v1/investment-transactions/{tid}", json={"note": "rebalance"})
    assert resp.status_code == 200
    assert resp.json()["note"] == "rebalance"
    # units is locked (extra="forbid").
    assert (
        client.patch(f"/api/v1/investment-transactions/{tid}", json={"units": "99"}).status_code
        == 422
    )


def test_delete_hard(client: TestClient, seeded_user: User, instrument: Instrument) -> None:
    tid = client.post("/api/v1/investment-transactions", json=_buy(instrument.id)).json()["id"]
    assert client.delete(f"/api/v1/investment-transactions/{tid}").status_code == 204
    assert client.delete(f"/api/v1/investment-transactions/{tid}").status_code == 404
    assert client.get("/api/v1/investment-transactions").json() == []


def _post(client: TestClient, body: dict[str, object]) -> dict:
    resp = client.post("/api/v1/investment-transactions", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _lots(session: Session) -> list[RealisedLot]:
    session.expire_all()
    return list(session.scalars(select(RealisedLot).order_by(RealisedLot.id)))


def test_sell_writes_realised_lots(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    buy = _post(client, _buy(instrument.id, units="10"))
    sell = _post(client, _sell(instrument.id, units="4"))
    (row,) = _lots(session)
    assert (row.sell_txn_id, row.buy_txn_id, row.units) == (sell["id"], buy["id"], Decimal("4"))
    assert row.cost_native_paise == 40_000
    assert row.proceeds_native_paise == 150_000


def test_back_dated_sell_uncovered_at_its_date_422(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """ADR-0015 rule 9: units held today are not the test; the sell's own date is."""
    _post(client, _buy(instrument.id, date="2026-03-01", units="10"))
    resp = client.post(
        "/api/v1/investment-transactions", json=_sell(instrument.id, "10", date="2026-02-01")
    )
    assert resp.status_code == 422
    listed = client.get("/api/v1/investment-transactions").json()
    assert [r["transaction_type"] for r in listed] == ["buy"]
    assert _lots(session) == []


def test_sell_that_uncovers_a_later_sell_422(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    _post(client, _buy(instrument.id, date="2026-01-01", units="10"))
    _post(client, _sell(instrument.id, "10", date="2026-03-01"))
    # The Feb sell is covered by itself, but strips the March sell of its lots.
    resp = client.post(
        "/api/v1/investment-transactions", json=_sell(instrument.id, "5", date="2026-02-01")
    )
    assert resp.status_code == 422
    assert len(client.get("/api/v1/investment-transactions").json()) == 2
    assert len(_lots(session)) == 1


def test_delete_consumed_buy_422_when_the_sell_would_be_uncovered(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    buy = _post(client, _buy(instrument.id, date="2026-01-01", units="10"))
    _post(client, _sell(instrument.id, "10", date="2026-02-01"))
    resp = client.delete(f"/api/v1/investment-transactions/{buy['id']}")
    assert resp.status_code == 422
    assert "without enough units" in resp.json()["detail"]
    assert len(client.get("/api/v1/investment-transactions").json()) == 2
    assert len(_lots(session)) == 1


def test_delete_consumed_buy_204_when_other_lots_cover_the_sell(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    first = _post(client, _buy(instrument.id, date="2026-01-01", units="10"))
    second = _post(client, _buy(instrument.id, date="2026-02-01", units="10"))
    _post(client, _sell(instrument.id, "10", date="2026-03-01"))
    assert [r.buy_txn_id for r in _lots(session)] == [first["id"]]

    assert client.delete(f"/api/v1/investment-transactions/{first['id']}").status_code == 204
    assert [r.buy_txn_id for r in _lots(session)] == [second["id"]]


def _equity(session: Session, seeded_user: User) -> Instrument:
    inst = Instrument(
        user_id=seeded_user.id,
        symbol="INFY",
        name="Infosys",
        asset_class="indian_equity",
        currency="INR",
        exchange="NSE",
    )
    session.add(inst)
    session.commit()
    return inst


def test_reinvestment_buy_leg_nets_intraday_on_indian_equity(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    """The reinvestment endpoint has no asset-class guard, so its ``buy`` leg is a buy like
    any other: against a same-day sell on an equity it nets intraday (ADR-0015 rule 7)."""
    inst = _equity(session, seeded_user)
    buy1 = _post(client, _buy(inst.id, units="10"))
    sell = _post(client, _sell(inst.id, units="4", date="2026-06-02", amount_native_paise=150_000))
    resp = client.post(
        "/api/v1/investment-transactions/reinvestment", json=_reinvest(inst.id, date="2026-06-02")
    )
    assert resp.status_code == 201, resp.text
    reinvest_buy = resp.json()["buy"]

    assert [
        (r.kind, r.sell_txn_id, r.buy_txn_id, r.units, r.cost_native_paise, r.proceeds_native_paise)
        for r in _lots(session)
    ] == [
        ("intraday", sell["id"], reinvest_buy["id"], Decimal("0.8"), 10_000, 30_000),
        ("fifo", sell["id"], buy1["id"], Decimal("3.2"), 32_000, 120_000),
    ]


def test_same_day_sell_posted_before_its_buy_422(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    """ADR-0015 rule 8: manual entry writes one row at a time, so a sell posted before its
    same-day buy is refused: the buy does not exist yet. Once it does, the sell is accepted."""
    inst = _equity(session, seeded_user)
    sell = _sell(inst.id, "4", date="2026-06-01")
    assert client.post("/api/v1/investment-transactions", json=sell).status_code == 422
    _post(client, _buy(inst.id, units="10"))
    _post(client, sell)


def _make_bank_account_and_debit(
    client: TestClient,
    amount_paise: int = -500_000,
    merchant: str = "HDFC Mutual Fund",
    account_name: str | None = None,
) -> tuple[int, int]:
    name = account_name or f"Bank {uuid.uuid4().hex[:8]}"
    acc_res = client.post(
        "/api/v1/accounts",
        json={"name": name, "type": "bank", "opening_balance_paise": 1_000_000},
    )
    assert acc_res.status_code == 201, acc_res.text
    acc_id = acc_res.json()["id"]

    txn_res = client.post(
        "/api/v1/transactions",
        json={
            "account_id": acc_id,
            "date": "2026-06-01",
            "amount_paise": amount_paise,
            "merchant_raw": merchant,
            "transaction_type": "spend",
        },
    )
    assert txn_res.status_code == 201, txn_res.text
    return acc_id, txn_res.json()["id"]


def test_create_investment_transaction_with_linked_spend(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: Creating an investment transaction with linked_spend_txn_id links the bank debit
    and updates its category to Investments & Savings."""
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-100_000)

    buy_payload = _buy(instrument.id, linked_spend_txn_id=spend_id)
    res = client.post("/api/v1/investment-transactions", json=buy_payload)
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["linked_spend_txn_id"] == spend_id

    # Spend transaction's category must now be Investments & Savings
    spend_row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_row is not None
    cat = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert cat is not None
    assert cat.name == "Investments & Savings"


def test_link_and_unlink_endpoints(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: Explicit POST link and unlink endpoints associate and detach bank debits."""
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-100_000)

    # Create unlinked buy
    res = client.post("/api/v1/investment-transactions", json=_buy(instrument.id))
    assert res.status_code == 201
    inv_id = res.json()["id"]
    assert res.json()["linked_spend_txn_id"] is None

    # Link via dedicated endpoint
    link_res = client.post(
        f"/api/v1/investment-transactions/{inv_id}/link",
        json={"spend_transaction_id": spend_id},
    )
    assert link_res.status_code == 200, link_res.text
    assert link_res.json()["linked_spend_txn_id"] == spend_id

    spend_row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_row is not None
    cat = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert cat is not None
    assert cat.name == "Investments & Savings"

    # Unlink via dedicated endpoint -> restores category to Other
    unlink_res = client.post(f"/api/v1/investment-transactions/{inv_id}/unlink")
    assert unlink_res.status_code == 200, unlink_res.text
    assert unlink_res.json()["linked_spend_txn_id"] is None

    session.refresh(spend_row)
    reverted_cat = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert reverted_cat is not None
    assert reverted_cat.name == "Other"


def test_patch_link_and_unlink(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: PATCH /investment-transactions/{id} can link and unlink via
    linked_spend_txn_id."""
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-100_000)

    res = client.post("/api/v1/investment-transactions", json=_buy(instrument.id))
    assert res.status_code == 201
    inv_id = res.json()["id"]

    # PATCH to link
    patch_link = client.patch(
        f"/api/v1/investment-transactions/{inv_id}",
        json={"linked_spend_txn_id": spend_id},
    )
    assert patch_link.status_code == 200
    assert patch_link.json()["linked_spend_txn_id"] == spend_id

    # PATCH with null to unlink
    patch_unlink = client.patch(
        f"/api/v1/investment-transactions/{inv_id}",
        json={"linked_spend_txn_id": None},
    )
    assert patch_unlink.status_code == 200
    assert patch_unlink.json()["linked_spend_txn_id"] is None

    spend_row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_row is not None
    reverted_cat = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert reverted_cat is not None
    assert reverted_cat.name == "Other"


def test_link_validation_rejects_positive_amount_and_non_buy(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: Refuses non-debit (positive amount) transactions and non-acquisition
    investment txns."""
    # Positive amount spend (e.g. cashback or refund)
    _, positive_txn_id = _make_bank_account_and_debit(client, amount_paise=50_000)

    buy_res = client.post(
        "/api/v1/investment-transactions",
        json=_buy(instrument.id, linked_spend_txn_id=positive_txn_id),
    )
    assert buy_res.status_code == 422
    assert "outgoing debit" in buy_res.json()["detail"]

    # Non-buy investment transaction (dividend)
    _, debit_id = _make_bank_account_and_debit(client, amount_paise=-50_000)
    dividend_payload = {
        "date": "2026-06-01",
        "instrument_id": instrument.id,
        "transaction_type": "dividend",
        "units": "0",
        "amount_native_paise": 50_000,
        "linked_spend_txn_id": debit_id,
    }
    div_res = client.post("/api/v1/investment-transactions", json=dividend_payload)
    assert div_res.status_code == 422
    assert "only buy/sip" in div_res.json()["detail"]


def test_delete_investment_transaction_unlinks_spend(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: Deleting a linked investment transaction unlinks the spend debit and restores
    category."""
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-100_000)
    res = client.post(
        "/api/v1/investment-transactions",
        json=_buy(instrument.id, linked_spend_txn_id=spend_id),
    )
    assert res.status_code == 201
    inv_id = res.json()["id"]

    del_res = client.delete(f"/api/v1/investment-transactions/{inv_id}")
    assert del_res.status_code == 204

    spend_row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_row is not None
    cat = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert cat is not None
    assert cat.name == "Other"


def test_multiple_investments_can_link_to_same_spend_and_unlink_keeps_category_while_links_remain(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: N-to-1 cardinality allows multiple SIP buys to link to a shared auto-debit.
    Unlinking one keeps the category as Investments & Savings until the last link is
    detached."""
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-200_000)

    # Buy 1 linked to spend
    buy1 = client.post(
        "/api/v1/investment-transactions",
        json=_buy(
            instrument.id, units="5", amount_native_paise=100_000, linked_spend_txn_id=spend_id
        ),
    ).json()

    # Buy 2 also linked to same spend
    buy2 = client.post(
        "/api/v1/investment-transactions",
        json=_buy(
            instrument.id, units="5", amount_native_paise=100_000, linked_spend_txn_id=spend_id
        ),
    ).json()

    spend_row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_row is not None
    cat = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert cat is not None
    assert cat.name == "Investments & Savings"

    # Unlink Buy 1 -> Buy 2 is still linked, so spend debit category stays
    # Investments & Savings
    client.post(f"/api/v1/investment-transactions/{buy1['id']}/unlink")
    session.refresh(spend_row)
    cat_after_first = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert cat_after_first is not None
    assert cat_after_first.name == "Investments & Savings"

    # Unlink Buy 2 -> No links remain, so spend debit category reverts to Other
    client.post(f"/api/v1/investment-transactions/{buy2['id']}/unlink")
    session.refresh(spend_row)
    cat_after_second = session.scalar(select(Category).where(Category.id == spend_row.category_id))
    assert cat_after_second is not None
    assert cat_after_second.name == "Other"


def test_unlink_does_not_recreate_archived_investment_category_and_reverts_spend(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Spend Seam: Unlinking when Investments & Savings was archived must not insert a new
    Investments & Savings category and still reverts the spend debit to Other."""
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-100_000)
    res = client.post(
        "/api/v1/investment-transactions",
        json=_buy(instrument.id, linked_spend_txn_id=spend_id),
    )
    assert res.status_code == 201
    inv_id = res.json()["id"]

    spend_row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_row is not None
    assert spend_row.category_id is not None
    archived_inv_id = spend_row.category_id

    # User archives the Investments & Savings category after linking
    assert client.delete(f"/api/v1/categories/{archived_inv_id}").status_code == 204

    # Deleting/unlinking the buy must revert spend_row to Other without recreating the category
    assert client.delete(f"/api/v1/investment-transactions/{inv_id}").status_code == 204
    session.expire_all()
    spend_after = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_after is not None
    reverted_cat = session.scalar(select(Category).where(Category.id == spend_after.category_id))
    assert reverted_cat is not None
    assert reverted_cat.name == "Other"

    active_inv = session.scalars(
        select(Category).where(
            Category.user_id == seeded_user.id,
            Category.name == "Investments & Savings",
            Category.kind == "spend",
            Category.archived_at.is_(None),
        )
    ).all()
    assert active_inv == []


def test_relink_to_another_spend_reverts_the_first_spend(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """Re-pointing an investment from debit A to debit B unlinks A: A must not stay stuck in
    Investments & Savings with nothing linked to it."""
    _, spend_a = _make_bank_account_and_debit(client, amount_paise=-100_000)
    _, spend_b = _make_bank_account_and_debit(client, amount_paise=-100_000)
    inv_id = client.post(
        "/api/v1/investment-transactions",
        json=_buy(instrument.id, linked_spend_txn_id=spend_a),
    ).json()["id"]

    res = client.patch(
        f"/api/v1/investment-transactions/{inv_id}", json={"linked_spend_txn_id": spend_b}
    )
    assert res.status_code == 200, res.text
    assert res.json()["linked_spend_txn_id"] == spend_b

    session.expire_all()
    names = {}
    for key, spend_id in (("a", spend_a), ("b", spend_b)):
        row = session.scalar(select(Transaction).where(Transaction.id == spend_id))
        assert row is not None
        cat = session.scalar(select(Category).where(Category.id == row.category_id))
        assert cat is not None
        names[key] = cat.name
    assert names == {"a": "Other", "b": "Investments & Savings"}


def test_link_refuses_negative_income_reversal_and_unconfirmed_spend(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """ADR-0009: a negative income is a reversal, not an outgoing debit. A pending import row
    is not on the board yet. Neither may be linked to an investment."""
    _, reversal_id = _make_bank_account_and_debit(client, amount_paise=-100_000)
    reversal = session.scalar(select(Transaction).where(Transaction.id == reversal_id))
    assert reversal is not None
    reversal.transaction_type = "income"
    _, pending_id = _make_bank_account_and_debit(client, amount_paise=-100_000)
    pending = session.scalar(select(Transaction).where(Transaction.id == pending_id))
    assert pending is not None
    pending.confirmed_at = None
    session.commit()

    for bad_id in (reversal_id, pending_id):
        res = client.post(
            "/api/v1/investment-transactions",
            json=_buy(instrument.id, linked_spend_txn_id=bad_id),
        )
        assert res.status_code == 422, res.text
        assert "outgoing debit" in res.json()["detail"]


def test_unlink_restores_the_auto_category_of_an_imported_spend(
    client: TestClient, seeded_user: User, instrument: Instrument, session: Session
) -> None:
    """A debit the importer auto-tagged goes back to that category on unlink, not to Other."""
    cat_id = client.post("/api/v1/categories", json={"name": "SIP Platform Fees"}).json()["id"]
    _, spend_id = _make_bank_account_and_debit(client, amount_paise=-100_000)
    spend = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend is not None
    spend.category_id = cat_id
    spend.auto_category_id = cat_id
    session.commit()

    inv_id = client.post(
        "/api/v1/investment-transactions",
        json=_buy(instrument.id, linked_spend_txn_id=spend_id),
    ).json()["id"]
    assert client.post(f"/api/v1/investment-transactions/{inv_id}/unlink").status_code == 200

    session.expire_all()
    spend_after = session.scalar(select(Transaction).where(Transaction.id == spend_id))
    assert spend_after is not None
    assert spend_after.category_id == cat_id
