"""``GET /prices/status`` and ``POST /prices/refresh`` (ADR-0022 rules 15 and 17), and the
nudge that investment writes send to the scheduler (rule 14).

``PRICE_REFRESH_MODE=off`` in the test environment builds no scheduler, so a test that needs
one installs it through the ``get_price_scheduler`` override.
"""

from __future__ import annotations

import time as time_mod
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Literal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_price_scheduler
from app.core.config import get_settings
from app.main import app
from app.models import (
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    MarketCorporateAction,
    PriceSyncRun,
    User,
)
from app.models.market_pricing import PriceErrorCategoryStr
from app.services.market_pricing import PricePoint, ensure_instrument, upsert_prices
from app.services.market_pricing.scheduler import PriceScheduler, SchedulerState
from app.services.market_pricing.sync import SyncResult

_KEY = "INF209K01YV4"  # the ``instrument`` fixture's symbol, which is its price key
_OTHER_USER = uuid.UUID("00000000-0000-0000-0000-000000000099")
_STATUS = "/api/v1/prices/status"
_REFRESH = "/api/v1/prices/refresh"


class RecordingScheduler:
    """Stands in for ``PriceScheduler``: remembers what the routes asked of it."""

    mode: Literal["auto", "manual"] = "auto"

    def __init__(self) -> None:
        self.requests: list[str] = []

    def request(self, trigger: str) -> None:
        self.requests.append(trigger)

    def try_manual(self) -> float | None:
        return None

    def state(self) -> SchedulerState:
        return SchedulerState(running=False, next_slot_at=None, refresh_available_at=None)


@pytest.fixture
def install() -> Iterator[object]:
    def _install(scheduler: object) -> None:
        app.dependency_overrides[get_price_scheduler] = lambda: scheduler

    yield _install
    app.dependency_overrides.pop(get_price_scheduler, None)


def _txn(client: TestClient, instrument_id: int, kind: str, on: str, units: str) -> None:
    body: dict[str, object] = {
        "date": on,
        "instrument_id": instrument_id,
        "transaction_type": kind,
        "units": units,
    }
    if kind in ("buy", "sell"):
        body |= {"price_per_unit_native": "100", "amount_native_paise": 100_000}
    resp = client.post("/api/v1/investment-transactions", json=body)
    assert resp.status_code == 201, resp.text


def _split(session: Session, on: date, numerator: float, denominator: float = 1) -> None:
    market = ensure_instrument(session, _KEY)
    session.add(
        MarketCorporateAction(
            instrument_id=market.id,
            action_date=on,
            numerator=numerator,
            denominator=denominator,
            source="yahoo",
        )
    )
    session.commit()


def _only(client: TestClient) -> dict[str, object]:
    instruments = client.get(_STATUS).json()["instruments"]
    assert len(instruments) == 1
    return instruments[0]


# -- GET /prices/status ------------------------------------------------------


def test_status_requires_a_login(unauth_client: TestClient) -> None:
    assert unauth_client.get(_STATUS).status_code == 401
    assert unauth_client.post(_REFRESH).status_code == 401


def test_status_with_no_runs_and_no_scheduler(client: TestClient) -> None:
    assert client.get(_STATUS).json() == {
        "mode": "off",
        "running": False,
        "next_slot_at": None,
        "refresh_available_at": None,
        "last_run": None,
        "instruments": [],
    }


