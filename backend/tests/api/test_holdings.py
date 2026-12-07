"""End-to-end tests for ``GET /api/v1/holdings`` (PRD §F7).

Integration through the router + holdings_service: decimal-as-string
serialization, money-as-int, and the no-price → null path. The FIFO maths are
unit-tested in ``tests/services/test_holdings_service.py``; here we just confirm
the wire shape and that the route composes the service correctly.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from app.core import clock
from app.models import Instrument, User


def test_empty(client: TestClient, seeded_user: User) -> None:
    resp = client.get("/api/v1/holdings")
    assert resp.status_code == 200
    assert resp.json() == {"holdings": []}


def test_holding_after_buy(client: TestClient, seeded_user: User, instrument: Instrument) -> None:
    # instrument fixture has current_nav = 150.
    client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": instrument.id,
            "transaction_type": "buy",
            "units": "10",
            "price_per_unit_native": "100",
            "amount_native_paise": 100_000,
        },
    )
    body = client.get("/api/v1/holdings").json()
    (h,) = body["holdings"]
    assert h["instrument_id"] == instrument.id
    assert h["symbol"] == "INF209K01YV4"
    assert h["currency"] == "INR"
    assert h["net_units"] == "10"  # decimal-as-string
    assert h["avg_cost_native"] == "100"
    assert h["invested_native_paise"] == 100_000  # money-as-int
    assert h["current_nav"] == "150"
    assert h["current_value_native_paise"] == 150_000
    assert h["unrealized_pnl_native_paise"] == 50_000
    assert h["price_pnl_inr_paise"] == 50_000
    assert h["fx_pnl_inr_paise"] == 0
    assert h["supports_price_feed"] is True
    # The fixture's NAV is a manual valuation dated five days ago, on a market-mode fund
    # with no stored closes.
    assert h["price_source"] == "manual"
    assert h["price_as_of"] == (clock.today() - timedelta(days=5)).isoformat()
    assert h["pricing_mode"] == "market"


def test_holding_without_nav_uses_its_trade_price(client: TestClient, seeded_user: User) -> None:
    iid = client.post(
        "/api/v1/instruments",
        json={
            "symbol": "NONAV",
            "name": "No NAV Fund",
            "asset_class": "indian_mf",
            "exchange": "MFCentral",
        },
    ).json()["id"]
    client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": iid,
            "transaction_type": "buy",
            "units": "10",
            "price_per_unit_native": "100",
            "amount_native_paise": 100_000,
        },
    )
    (h,) = client.get("/api/v1/holdings").json()["holdings"]
    # ADR-0022 rule 4: no close and no manual valuation, so the last trade prices it.
    assert h["current_nav"] == "100"
    assert h["current_value_native_paise"] == 100_000
    assert h["unrealized_pnl_native_paise"] == 0
    assert h["price_pnl_inr_paise"] == 0
    assert h["fx_pnl_inr_paise"] == 0
    assert h["invested_native_paise"] == 100_000
    assert h["price_source"] == "trade"
    assert h["price_as_of"] == "2026-06-01"
    assert h["pricing_mode"] == "market"
    # A trade price has no age to warn about. 0 would read as "priced, and current".
    assert h["nav_staleness_days"] is None


def test_holding_without_any_price_nulls_value(client: TestClient, seeded_user: User) -> None:
    iid = client.post(
        "/api/v1/instruments",
        json={
            "symbol": "FREEFUND",
            "name": "Free Units Fund",
            "asset_class": "indian_mf",
            "exchange": "MFCentral",
        },
    ).json()["id"]
    resp = client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": iid,
            "transaction_type": "bonus",
            "units": "10",
            "amount_native_paise": 0,
        },
    )
    assert resp.status_code == 201, resp.text
    (h,) = client.get("/api/v1/holdings").json()["holdings"]
    assert h["current_nav"] is None
    assert h["current_value_native_paise"] is None
    assert h["current_value_inr_paise"] is None
    assert h["price_source"] is None
    assert h["price_as_of"] is None
    assert h["pricing_mode"] == "market"
    assert h["nav_staleness_days"] is None


def test_valuation_age_reaches_the_wire(
    client: TestClient, seeded_user: User, instrument: Instrument
) -> None:
    """The route supplies the ``as_of`` anchor, so the age is server-computed.

    Without it ``compute_holdings`` defaults to ``None`` and /holdings would ship the
    field always-null while the data to fill it sat one argument away — the same
    computed-then-dropped failure this step exists to end. The ``instrument`` fixture
    dates its NAV five days back relative to ``clock.today()``, so the answer is exactly 5
    on any run, and 5 is past ``STALENESS_WARN_DAYS`` — this is a row the UI must tint.
    """
    client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": instrument.id,
            "transaction_type": "buy",
            "units": "10",
            "price_per_unit_native": "100",
            "amount_native_paise": 100_000,
        },
    )
    (h,) = client.get("/api/v1/holdings").json()["holdings"]
    assert h["nav_staleness_days"] == 5


def test_holding_manually_priced_class_supports_price_feed_false(
    client: TestClient, seeded_user: User
) -> None:
    iid = client.post(
        "/api/v1/instruments",
        json={
            "symbol": "HDFCFD",
            "name": "HDFC Fixed Deposit",
            "asset_class": "fd",
            "currency": "INR",
            "exchange": "OTHER",
        },
    ).json()["id"]
    client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-06-01",
            "instrument_id": iid,
            "transaction_type": "buy",
            "units": "1",
            "price_per_unit_native": "100000",
            "amount_native_paise": 10_000_000,
        },
    )
    (h,) = client.get("/api/v1/holdings").json()["holdings"]
    assert h["supports_price_feed"] is False
    assert h["nav_staleness_days"] is None


def test_buy_dated_tomorrow_is_not_held_yet(client: TestClient, seeded_user: User) -> None:
    """A buy dated after today is in neither /holdings nor the overview, and the archive guard
    still sees its units (the replay there is not cut at a day)."""
    tomorrow = (clock.today() + timedelta(days=1)).isoformat()
    overview = f"/api/v1/dashboards/overview?month={clock.today():%Y-%m}"
    iid = client.post(
        "/api/v1/instruments",
        json={
            "symbol": "SOON",
            "name": "Soon Fund",
            "asset_class": "indian_mf",
            "exchange": "MFCentral",
        },
    ).json()["id"]

    def buy(day: str, units: str) -> None:
        resp = client.post(
            "/api/v1/investment-transactions",
            json={
                "date": day,
                "instrument_id": iid,
                "transaction_type": "buy",
                "units": units,
                "price_per_unit_native": "100",
                "amount_native_paise": int(units) * 10_000,
            },
        )
        assert resp.status_code == 201, resp.text

    buy(tomorrow, "10")
    assert client.get("/api/v1/holdings").json() == {"holdings": []}
    assert client.get(overview).json()["portfolio_value_paise"] == 0
    assert client.delete(f"/api/v1/instruments/{iid}").status_code == 409

    buy("2026-06-01", "4")
    (h,) = client.get("/api/v1/holdings").json()["holdings"]
    assert h["net_units"] == "4"
    assert h["current_value_native_paise"] == 40_000
    assert client.get(overview).json()["portfolio_value_paise"] == 40_000
