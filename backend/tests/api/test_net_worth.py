"""End-to-end tests for Net Worth endpoints & cross-user tenant isolation (PRD §F8 View 4)."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core import clock
from app.models import (
    Account,
    Category,
    PeerContact,
    PeerEntry,
    Transaction,
    User,
)


def _make_bank(session: Session, user: User, opening_balance_paise: int = 100_000) -> Account:
    acct = Account(
        user_id=user.id,
        name="Axis Savings",
        type="bank",
        opening_balance_paise=opening_balance_paise,
    )
    session.add(acct)
    session.flush()
    return acct


def _make_txn(
    session: Session,
    user: User,
    account: Account,
    amount_paise: int,
    txn_date: date,
    txn_type: str = "spend",
    category_id: int | None = None,
) -> Transaction:
    txn = Transaction(
        user_id=user.id,
        account_id=account.id,
        date=txn_date,
        amount_paise=amount_paise,
        transaction_type=txn_type,
        category_id=category_id,
        merchant_raw="Supermart",
        merchant_normalized="supermart",
        fingerprint=uuid.uuid4().hex,
        source="manual",
        confirmed_at=clock.naive_utcnow(),
    )
    session.add(txn)
    session.flush()
    return txn


def test_net_worth_summary_endpoint(
    client: TestClient, session: Session, seeded_user: User
) -> None:
    """GET /api/v1/net-worth/summary returns headline net worth and category breakdown."""
    bank = _make_bank(session, seeded_user, opening_balance_paise=500_000)
    _make_txn(session, seeded_user, bank, -50_000, date(2026, 4, 1))

    resp = client.get("/api/v1/net-worth/summary")
    assert resp.status_code == 200
    data = resp.json()

    assert data["net_worth_paise"] == 450_000
    assert data["assets_paise"] == 450_000
    assert data["liabilities_paise"] == 0
    assert data["breakdown"]["bank_cash_paise"] == 450_000


def test_net_worth_timeline_endpoint_ranges(
    client: TestClient, session: Session, seeded_user: User
) -> None:
    """GET /api/v1/net-worth/timeline supports 1M, 6M, 1Y, 3Y, 5Y, ALL."""
    bank = _make_bank(session, seeded_user, opening_balance_paise=300_000)
    _make_txn(session, seeded_user, bank, 100_000, date(2026, 1, 10), txn_type="income")

    # 1. 1M (daily)
    resp_1m = client.get("/api/v1/net-worth/timeline?range=1M")
    assert resp_1m.status_code == 200
    data_1m = resp_1m.json()
    assert data_1m["range"] == "1M"
    assert data_1m["interval"] == "daily"
    assert len(data_1m["points"]) >= 30

    # 2. 3Y (weekly)
    resp_3y = client.get("/api/v1/net-worth/timeline?range=3Y")
    assert resp_3y.status_code == 200
    data_3y = resp_3y.json()
    assert data_3y["range"] == "3Y"
    assert data_3y["interval"] == "weekly"


def test_cashflow_waterfall_endpoint(
    client: TestClient, session: Session, seeded_user: User
) -> None:
    """GET /api/v1/dashboards/cashflow-waterfall returns annual inflow-to-wealth data."""
    bank = _make_bank(session, seeded_user, opening_balance_paise=0)
    cat_inc = Category(user_id=seeded_user.id, name="Salary", kind="income", color="#10b981")
    cat_exp = Category(
        user_id=seeded_user.id,
        name="Groceries",
        kind="spend",
        color="#f43f5e",
        nature="variable",
    )
    session.add_all([cat_inc, cat_exp])
    session.flush()

    _make_txn(
        session,
        seeded_user,
        bank,
        2_000_000,
        date(2026, 2, 1),
        txn_type="income",
        category_id=cat_inc.id,
    )
    _make_txn(
        session,
        seeded_user,
        bank,
        -500_000,
        date(2026, 2, 15),
        txn_type="spend",
        category_id=cat_exp.id,
    )

    # Dashboard cashflow waterfall
    resp = client.get("/api/v1/dashboards/cashflow-waterfall?year=2026")
    assert resp.status_code == 200
    data = resp.json()
    assert data["year"] == 2026
    assert data["gross_income_paise"] == 2_000_000
    assert data["total_living_expenses_paise"] == -500_000
    assert data["net_liquid_surplus_paise"] == 1_500_000
    assert len(data["steps"]) >= 3


def test_cashflow_waterfall_reconciles_excluded_income_and_taxes(
    client: TestClient, session: Session, seeded_user: User
) -> None:
    """Waterfall keeps earned income and living spend clean while reconciling
    ``Redemptions & Maturities``, ``Investments & Savings``, and ``Taxes & Prepayments``
    to the exact paisa."""
    bank = _make_bank(session, seeded_user, opening_balance_paise=0)
    cat_sal = Category(
        user_id=seeded_user.id, name="Salary & Bonus", kind="income", color="#008300"
    )
    cat_red = Category(
        user_id=seeded_user.id,
        name="Redemptions & Maturities",
        kind="income",
        color="#0e9488",
        nature="excluded",
    )
    cat_food = Category(
        user_id=seeded_user.id,
        name="Food & Dining",
        kind="spend",
        color="#d95926",
        nature="variable",
    )
    cat_tax = Category(
        user_id=seeded_user.id,
        name="Taxes & Prepayments",
        kind="spend",
        color="#0e9488",
        nature="excluded",
    )
    cat_inv = Category(
        user_id=seeded_user.id,
        name="Investments & Savings",
        kind="spend",
        color="#008300",
        nature="excluded",
    )
    session.add_all([cat_sal, cat_red, cat_food, cat_tax, cat_inv])
    session.flush()

    _make_txn(
        session,
        seeded_user,
        bank,
        1_000_000,
        date(2026, 4, 1),
        txn_type="income",
        category_id=cat_sal.id,
    )
    _make_txn(
        session,
        seeded_user,
        bank,
        500_000,
        date(2026, 4, 5),
        txn_type="income",
        category_id=cat_red.id,
    )
    _make_txn(
        session,
        seeded_user,
        bank,
        -200_000,
        date(2026, 4, 10),
        txn_type="spend",
        category_id=cat_food.id,
    )
    _make_txn(
        session,
        seeded_user,
        bank,
        -150_000,
        date(2026, 4, 12),
        txn_type="spend",
        category_id=cat_tax.id,
    )
    _make_txn(
        session,
        seeded_user,
        bank,
        -300_000,
        date(2026, 4, 15),
        txn_type="spend",
        category_id=cat_inv.id,
    )

    resp = client.get("/api/v1/dashboards/cashflow-waterfall?year=2026")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["gross_income_paise"] == 1_000_000
    assert data["excluded_income_paise"] == 500_000
    assert data["total_living_expenses_paise"] == -200_000
    assert data["excluded_spend_paise"] == -150_000
    assert data["investment_transfers_paise"] == -300_000
    assert data["net_liquid_surplus_paise"] == 850_000
    assert data["steps"][-1]["cumulative_paise"] == data["net_liquid_surplus_paise"]
    step_kinds = {s["label"]: s["kind"] for s in data["steps"]}
    assert step_kinds["Gross Income"] == "income"
    assert step_kinds["Capital Inflows & Redemptions"] == "excluded_income"
    assert step_kinds["Taxes & Excluded Outflows"] == "excluded_spend"
    assert step_kinds["Food & Dining"] == "expense"


def test_net_worth_tenant_isolation(
    client: TestClient, session: Session, seeded_user: User
) -> None:
    """User A data never leaks into User B net worth summary, timeline, or waterfall (ADR-0003)."""
    # 1. User A has 5,00,000 paise in bank
    bank_a = _make_bank(session, seeded_user, opening_balance_paise=500_000)
    _make_txn(session, seeded_user, bank_a, 200_000, date(2026, 3, 1), txn_type="income")

    # Add peer entry for User A
    contact_a = PeerContact(user_id=seeded_user.id, name="Friend A")
    session.add(contact_a)
    session.flush()
    peer_a = PeerEntry(
        user_id=seeded_user.id,
        contact_id=contact_a.id,
        date=date(2026, 3, 2),
        amount_paise=100_000,
        direction="you_gave",
    )
    session.add(peer_a)
    session.flush()

    # User A summary
    resp_a = client.get("/api/v1/net-worth/summary")
    assert resp_a.status_code == 200
    assert resp_a.json()["net_worth_paise"] == 800_000

    # 2. Authenticate as User B via registration
    reg_resp = client.post(
        "/api/v1/auth/register",
        json={"email": "user.b@example.com", "password": "passphrase-123"},
    )
    assert reg_resp.status_code == 201

    # User B summary must be completely empty (0 net worth, 0 assets, 0 liabilities)
    resp_b_summary = client.get("/api/v1/net-worth/summary")
    assert resp_b_summary.status_code == 200
    data_b = resp_b_summary.json()
    assert data_b["net_worth_paise"] == 0
    assert data_b["assets_paise"] == 0
    assert data_b["liabilities_paise"] == 0
    assert data_b["breakdown"]["bank_cash_paise"] == 0
    assert data_b["breakdown"]["peer_receivables_paise"] == 0

    # User B timeline must not contain User A points
    resp_b_timeline = client.get("/api/v1/net-worth/timeline?range=1M")
    assert resp_b_timeline.status_code == 200
    for pt in resp_b_timeline.json()["points"]:
        assert pt["net_worth_paise"] == 0
        assert pt["bank_cash_paise"] == 0

    # User B cashflow waterfall must not contain User A income or expenses
    resp_b_waterfall = client.get("/api/v1/dashboards/cashflow-waterfall?year=2026")
    assert resp_b_waterfall.status_code == 200
    assert resp_b_waterfall.json()["gross_income_paise"] == 0
    assert resp_b_waterfall.json()["total_living_expenses_paise"] == 0


@pytest.mark.parametrize("path", ["/api/v1/net-worth/summary", "/api/v1/net-worth/timeline"])
@pytest.mark.parametrize("as_of", ["9999-12-31", "0001-06-01"])
def test_net_worth_rejects_implausible_as_of(
    client: TestClient, seeded_user: User, path: str, as_of: str
) -> None:
    """The sweep walks day by day from the first record to ``as_of``: year 9999 ran ~3M
    iterations and then overflowed ``date``; year 1 overflowed on the 1-year lookback."""
    resp = client.get(path, params={"as_of": as_of})
    assert resp.status_code == 422, resp.text


def test_net_worth_summary_parity_with_overview(
    client: TestClient,
    session: Session,
    seeded_user: User,
    seeded_categories: list[Category],
    bank_account: Account,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug 4a/4b/4c: summary matches overview on archived peers, future txns, and zero NAV."""
    from datetime import datetime
    from decimal import Decimal

    from app.models import Instrument, InvestmentAccount, InvestmentTransaction

    monkeypatch.setattr(clock, "today", lambda: date(2026, 12, 6))
    income_cat = next(c for c in seeded_categories if c.kind == "income")

    active_peer = PeerContact(user_id=seeded_user.id, name="Rohan")
    archived_peer = PeerContact(
        user_id=seeded_user.id,
        name="ArchivedFriend",
        archived_at=datetime(2026, 12, 2, 10, 0),
    )
    inv_acc = InvestmentAccount(
        user_id=seeded_user.id,
        name="Coin MF",
        account_type="mf_folio",
        provider="zerodha",
        external_account_ref="COIN-NW-1",
        currency="INR",
    )
    zero_nav_inst = Instrument(
        user_id=seeded_user.id,
        symbol="ZERONAV",
        name="Zero NAV Fund",
        asset_class="indian_mf",
        currency="INR",
        exchange="MFCentral",
        pricing_mode="manual",
        current_nav=Decimal("0"),
        nav_updated_at=datetime(2026, 12, 5, 0, 0),
    )
    session.add_all([active_peer, archived_peer, inv_acc, zero_nav_inst])
    session.flush()

    session.add_all(
        [
            PeerEntry(
                user_id=seeded_user.id,
                contact_id=active_peer.id,
                date=date(2026, 12, 1),
                amount_paise=20_000,
                direction="you_gave",
            ),
            PeerEntry(
                user_id=seeded_user.id,
                contact_id=archived_peer.id,
                date=date(2026, 12, 1),
                amount_paise=50_000,
                direction="you_gave",
            ),
            InvestmentTransaction(
                user_id=seeded_user.id,
                account_id=inv_acc.id,
                instrument_id=zero_nav_inst.id,
                transaction_type="buy",
                date=date(2026, 12, 4),
                units=Decimal("10"),
                amount_native_paise=40_000,
                fees_native_paise=0,
                fx_rate_to_inr=Decimal("1"),
            ),
        ]
    )
    _make_txn(
        session,
        seeded_user,
        bank_account,
        30_000,
        date(2026, 12, 10),  # future-dated but confirmed
        txn_type="income",
        category_id=income_cat.id,
    )
    session.commit()

    ov_resp = client.get("/api/v1/dashboards/overview?month=2026-12")
    nw_resp = client.get("/api/v1/net-worth/summary")
    assert ov_resp.status_code == 200
    assert nw_resp.status_code == 200

    ov = ov_resp.json()
    nw = nw_resp.json()
    assert nw["breakdown"]["bank_cash_paise"] == 30_000
    assert nw["breakdown"]["peer_receivables_paise"] == 20_000
    assert nw["breakdown"]["indian_mf_paise"] == 0
    assert nw["net_worth_paise"] == ov["net_worth_paise"] == 50_000