def test_status_is_tenant_scoped(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    session.add(User(id=_OTHER_USER))
    session.flush()
    session.add(
        Instrument(
            user_id=_OTHER_USER,
            symbol="INF999Z99ZZ9",
            name="Someone else",
            asset_class="indian_mf",
            exchange="MFCentral",
        )
    )
    session.add(
        Instrument(
            user_id=instrument.user_id,
            symbol="OLDFUND",
            name="Archived",
            asset_class="indian_equity",
            exchange="NSE",
            archived_at=datetime(2026, 1, 1),
        )
    )
    session.commit()

    listed = client.get(_STATUS).json()["instruments"]

    assert [i["symbol"] for i in listed] == [instrument.symbol]


def test_status_instrument_and_last_run_shape(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    older = PriceSyncRun(
        trigger="slot", started_at=datetime(2026, 6, 23, 5, 0), outcome="ok", keys_due=9
    )
    newest = PriceSyncRun(
        trigger="manual",
        started_at=datetime(2026, 6, 24, 6, 0, 1),
        finished_at=datetime(2026, 6, 24, 6, 0, 9),
        outcome="partial",
        keys_due=3,
        keys_fetched=2,
        rows_written=40,
        error_categories="network,rate_limited",
    )
    session.add_all([older, newest])
    market = ensure_instrument(session, _KEY)
    market.provider_symbol = "122639"
    category: PriceErrorCategoryStr = "rate_limited"
    market.last_error_category = category
    market.last_error = "429 from https://upstream.example/secret-path"
    upsert_prices(
        session,
        market.id,
        [PricePoint(date(2026, 6, 18), 990_000), PricePoint(date(2026, 6, 19), 1_000_000)],
    )
    session.commit()

    body = client.get(_STATUS).json()

    assert body["last_run"] == {
        "trigger": "manual",
        "started_at": "2026-06-24T06:00:01",
        "finished_at": "2026-06-24T06:00:09",
        "outcome": "partial",
        "keys_due": 3,
        "keys_fetched": 2,
        "rows_written": 40,
        "error_categories": ["network", "rate_limited"],
    }
    assert body["instruments"] == [
        {
            "instrument_id": instrument.id,
            "symbol": _KEY,
            "pricing_mode": "market",
            "price_key": _KEY,
            "as_of": "2026-06-19",
            "error_category": "rate_limited",
            "dead": False,
            "scheme_code": "122639",
            "unmatched_split": None,
        }
    ]
    assert "upstream.example" not in client.get(_STATUS).text  # the raw error never leaves


def _run_row(
    trigger: Literal["boot", "slot", "manual", "nudge", "follow_up"],
    started: datetime,
    *,
    finished: bool = True,
    categories: str = "",
) -> PriceSyncRun:
    return PriceSyncRun(
        trigger=trigger,
        started_at=started,
        finished_at=started if finished else None,
        outcome="partial" if categories else "ok",
        error_categories=categories,
    )


def test_a_no_op_nudge_does_not_hide_a_host_problem(client: TestClient, session: Session) -> None:
    session.add_all(
        [
            _run_row("slot", datetime(2026, 6, 24, 5, 0), categories="rate_limited"),
            _run_row("nudge", datetime(2026, 6, 24, 5, 30)),
        ]
    )
    session.commit()

    last = client.get(_STATUS).json()["last_run"]

    assert (last["trigger"], last["error_categories"]) == ("slot", ["rate_limited"])


def test_a_run_still_in_flight_does_not_replace_last_run(
    client: TestClient, session: Session
) -> None:
    session.add_all(
        [
            _run_row("slot", datetime(2026, 6, 24, 5, 0), categories="rate_limited"),
            _run_row("manual", datetime(2026, 6, 24, 5, 30), finished=False),
        ]
    )
    session.commit()

    last = client.get(_STATUS).json()["last_run"]

    assert (last["trigger"], last["error_categories"]) == ("slot", ["rate_limited"])


def test_a_finished_manual_run_is_the_last_run(client: TestClient, session: Session) -> None:
    session.add_all(
        [
            _run_row("slot", datetime(2026, 6, 24, 5, 0), categories="rate_limited"),
            _run_row("manual", datetime(2026, 6, 24, 5, 30)),
        ]
    )
    session.commit()

    last = client.get(_STATUS).json()["last_run"]

    assert (last["trigger"], last["error_categories"]) == ("manual", [])


def test_only_nudge_runs_means_no_last_run(client: TestClient, session: Session) -> None:
    session.add(_run_row("nudge", datetime(2026, 6, 24, 5, 30)))
    session.commit()

    assert client.get(_STATUS).json()["last_run"] is None


def test_status_for_an_instrument_the_feed_has_not_seen(
    client: TestClient, instrument: Instrument
) -> None:
    row = _only(client)

    assert (row["as_of"], row["error_category"], row["dead"], row["scheme_code"]) == (
        None,
        None,
        False,
        None,
    )


def test_status_instrument_without_a_feed_has_no_price_key(
    client: TestClient, session: Session, seeded_user: User
) -> None:
    session.add(
        Instrument(
            user_id=seeded_user.id,
            symbol="FD1",
            name="Bank FD",
            asset_class="fd",
            exchange="OTHER",
        )
    )
    session.commit()

    row = _only(client)

    assert (row["pricing_mode"], row["price_key"], row["as_of"]) == ("manual", None, None)


def test_status_shows_the_newest_unmatched_split(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _split(session, date(2026, 3, 2), 2)
    _split(session, date(2026, 5, 4), 5, 4)

    row = _only(client)

    assert row["unmatched_split"] == {"date": "2026-05-04", "ratio": 1.25}


def test_a_matching_bonus_hides_the_split(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _split(session, date(2026, 3, 2), 2)
    _txn(client, instrument.id, "bonus", "2026-03-05", "10")  # 10 -> 20, a 2:1 split

    assert _only(client)["unmatched_split"] is None


@pytest.mark.parametrize(
    ("on", "units"),
    [
        ("2026-03-05", "5"),  # 10 -> 15 is 3:2, not the 2:1 the feed reports
        ("2026-03-10", "10"),  # the right ratio, but 8 days after the split
    ],
)
def test_a_bonus_that_does_not_match_leaves_the_split_unmatched(
    client: TestClient, session: Session, instrument: Instrument, on: str, units: str
) -> None:
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _split(session, date(2026, 3, 2), 2)
    _txn(client, instrument.id, "bonus", on, units)

    assert _only(client)["unmatched_split"] == {"date": "2026-03-02", "ratio": 2.0}


def test_a_bonus_a_few_days_before_the_split_date_matches(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _split(session, date(2026, 3, 2), 2)
    _txn(client, instrument.id, "bonus", "2026-02-27", "10")  # recorded on the record date

    assert _only(client)["unmatched_split"] is None


def test_a_split_before_the_user_held_units_is_ignored(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    _split(session, date(2026, 1, 2), 2)
    _txn(client, instrument.id, "buy", "2026-01-05", "10")  # bought after the ex-date

    assert _only(client)["unmatched_split"] is None


def test_a_split_after_the_position_was_sold_is_ignored(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _txn(client, instrument.id, "sell", "2026-02-05", "10")
    _split(session, date(2026, 3, 2), 2)

    assert _only(client)["unmatched_split"] is None


def test_a_reverse_split_is_not_reported(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    """A bonus adds units, so it can never match a ratio of 1 or less: nothing the user can
    record would clear the line."""
    _txn(client, instrument.id, "buy", "2026-01-05", "80")
    _split(session, date(2026, 3, 2), 1, 8)

    assert _only(client)["unmatched_split"] is None


def test_another_users_bonus_on_the_same_price_key_does_not_hide_the_split(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    """Splits are global by price key but the bonus that clears one must be the caller's own."""
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _split(session, date(2026, 3, 2), 2)
    session.add(User(id=_OTHER_USER))
    session.flush()
    other = Instrument(
        user_id=_OTHER_USER,
        symbol=_KEY,
        name="Same fund",
        asset_class="indian_mf",
        exchange="MFCentral",
    )
    account = InvestmentAccount(
        user_id=_OTHER_USER,
        name="Other demat",
        account_type="demat",
        provider="zerodha",
        external_account_ref="OTHER_ACC_99",
    )
    session.add_all([other, account])
    session.flush()
    for kind, on, units in [("buy", date(2026, 1, 5), "10"), ("bonus", date(2026, 3, 2), "10")]:
        session.add(
            InvestmentTransaction(
                user_id=_OTHER_USER,
                account_id=account.id,
                instrument_id=other.id,
                date=on,
                transaction_type=kind,
                units=Decimal(units),
                price_per_unit_native=None if kind == "bonus" else Decimal(100),
                amount_native_paise=0 if kind == "bonus" else 100_000,
                fx_rate_to_inr=Decimal(1),
            )
        )
    session.commit()

    # The other user's bonus implies exactly 2:1 on the same fund, and the caller has none.
    assert _only(client)["unmatched_split"] == {"date": "2026-03-02", "ratio": 2.0}


def test_a_bonus_of_the_callers_own_clears_the_split(
    client: TestClient, session: Session, instrument: Instrument
) -> None:
    _txn(client, instrument.id, "buy", "2026-01-05", "10")
    _split(session, date(2026, 3, 2), 2)
    _txn(client, instrument.id, "bonus", "2026-03-02", "10")

    assert _only(client)["unmatched_split"] is None


# -- POST /prices/refresh ----------------------------------------------------


def test_refresh_is_conflict_when_the_schedule_is_off(client: TestClient) -> None:
    resp = client.post(_REFRESH)

    assert resp.status_code == 409
    assert resp.json()["detail"] == "price refresh is off"


def test_refresh_returns_202_then_429_with_retry_after(client: TestClient, install) -> None:  # noqa: ANN001
    now = datetime(2026, 6, 24, 6, 0, tzinfo=UTC)
    scheduler = PriceScheduler(
        mode="manual",
        refresh_at=time(10, 30),
        run=lambda *, trigger, stop=None: SyncResult(run_id=1, outcome="ok"),
        now=lambda: now,
    )
    install(scheduler)

    first = client.post(_REFRESH)
    second = client.post(_REFRESH)

    assert (first.status_code, first.json()) == (202, {"accepted": True})
    assert second.status_code == 429
    assert second.headers["retry-after"] == "600"
    status = client.get(_STATUS).json()
    assert status["mode"] == "manual"
    assert status["refresh_available_at"] == "2026-06-24T06:10:00"
    assert status["next_slot_at"] is None


def test_status_in_auto_mode_reports_the_next_slot(client: TestClient, install) -> None:  # noqa: ANN001
    scheduler = PriceScheduler(
        mode="auto",
        refresh_at=time(10, 30),
        now=lambda: datetime(2026, 6, 24, 6, 0, tzinfo=UTC),
    )
    install(scheduler)

    body = client.get(_STATUS).json()

    assert (body["mode"], body["next_slot_at"]) == ("auto", "2026-06-25T05:00:00")


# -- lifespan ----------------------------------------------------------------


def test_off_mode_builds_no_scheduler(client: TestClient) -> None:
    assert app.state.price_scheduler is None


def test_the_lifespan_builds_a_scheduler_and_stops_it(
    session_factory: sessionmaker[Session],
    seeded_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(update={"price_refresh_mode": "manual"})
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.SessionLocal", session_factory)

    with TestClient(app):
        scheduler = app.state.price_scheduler
        assert isinstance(scheduler, PriceScheduler)
        assert scheduler.mode == "manual"
        assert scheduler.stopped is False

    assert scheduler.stopped is True  # shutdown stopped it and waited for serve()


def test_a_crashed_scheduler_is_logged_at_once(
    session_factory: sessionmaker[Session],
    seeded_user: User,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def crash(self: PriceScheduler) -> None:
        raise RuntimeError("serve() died")

    settings = get_settings().model_copy(update={"price_refresh_mode": "manual"})
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.SessionLocal", session_factory)
    monkeypatch.setattr(PriceScheduler, "serve", crash)

    def crashes() -> list[str]:
        # The lifespan reconfigures structlog, so read the stdlib records, not capture_logs.
        return [
            r.getMessage() for r in caplog.records if "price_scheduler_crashed" in r.getMessage()
        ]

    with TestClient(app):
        deadline = time_mod.monotonic() + 5
        while not crashes():
            assert time_mod.monotonic() < deadline, "the crash was not logged while the app ran"
            time_mod.sleep(0.01)

    assert len(crashes()) == 1  # and shutdown does not log it a second time
    assert "serve() died" in crashes()[0]


# -- nudges ------------------------------------------------------------------


def test_creating_an_investment_transaction_nudges(
    client: TestClient,
    instrument: Instrument,
    install,  # noqa: ANN001
) -> None:
    scheduler = RecordingScheduler()
    install(scheduler)

    _txn(client, instrument.id, "buy", "2026-01-05", "10")

    assert scheduler.requests == ["nudge"]


def test_a_reinvestment_nudges(client: TestClient, instrument: Instrument, install) -> None:  # noqa: ANN001
    scheduler = RecordingScheduler()
    install(scheduler)

    resp = client.post(
        "/api/v1/investment-transactions/reinvestment",
        json={
            "date": "2026-01-05",
            "instrument_id": instrument.id,
            "amount_native_paise": 10_000,
            "units": "0.8",
            "price_per_unit_native": "125",
        },
    )

    assert resp.status_code == 201, resp.text
    assert scheduler.requests == ["nudge"]


def _patch(client: TestClient, instrument_id: int, body: dict[str, object]) -> None:
    resp = client.patch(f"/api/v1/instruments/{instrument_id}", json=body)
    assert resp.status_code == 200, resp.text


def test_switching_an_instrument_to_market_pricing_nudges(
    client: TestClient,
    instrument: Instrument,
    install,  # noqa: ANN001
) -> None:
    _patch(client, instrument.id, {"pricing_mode": "manual"})
    scheduler = RecordingScheduler()
    install(scheduler)

    _patch(client, instrument.id, {"pricing_mode": "market"})

    assert scheduler.requests == ["nudge"]


def test_filling_a_first_isin_nudges(
    client: TestClient,
    instrument: Instrument,
    install,  # noqa: ANN001
) -> None:
    scheduler = RecordingScheduler()
    install(scheduler)

    _patch(client, instrument.id, {"isin": "INF209K01YV4"})

    assert scheduler.requests == ["nudge"]


def test_other_instrument_edits_do_not_nudge(
    client: TestClient,
    instrument: Instrument,
    install,  # noqa: ANN001
) -> None:
    scheduler = RecordingScheduler()
    install(scheduler)

    _patch(client, instrument.id, {"name": "Renamed"})  # a rename
    _patch(client, instrument.id, {"pricing_mode": "market"})  # already market: nothing changes
    _patch(client, instrument.id, {"pricing_mode": "manual"})  # leaving the feed
    _patch(client, instrument.id, {"current_nav": "151"})  # a manual price

    assert scheduler.requests == []


def test_a_refused_patch_does_not_nudge(
    client: TestClient,
    instrument: Instrument,
    install,  # noqa: ANN001
) -> None:
    _patch(client, instrument.id, {"isin": "INF209K01YV4"})
    scheduler = RecordingScheduler()
    install(scheduler)

    resp = client.patch(f"/api/v1/instruments/{instrument.id}", json={"isin": "INF209K01ZZ9"})

    assert resp.status_code == 422
    assert scheduler.requests == []


def test_a_refused_write_does_not_nudge(
    client: TestClient,
    instrument: Instrument,
    install,  # noqa: ANN001
) -> None:
    scheduler = RecordingScheduler()
    install(scheduler)

    resp = client.post(
        "/api/v1/investment-transactions",
        json={
            "date": "2026-01-05",
            "instrument_id": instrument.id,
            "transaction_type": "sell",
            "units": "1",
            "price_per_unit_native": "100",
            "amount_native_paise": 10_000,
        },
    )

    assert resp.status_code == 422
    assert scheduler.requests == []


def test_an_investment_csv_import_nudges(client: TestClient, install) -> None:  # noqa: ANN001
    scheduler = RecordingScheduler()
    install(scheduler)

    resp = client.post(
        "/api/v1/imports/investments",
        files={
            "file": (
                "tradebook.csv",
                b"date,type,symbol,units,price,amount\n2024-01-01,buy,INFY,10,100,1000\n",
                "text/csv",
            )
        },
        data={"asset_class": "indian_equity"},
    )

    assert resp.status_code == 200, resp.text
    assert scheduler.requests == ["nudge"]


def test_a_csv_import_that_adds_nothing_does_not_nudge(client: TestClient, install) -> None:  # noqa: ANN001
    scheduler = RecordingScheduler()
    install(scheduler)
    csv = b"date,type,symbol,units,price,amount\n2024-01-01,buy,INFY,10,100,1000\n"
    files = {"file": ("tradebook.csv", csv, "text/csv")}
    client.post("/api/v1/imports/investments", files=files, data={"asset_class": "indian_equity"})
    scheduler.requests.clear()

    again = client.post(
        "/api/v1/imports/investments", files=files, data={"asset_class": "indian_equity"}
    )

    assert again.json()["txns_imported"] == 0
    assert scheduler.requests == []
