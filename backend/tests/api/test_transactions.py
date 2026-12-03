"""End-to-end tests for ``GET /api/v1/transactions`` (PRD §F1 read path).

Seeds rows directly via the ``session`` fixture (no need to round-trip
through ``POST /imports`` per test — that's covered by
``test_imports.py`` and ``test_slice.py``). Each test asserts one
contract of the read endpoint: filters, ordering, pagination, flat
shape.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core import clock
from app.models import (
    Account,
    Category,
    CategoryKindStr,
    Label,
    MerchantAlias,
    MerchantTagMap,
    Transaction,
    TransactionLabel,
    User,
)
from app.schemas.transactions import MAX_LABELS_PER_TXN
from app.services.bulk_categorise import BULK_MAX
from app.services.fingerprint import transaction_fingerprint
from app.services.merchant import normalize_merchant
from app.services.reconciliation_service import auto_link_cc_bill, pair_existing_rows

_WRONG_KIND_DETAIL = "category not found, archived, or wrong kind for this transaction"

# Sentinel for the "use now()" default — distinct from caller-supplied None
# (None = pending row in the review queue, intentionally).
_DEFAULT_CONFIRMED: Any = object()


def _make_txn(
    *,
    user_id: UUID,
    account_id: int,
    txn_date: date,
    amount_paise: int,
    fingerprint: str,
    transaction_type: str = "spend",
    merchant_raw: str = "TEST MERCHANT",
    category_id: int | None = None,
    confirmed_at: datetime | None = _DEFAULT_CONFIRMED,
) -> Transaction:
    # Route through the real normalize_merchant so any future test that
    # asserts fingerprint parity with import_service paths stays consistent.
    #
    # Default `confirmed_at = now()` keeps existing GET /transactions tests
    # green under the board's `confirmed_at IS NOT NULL` filter. Callers
    # building pending-queue rows pass `confirmed_at=None` explicitly.
    return Transaction(
        user_id=user_id,
        account_id=account_id,
        date=txn_date,
        amount_paise=amount_paise,
        transaction_type=transaction_type,
        merchant_raw=merchant_raw,
        merchant_normalized=normalize_merchant(merchant_raw),
        category_id=category_id,
        fingerprint=fingerprint,
        source="import",
        confirmed_at=(datetime.now(UTC) if confirmed_at is _DEFAULT_CONFIRMED else confirmed_at),
    )


def test_list_empty(
    client: TestClient,
    seeded_user: User,
) -> None:
    resp = client.get("/api/v1/transactions")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_newest_first(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 1, 1),
                amount_paise=-100,
                fingerprint="fp-jan",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 1),
                amount_paise=-200,
                fingerprint="fp-may",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 3, 1),
                amount_paise=-300,
                fingerprint="fp-mar",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions")
    assert resp.status_code == 200
    dates = [row["date"] for row in resp.json()]
    assert dates == ["2026-05-01", "2026-03-01", "2026-01-01"]


def test_list_same_date_tiebreak_by_id_desc(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    same_day = date(2026, 4, 15)
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=same_day,
                amount_paise=-100,
                fingerprint="fp-first",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=same_day,
                amount_paise=-200,
                fingerprint="fp-second",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions")
    assert resp.status_code == 200
    ids = [row["id"] for row in resp.json()]
    assert ids == sorted(ids, reverse=True)


def test_list_filter_by_account(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    card_a = Account(
        user_id=seeded_user.id,
        name="Card A",
        type="credit_card",
        issuer="axis",
        last4="1111",
    )
    card_b = Account(
        user_id=seeded_user.id,
        name="Card B",
        type="credit_card",
        issuer="axis",
        last4="2222",
    )
    session.add_all([card_a, card_b])
    session.commit()
    session.refresh(card_a)
    session.refresh(card_b)

    session.add_all(
        [
            _make_txn(
                user_id=seeded_user.id,
                account_id=card_a.id,
                txn_date=date(2026, 4, 1),
                amount_paise=-100,
                fingerprint="fp-a",
            ),
            _make_txn(
                user_id=seeded_user.id,
                account_id=card_b.id,
                txn_date=date(2026, 4, 1),
                amount_paise=-200,
                fingerprint="fp-b",
            ),
        ]
    )
    session.commit()

    resp = client.get(f"/api/v1/transactions?account_id={card_a.id}")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["account_id"] == card_a.id


def test_list_filter_by_category(
    client: TestClient,
    axis_account: Account,
    seeded_categories: list[Category],
    session: Session,
) -> None:
    """Drilldown filter for the F8 spend-by-category surface."""
    food = next(c for c in seeded_categories if c.name == "Food")
    transport = next(c for c in seeded_categories if c.name == "Transport")
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 10),
                amount_paise=-15000,
                fingerprint="fp-food",
                category_id=food.id,
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 11),
                amount_paise=-9000,
                fingerprint="fp-transport",
                category_id=transport.id,
            ),
        ]
    )
    session.commit()

    resp = client.get(f"/api/v1/transactions?category_id={food.id}")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["category_id"] == food.id


def test_list_filter_by_parent_category_includes_subcategories(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """?category_id=<parent_id> returns txns assigned to parent AND all its child subcategories."""
    parent = _seed_category(session, axis_account.user_id, name="Food & Dining")
    groceries = Category(
        user_id=axis_account.user_id,
        name="Groceries",
        kind="spend",
        parent_id=parent.id,
        is_seeded=False,
    )
    restaurants = Category(
        user_id=axis_account.user_id,
        name="Restaurants",
        kind="spend",
        parent_id=parent.id,
        is_seeded=False,
    )
    other = _seed_category(session, axis_account.user_id, name="Transport")
    session.add_all([groceries, restaurants])
    session.commit()
    session.refresh(groceries)
    session.refresh(restaurants)

    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 10),
                amount_paise=-1000,
                fingerprint="fp-parent-direct",
                category_id=parent.id,
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 11),
                amount_paise=-2000,
                fingerprint="fp-groceries",
                category_id=groceries.id,
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 12),
                amount_paise=-3000,
                fingerprint="fp-restaurants",
                category_id=restaurants.id,
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 13),
                amount_paise=-4000,
                fingerprint="fp-other",
                category_id=other.id,
            ),
        ]
    )
    session.commit()

    # Query parent -> gets direct parent + groceries + restaurants (3 txns)
    resp = client.get(f"/api/v1/transactions?category_id={parent.id}")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 3
    cat_ids = {r["category_id"] for r in rows}
    assert cat_ids == {parent.id, groceries.id, restaurants.id}

    # Query subcategory directly -> gets only that subcategory (1 txn)
    resp_sub = client.get(f"/api/v1/transactions?category_id={groceries.id}")
    assert resp_sub.status_code == 200
    rows_sub = resp_sub.json()
    assert len(rows_sub) == 1
    assert rows_sub[0]["category_id"] == groceries.id


def test_list_filter_by_label(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """?label_id=<id> returns only transactions carrying that label (EXISTS filter)."""
    tagged = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=-15000,
        fingerprint="fp-tagged",
    )
    plain = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 11),
        amount_paise=-9000,
        fingerprint="fp-plain",
    )
    session.add_all([tagged, plain])
    session.commit()
    label = Label(user_id=axis_account.user_id, name="travel")
    session.add(label)
    session.flush()
    session.add(
        TransactionLabel(transaction_id=tagged.id, label_id=label.id, user_id=axis_account.user_id)
    )
    session.commit()

    resp = client.get(f"/api/v1/transactions?label_id={label.id}")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["id"] == tagged.id
    assert {lab["name"] for lab in rows[0]["labels"]} == {"travel"}


def test_list_filter_by_category_no_matches_returns_empty(
    client: TestClient,
    axis_account: Account,
    seeded_categories: list[Category],
    session: Session,
) -> None:
    """An unknown ``category_id`` returns []; no 404.

    Mirrors the ?account_id= filter: a filter with no matches yields an
    empty result rather than 404. Keeps the drilldown URL stable across a
    "user typo" race without making the frontend handle two distinct empty
    states. The cross-user case is its own test, immediately below.

    An **archived** category is deliberately NOT an empty case: the filter
    subquery in ``transactions.py`` predicates on ``user_id`` and the
    parent/self id only, never ``archived_at``. Archiving is soft
    (ADR-0012) — the rows keep their ``category_id``, so a drilldown into a
    just-archived category still shows its history, and an archived child's
    spend still rolls up under its parent. Don't "fix" that into a filter.
    """
    session.add(
        _make_txn(
            user_id=axis_account.user_id,
            account_id=axis_account.id,
            txn_date=date(2026, 5, 10),
            amount_paise=-15000,
            fingerprint="fp-only",
            category_id=None,
        )
    )
    session.commit()

    # Defensively above any seeded id rather than a bare constant.
    unknown_id = max(c.id for c in seeded_categories) + 10_000
    resp = client.get(f"/api/v1/transactions?category_id={unknown_id}")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_filter_by_category_cross_user_parent_returns_empty_not_other_users_rows(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """4.4 / ADR-0003: filtering by ANOTHER user's PARENT category id must yield [], never
    that user's transactions — and never a 403, which would be an existence oracle.

    This is the ``Category.parent_id == category_id`` half of the rollup subquery added for
    the two-level hierarchy (ADR-0012); ``transactions.py`` carries a comment claiming
    ``Category.user_id == user_id`` keeps it tenant-isolated, but nothing asserted it before
    this test. Seeds a parent + child under a second user, each holding a transaction, then
    queries as the seeded ``client`` user by the foreign parent's id.
    """
    other_user = User(id=uuid4())
    session.add(other_user)
    session.flush()
    other_account = Account(
        user_id=other_user.id,
        name="Foreign CC",
        type="credit_card",
        issuer="axis",
        last4="9996",
    )
    session.add(other_account)
    session.flush()
    other_parent = Category(
        color="#2a78d6",
        user_id=other_user.id,
        name="Foreign Parent",
        kind="spend",
        nature="variable",
        is_seeded=False,
    )
    session.add(other_parent)
    session.flush()
    other_child = Category(
        user_id=other_user.id,
        name="Foreign Child",
        kind="spend",
        parent_id=other_parent.id,
        is_seeded=False,
    )
    session.add(other_child)
    session.flush()
    session.add_all(
        [
            _make_txn(
                user_id=other_user.id,
                account_id=other_account.id,
                txn_date=date(2026, 5, 10),
                amount_paise=-1000,
                fingerprint="fp-foreign-parent-direct",
                category_id=other_parent.id,
            ),
            _make_txn(
                user_id=other_user.id,
                account_id=other_account.id,
                txn_date=date(2026, 5, 11),
                amount_paise=-2000,
                fingerprint="fp-foreign-child",
                category_id=other_child.id,
            ),
        ]
    )
    session.commit()

    resp = client.get(f"/api/v1/transactions?category_id={other_parent.id}")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_filter_date_range_inclusive(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 1, 15),
                amount_paise=-100,
                fingerprint="fp-jan",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 3, 15),
                amount_paise=-200,
                fingerprint="fp-mar",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 15),
                amount_paise=-300,
                fingerprint="fp-may",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions?date_from=2026-03-15&date_to=2026-05-15")
    assert resp.status_code == 200
    dates = [row["date"] for row in resp.json()]
    assert set(dates) == {"2026-03-15", "2026-05-15"}


def test_list_invalid_date_range_422(
    client: TestClient,
    seeded_user: User,
) -> None:
    resp = client.get("/api/v1/transactions?date_from=2026-05-01&date_to=2026-01-01")
    assert resp.status_code == 422
    assert resp.json()["detail"] == "date_from must be <= date_to"


def test_list_pagination_offset_limit(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, day),
                amount_paise=-100 * day,
                fingerprint=f"fp-day-{day}",
            )
            for day in range(1, 6)
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions?limit=2&offset=2")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 2
    # Newest-first ordering — day 5 + day 4 are pages [0..1]; offset 2/limit 2 → day 3 + day 2.
    assert [row["date"] for row in rows] == ["2026-05-03", "2026-05-02"]


def test_list_limit_cap_rejected(
    client: TestClient,
    seeded_user: User,
) -> None:
    resp = client.get("/api/v1/transactions?limit=501")
    assert resp.status_code == 422


def test_list_flat_shape_omits_internal_fields(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    session.add(
        _make_txn(
            user_id=axis_account.user_id,
            account_id=axis_account.id,
            txn_date=date(2026, 4, 10),
            amount_paise=-99950,
            fingerprint="fp-shape",
        )
    )
    session.commit()

    resp = client.get("/api/v1/transactions")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert set(rows[0].keys()) == {
        "id",
        "account_id",
        "date",
        "amount_paise",
        "transaction_type",
        "merchant_raw",
        "category_id",
        # Denormalised display names for `category_id`, resolved without the
        # `archived_at` filter so an archived category still renders its real name
        # instead of "Uncategorized" (see `_to_read` / `resolve_category_labels`).
        "category_name",
        "category_parent_name",
        "transfer_pair_id",
        "refund_of_id",
        "labels",
        "card_bill_link_offered",
    }
    # Belt-and-braces: PRD §F4 says fingerprint stays internal; user_id
    # never leaks single-user-v1 → multi-user-v2 boundary either.
    assert "user_id" not in rows[0]
    assert "fingerprint" not in rows[0]
    assert "merchant_normalized" not in rows[0]
    # auto_category_id is an internal acceptance-metric field, never on the wire.
    assert "auto_category_id" not in rows[0]


def test_list_positive_spend_serialises_as_a_refund(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A refund is `spend`-typed with a positive amount (ADR-0009), alongside
    a same-date ordinary (negative) spend — both keep type `spend`, so the
    row is identified by fingerprint, not by a distinct type value."""
    same_day = date(2026, 4, 20)
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=same_day,
                amount_paise=-45000,
                fingerprint="fp-spend",
                transaction_type="spend",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=same_day,
                amount_paise=99950,
                fingerprint="fp-refund",
                transaction_type="spend",
                merchant_raw="REFUND MERCHANT",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions")
    assert resp.status_code == 200
    by_merchant = {row["merchant_raw"]: row for row in resp.json()}
    refund = by_merchant["REFUND MERCHANT"]
    assert refund["transaction_type"] == "spend"
    assert refund["amount_paise"] == 99950


def test_list_filter_by_transaction_type(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """`?transaction_type=spend` excludes income and returns both signs.

    The /expenses board's server-side filter: income/transfer rows live on a
    separate surface, so the board requests `spend` only — which nets refunds
    (positive) and ordinary spends (negative) together, the same netting view
    as before ADR-0009 collapsed the two into one type.
    """
    day = date(2026, 5, 12)
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=day,
                amount_paise=-45000,
                fingerprint="fp-spend",
                transaction_type="spend",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=day,
                amount_paise=12000,
                fingerprint="fp-refund",
                transaction_type="spend",
                merchant_raw="REFUND MERCHANT",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=day,
                amount_paise=500000,
                fingerprint="fp-income",
                transaction_type="income",
                merchant_raw="PAYROLL",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions?transaction_type=spend")
    assert resp.status_code == 200
    rows = resp.json()
    assert {row["transaction_type"] for row in rows} == {"spend"}  # income excluded
    amounts = sorted(row["amount_paise"] for row in rows)
    assert amounts == [-45000, 12000]


def test_list_filter_by_transaction_type_and_amount_sign_isolates_refunds(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """`?transaction_type=spend&amount_sign=positive` is the refund-only view.

    `amount_sign` is orthogonal to `transaction_type` — composing the two is
    how the board's "Refunds" filter is expressed now that there is no
    `refund` value to request (ADR-0009). Stays tenant-isolated: a positive
    spend belonging to another user must never leak in (ADR-0003).
    """
    day = date(2026, 5, 12)
    other_user = User(id=uuid4())
    session.add(other_user)
    session.flush()
    other_account = Account(
        user_id=other_user.id,
        name="Foreign CC",
        type="credit_card",
        issuer="axis",
        last4="9998",
    )
    session.add(other_account)
    session.flush()
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=day,
                amount_paise=-45000,
                fingerprint="fp-spend",
                transaction_type="spend",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=day,
                amount_paise=12000,
                fingerprint="fp-refund",
                transaction_type="spend",
                merchant_raw="REFUND MERCHANT",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=day,
                amount_paise=500000,
                fingerprint="fp-income",
                transaction_type="income",
                merchant_raw="PAYROLL",
            ),
            # Another user's positive spend — must not leak into this user's
            # refund-only view.
            _make_txn(
                user_id=other_user.id,
                account_id=other_account.id,
                txn_date=day,
                amount_paise=30000,
                fingerprint="fp-other-refund",
                transaction_type="spend",
                merchant_raw="OTHER USER REFUND",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions?transaction_type=spend&amount_sign=positive")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["amount_paise"] == 12000
    assert rows[0]["transaction_type"] == "spend"

    resp_neg = client.get("/api/v1/transactions?transaction_type=spend&amount_sign=negative")
    assert resp_neg.status_code == 200
    neg_rows = resp_neg.json()
    assert len(neg_rows) == 1
    assert neg_rows[0]["amount_paise"] == -45000


def test_list_filter_transaction_type_omitted_returns_all(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Omitting the param → None → no filter (show all types).

    The safe "show everything" path is *omitting* the param, not sending it
    empty: `?transaction_type=` parses to `[""]` and 422s on the Literal (see
    the bogus/empty test below). The frontend must omit, not blank, to get all.
    """
    session.add_all(
        [
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 12),
                amount_paise=-45000,
                fingerprint="fp-spend",
                transaction_type="spend",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 12),
                amount_paise=500000,
                fingerprint="fp-income",
                transaction_type="income",
                merchant_raw="PAYROLL",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/v1/transactions")
    assert resp.status_code == 200
    assert len(resp.json()) == 2  # both types returned — no filter applied


def test_list_filter_transaction_type_transfer_only(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """``?transaction_type=transfer`` returns both legs of a pair, nothing else.

    This is the exact param the board's Transfers filter chip emits. Transfer
    rows are otherwise unreachable from the UI: they are excluded from the
    Spending and Income views by construction, so without this filter a
    mis-detected F4a auto-link has no surface to be inspected or deleted from.
    """
    bank_leg = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 12),
        amount_paise=-250000,
        fingerprint="fp-transfer-bank",
        transaction_type="transfer",
        merchant_raw="CC PAYMENT",
    )
    card_leg = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 12),
        amount_paise=250000,
        fingerprint="fp-transfer-card",
        transaction_type="transfer",
        merchant_raw="PAYMENT RECEIVED",
    )
    session.add_all(
        [
            bank_leg,
            card_leg,
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 12),
                amount_paise=-45000,
                fingerprint="fp-spend",
                transaction_type="spend",
            ),
            _make_txn(
                user_id=axis_account.user_id,
                account_id=axis_account.id,
                txn_date=date(2026, 5, 12),
                amount_paise=500000,
                fingerprint="fp-income",
                transaction_type="income",
                merchant_raw="PAYROLL",
            ),
        ]
    )
    # Pair the two legs symmetrically, as auto_link_cc_bill does — ids only
    # exist after the flush, so the link is a second step.
    session.flush()
    bank_leg.transfer_pair_id = card_leg.id
    card_leg.transfer_pair_id = bank_leg.id
    session.commit()

    resp = client.get("/api/v1/transactions?transaction_type=transfer")
    assert resp.status_code == 200
    body = resp.json()
    # Both legs present, spend/income excluded. `transfer_pair_id` is not on the
    # wire yet (it lands with the board's unlink control), so the legs are
    # identified by merchant.
    assert {row["transaction_type"] for row in body} == {"transfer"}
    assert {row["merchant_raw"] for row in body} == {
        "CC PAYMENT",
        "PAYMENT RECEIVED",
    }


@pytest.mark.parametrize("value", ["bogus", ""])
def test_list_filter_transaction_type_invalid_422(
    value: str,
    client: TestClient,
    seeded_user: User,
) -> None:
    """Unknown value AND an empty value both 422 via the Literal type.

    `?transaction_type=` → `[""]`; `""` is not a member of TransactionTypeStr,
    so it's rejected with no manual validation.
    """
    resp = client.get(f"/api/v1/transactions?transaction_type={value}")
    assert resp.status_code == 422


def _seed_one(
    session: Session,
    *,
    axis_account: Account,
    fingerprint: str = "fp-patch",
    labels: tuple[str, ...] = (),
) -> Transaction:
    txn = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 10),
        amount_paise=-12345,
        fingerprint=fingerprint,
    )
    session.add(txn)
    session.commit()
    session.refresh(txn)
    for name in labels:
        lbl = Label(user_id=axis_account.user_id, name=name)
        session.add(lbl)
        session.flush()
        session.add(
            TransactionLabel(transaction_id=txn.id, label_id=lbl.id, user_id=axis_account.user_id)
        )
    if labels:
        session.commit()
    return txn


def test_patch_transaction_sets_labels(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    txn = _seed_one(session, axis_account=axis_account)
    resp = client.patch(
        f"/api/v1/transactions/{txn.id}", json={"labels": ["#Online", "restaurant"]}
    )
    assert resp.status_code == 200
    # Names are normalized (lowercased, '#' stripped) and returned as objects.
    assert [lab["name"] for lab in resp.json()["labels"]] == ["online", "restaurant"]

    follow = client.get("/api/v1/transactions").json()
    assert {lab["name"] for lab in follow[0]["labels"]} == {"online", "restaurant"}


def test_patch_transaction_replace_set(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """PATCH labels is a REPLACE-set: {a,b} → {b,c} removes a, keeps b, adds c."""
    txn = _seed_one(session, axis_account=axis_account, labels=("a", "b"))
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": ["b", "c"]})
    assert resp.status_code == 200
    assert {lab["name"] for lab in resp.json()["labels"]} == {"b", "c"}


def test_patch_transaction_clears_labels_with_empty_list(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    txn = _seed_one(session, axis_account=axis_account, labels=("keep",))
    pre = client.get("/api/v1/transactions").json()
    assert {lab["name"] for lab in pre[0]["labels"]} == {"keep"}

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": []})
    assert resp.status_code == 200
    assert resp.json()["labels"] == []


def test_patch_transaction_clears_labels_with_null(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """PATCH labels=null clears the set — the `| None` is load-bearing (null =
    clear, omitted = leave-alone via exclude_unset)."""
    txn = _seed_one(session, axis_account=axis_account, labels=("keep",))
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": None})
    assert resp.status_code == 200
    assert resp.json()["labels"] == []


def test_patch_transaction_label_too_long_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A name over 64 chars 422s at the boundary (matches POST /labels) rather
    than silently truncating in normalize_label_name."""
    txn = _seed_one(session, axis_account=axis_account)
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": ["x" * 65]})
    assert resp.status_code == 422


def test_patch_transaction_too_many_labels_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A list over MAX_LABELS_PER_TXN 422s before resolve_label_names builds an
    oversized IN clause."""
    txn = _seed_one(session, axis_account=axis_account)
    labels = [f"t{i}" for i in range(MAX_LABELS_PER_TXN + 1)]
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": labels})
    assert resp.status_code == 422


def test_post_transaction_label_too_long_422(
    client: TestClient,
    axis_account: Account,
) -> None:
    resp = client.post(
        "/api/v1/transactions", json=_post_body(account_id=axis_account.id, labels=["x" * 65])
    )
    assert resp.status_code == 422


def test_post_transaction_too_many_labels_422(
    client: TestClient,
    axis_account: Account,
) -> None:
    labels = [f"t{i}" for i in range(MAX_LABELS_PER_TXN + 1)]
    resp = client.post(
        "/api/v1/transactions", json=_post_body(account_id=axis_account.id, labels=labels)
    )
    assert resp.status_code == 422


def test_patch_transaction_omitted_labels_no_change(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """exclude_unset: a PATCH that omits `labels` must NOT clear existing labels."""
    cat = _seed_category(session, axis_account.user_id)
    txn = _seed_one(session, axis_account=axis_account, labels=("keep",))
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": cat.id})
    assert resp.status_code == 200
    assert {lab["name"] for lab in resp.json()["labels"]} == {"keep"}


def test_patch_transaction_unknown_id_404(
    client: TestClient,
    seeded_user: User,
) -> None:
    resp = client.patch("/api/v1/transactions/9999", json={"labels": ["x"]})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "transaction not found"


def test_patch_transaction_unknown_field_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """TransactionUpdate has extra='forbid' so typos surface immediately."""
    txn = _seed_one(session, axis_account=axis_account)
    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"label": ["typo"]},  # singular — would silently no-op without forbid
    )
    assert resp.status_code == 422


def test_patch_transaction_foreign_user_returns_404(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    """A txn belonging to another user is unreachable via PATCH (404, not leak)."""
    other_user = User(id=uuid4())
    session.add(other_user)
    session.flush()
    foreign_account = Account(
        user_id=other_user.id,
        name="Foreign CC",
        type="credit_card",
        issuer="axis",
        last4="9999",
    )
    session.add(foreign_account)
    session.flush()
    foreign_txn = _make_txn(
        user_id=other_user.id,
        account_id=foreign_account.id,
        txn_date=date(2026, 4, 1),
        amount_paise=-100,
        fingerprint="fp-foreign",
    )
    session.add(foreign_txn)
    session.commit()
    session.refresh(foreign_txn)

    resp = client.patch(f"/api/v1/transactions/{foreign_txn.id}", json={"labels": ["hack"]})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "transaction not found"

    # The rejected request created no label (get-or-create never ran).
    assert session.scalars(select(Label)).all() == []


# ---------------------------------------------------------------------------
# PATCH /transactions/{id} — category_id edits
# ---------------------------------------------------------------------------


def _seed_category(
    session: Session,
    user_id: UUID,
    name: str = "Food",
    kind: CategoryKindStr = "spend",
) -> Category:
    cat = Category(
        color="#2a78d6",
        user_id=user_id,
        name=name,
        kind=kind,
        nature="variable" if kind == "spend" else None,
        is_seeded=False,
    )
    session.add(cat)
    session.commit()
    session.refresh(cat)
    return cat


def test_patch_transaction_sets_category_id(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    txn = _seed_one(session, axis_account=axis_account)
    cat = _seed_category(session, axis_account.user_id)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": cat.id})
    assert resp.status_code == 200
    assert resp.json()["category_id"] == cat.id

    follow = client.get("/api/v1/transactions").json()
    assert follow[0]["category_id"] == cat.id


def test_patch_transaction_clears_category_id_with_null(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    cat = _seed_category(session, axis_account.user_id)
    txn = _seed_one(session, axis_account=axis_account)
    txn.category_id = cat.id
    session.commit()

    pre = client.get("/api/v1/transactions").json()
    assert pre[0]["category_id"] == cat.id

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": None})
    assert resp.status_code == 200
    assert resp.json()["category_id"] is None


def test_patch_transaction_omitted_category_id_no_change(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """exclude_unset honours omission — patching only `labels` leaves category alone."""
    cat = _seed_category(session, axis_account.user_id)
    txn = _seed_one(session, axis_account=axis_account)
    txn.category_id = cat.id
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": ["x"]})
    assert resp.status_code == 200
    assert resp.json()["category_id"] == cat.id


def test_patch_transaction_unknown_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    txn = _seed_one(session, axis_account=axis_account)
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": 99999})
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_patch_transaction_foreign_user_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Cross-user category id is rejected — FK alone would NOT catch this."""
    other = User(id=uuid4())
    session.add(other)
    session.flush()
    foreign_cat = Category(
        color="#2a78d6",
        user_id=other.id,
        name="ForeignFood",
        nature="variable",
        is_seeded=False,
    )
    session.add(foreign_cat)
    session.commit()
    session.refresh(foreign_cat)

    txn = _seed_one(session, axis_account=axis_account)
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": foreign_cat.id})
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_patch_transaction_archived_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    cat = _seed_category(session, axis_account.user_id)
    cat.archived_at = datetime.now(UTC)
    session.commit()

    txn = _seed_one(session, axis_account=axis_account)
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": cat.id})
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_patch_transaction_both_fields_atomic(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    cat = _seed_category(session, axis_account.user_id)
    txn = _seed_one(session, axis_account=axis_account)

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"labels": ["lunch"], "category_id": cat.id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [lab["name"] for lab in body["labels"]] == ["lunch"]
    assert body["category_id"] == cat.id


def test_patch_transaction_invalid_category_id_short_circuits_before_writes(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory,  # noqa: ANN001
) -> None:
    """Pre-flight rejects the bad category_id before any label/column write.

    Labels stay at their prior value because nothing was written — the
    category pre-flight 422s before the setattr loop and the label replace.
    """
    txn = _seed_one(session, axis_account=axis_account, labels=("initial",))

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"labels": ["new"], "category_id": 99999},
    )
    assert resp.status_code == 422

    with session_factory() as s:
        fresh = s.get(Transaction, txn.id)
        assert fresh is not None
        assert {lab.name for lab in fresh.labels} == {"initial"}
        assert fresh.category_id is None


# ---------------------------------------------------------------------------
# PATCH /transactions/{id} — F3 tag-map learning
# ---------------------------------------------------------------------------


def test_patch_category_records_new_tag(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The map row is created AND the txn's category_id persists on the same PATCH.

    Asserting txn.category_id is what would catch the SAVEPOINT regression —
    a naive ``session.rollback()`` inside ``record_tag``'s race-recovery
    path would silently revert the route's setattr before commit.
    """
    txn = _seed_one(session, axis_account=axis_account)
    cat = _seed_category(session, axis_account.user_id)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": cat.id})
    assert resp.status_code == 200
    assert resp.json()["category_id"] == cat.id

    session.expire_all()
    persisted = session.get(Transaction, txn.id)
    assert persisted is not None
    assert persisted.category_id == cat.id

    rows = session.scalars(select(MerchantTagMap)).all()
    assert len(rows) == 1
    assert rows[0].merchant_normalized == txn.merchant_normalized
    assert rows[0].category_id == cat.id
    assert rows[0].hit_count == 1


def test_patch_distinct_category_increments_existing_tag(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A second PATCH that changes category back to a previously-used one bumps hit_count.

    Cycle Food → Subscriptions → Food. Final PATCH lands on a category
    that already has a map row → that row's hit_count bumps from 1 to 2.
    Mirrors a real "I changed my mind, going back to Food" user flow.
    """
    txn = _seed_one(session, axis_account=axis_account)
    food = _seed_category(session, axis_account.user_id, name="Food")
    subs = _seed_category(session, axis_account.user_id, name="Subscriptions")

    # Tag as Food → inserts row A (hit_count=1).
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": food.id}).status_code
        == 200
    )
    food_row = session.scalar(select(MerchantTagMap).where(MerchantTagMap.category_id == food.id))
    assert food_row is not None
    first_last_used = food_row.last_used

    # Move to Subscriptions, then back to Food → bumps row A (hit_count=2).
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": subs.id}).status_code
        == 200
    )
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": food.id}).status_code
        == 200
    )

    session.expire_all()
    food_after = session.scalar(select(MerchantTagMap).where(MerchantTagMap.category_id == food.id))
    assert food_after is not None
    assert food_after.hit_count == 2
    assert food_after.last_used.replace(tzinfo=None) >= first_last_used.replace(tzinfo=None)


def test_patch_same_category_does_not_bump_hit_count(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Re-PATCHing the same category is not a new decision → hit_count stays.

    Prevents frontend retry storms / user double-clicks from inflating
    hit_count beyond the actual number of distinct user decisions.
    """
    txn = _seed_one(session, axis_account=axis_account)
    cat = _seed_category(session, axis_account.user_id)

    # First PATCH establishes the tag.
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": cat.id}).status_code
        == 200
    )
    # Second PATCH to the same category → no-change short-circuit.
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": cat.id}).status_code
        == 200
    )

    session.expire_all()
    rows = session.scalars(select(MerchantTagMap)).all()
    assert len(rows) == 1
    assert rows[0].hit_count == 1


def test_patch_retag_leaves_old_tag_alone(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    txn = _seed_one(session, axis_account=axis_account)
    food = _seed_category(session, axis_account.user_id, name="Food")
    subs = _seed_category(session, axis_account.user_id, name="Subscriptions")

    # Tag as Food first.
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": food.id}).status_code
        == 200
    )
    # Retag to Subscriptions.
    assert (
        client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": subs.id}).status_code
        == 200
    )

    session.expire_all()
    rows = {r.category_id: r for r in session.scalars(select(MerchantTagMap)).all()}
    assert set(rows) == {food.id, subs.id}
    assert rows[food.id].hit_count == 1  # untouched on retag
    assert rows[subs.id].hit_count == 1


def test_patch_clear_category_does_not_record(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    cat = _seed_category(session, axis_account.user_id)
    txn = _seed_one(session, axis_account=axis_account)
    txn.category_id = cat.id
    session.commit()

    # Pre-existing tag-map row should NOT be inserted by the route — only the
    # clear is happening here. Confirm the map stays empty before and after.
    assert session.scalars(select(MerchantTagMap)).all() == []

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": None})
    assert resp.status_code == 200
    assert resp.json()["category_id"] is None

    assert session.scalars(select(MerchantTagMap)).all() == []


def test_patch_labels_only_does_not_touch_tag_map(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Labels are orthogonal to the F3 merchant→category map — a labels-only
    PATCH must not write a merchant_tag_map row."""
    txn = _seed_one(session, axis_account=axis_account)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": ["lunch"]})
    assert resp.status_code == 200

    assert session.scalars(select(MerchantTagMap)).all() == []


# ---------------------------------------------------------------------------
# card_bill_link_offered — the server's placement of the manual card-bill link
# ---------------------------------------------------------------------------


def test_list_marks_only_unpaired_card_credits_card_bill_link_offered(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session: Session,
) -> None:
    """ADR-0002 rule 11b: the server marks the rows the dialog offers "Paid your card bill
    elsewhere?" on: a confirmed, unpaired, positive ``income`` or ``transfer`` on a live card.
    Everything else is false, so the client never re-derives the placement."""
    user_id = axis_account.user_id
    old_card = Account(user_id=user_id, name="Old CC", type="credit_card", issuer="axis")
    session.add(old_card)
    session.commit()

    def seed(merchant: str, account: Account, amount: int, txn_type: str) -> None:
        session.add(
            _make_txn(
                user_id=user_id,
                account_id=account.id,
                txn_date=date(2026, 4, 10),
                amount_paise=amount,
                fingerprint=f"fp-{merchant}",
                transaction_type=txn_type,
                merchant_raw=merchant,
            )
        )

    seed("card income", axis_account, 50_000, "income")
    seed("card transfer", axis_account, 50_000, "transfer")
    seed("card refund", axis_account, 50_000, "spend")
    seed("card transfer out", axis_account, -50_000, "transfer")
    seed("bank income", bank_account, 50_000, "income")
    seed("old card income", old_card, 50_000, "income")
    session.commit()
    old_card.archived_at = datetime(2026, 1, 1)
    session.commit()
    paired = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert paired.status_code == 201, paired.text

    resp = client.get(
        "/api/v1/transactions?transaction_type=spend&transaction_type=income"
        "&transaction_type=transfer&limit=50"
    )

    assert resp.status_code == 200, resp.text
    offered = {
        (f"paired {r['account_id']}" if r["transfer_pair_id"] else r["merchant_raw"]): r.get(
            "card_bill_link_offered"
        )
        for r in resp.json()
    }
    assert offered == {
        "card income": True,
        "card transfer": True,
        "card refund": False,
        "card transfer out": False,
        "bank income": False,
        "old card income": False,
        f"paired {bank_account.id}": False,
        f"paired {axis_account.id}": False,
    }


# ---------------------------------------------------------------------------
# POST /transactions — F2 manual entry
# ---------------------------------------------------------------------------


def _post_body(
    *,
    account_id: int,
    amount_paise: int = -8500,
    transaction_type: str = "spend",
    merchant_raw: str = "Chai-wala",
    txn_date: str = "2026-05-24",
    category_id: int | None = None,
    labels: list[str] | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "date": txn_date,
        "account_id": account_id,
        "amount_paise": amount_paise,
        "transaction_type": transaction_type,
        "merchant_raw": merchant_raw,
    }
    if category_id is not None:
        body["category_id"] = category_id
    if labels is not None:
        body["labels"] = labels
    return body


def test_post_spend_happy_path(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    resp = client.post("/api/v1/transactions", json=_post_body(account_id=axis_account.id))
    assert resp.status_code == 201
    body = resp.json()
    assert set(body.keys()) == {
        "id",
        "account_id",
        "date",
        "amount_paise",
        "transaction_type",
        "merchant_raw",
        "category_id",
        # Denormalised display names for `category_id`, resolved without the
        # `archived_at` filter so an archived category still renders its real name
        # instead of "Uncategorized" (see `_to_read` / `resolve_category_labels`).
        "category_name",
        "category_parent_name",
        "transfer_pair_id",
        "refund_of_id",
        "labels",
        "card_bill_link_offered",
    }
    assert body["amount_paise"] == -8500
    assert body["transaction_type"] == "spend"
    assert body["merchant_raw"] == "Chai-wala"

    persisted = session.scalar(select(Transaction).where(Transaction.id == body["id"]))
    assert persisted is not None
    assert persisted.source == "manual"
    assert persisted.import_batch_id is None
    # merchant_normalized matches the pure normalizer; fingerprint matches the
    # exact PRD §F4 formula. Recomputing both locks F1↔F2 parity.
    assert persisted.merchant_normalized == normalize_merchant("Chai-wala")
    assert persisted.fingerprint == transaction_fingerprint(
        txn_date=date(2026, 5, 24),
        amount_paise=-8500,
        normalized_merchant=normalize_merchant("Chai-wala"),
        account_id=axis_account.id,
    )


def test_post_with_category_sets_tag_map(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    cat = _seed_category(session, axis_account.user_id)
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, category_id=cat.id),
    )
    assert resp.status_code == 201
    assert resp.json()["category_id"] == cat.id

    session.expire_all()
    persisted = session.scalar(select(Transaction))
    assert persisted is not None
    assert persisted.category_id == cat.id

    rows = session.scalars(select(MerchantTagMap)).all()
    assert len(rows) == 1
    assert rows[0].merchant_normalized == "chai-wala"
    assert rows[0].category_id == cat.id
    assert rows[0].hit_count == 1


def test_post_income_positive_amount(
    client: TestClient,
    axis_account: Account,
    session: Session,  # noqa: ARG001 — fixture activates the DB schema
) -> None:
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id,
            amount_paise=100000,
            transaction_type="income",
            merchant_raw="ACME Payroll",
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["transaction_type"] == "income"
    assert resp.json()["amount_paise"] == 100000


def test_post_spend_positive_amount_is_a_refund(
    client: TestClient,
    axis_account: Account,
    session: Session,  # noqa: ARG001
) -> None:
    """A positive `spend` IS the refund representation (ADR-0009) — no distinct
    type, no 422."""
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id,
            amount_paise=5000,
            transaction_type="spend",
            merchant_raw="Amazon",
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["transaction_type"] == "spend"
    assert resp.json()["amount_paise"] == 5000


@pytest.mark.parametrize("amount", [-50000, 50000])
def test_post_transfer_either_sign(
    amount: int,
    client: TestClient,
    axis_account: Account,
    session: Session,  # noqa: ARG001
) -> None:
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id,
            amount_paise=amount,
            transaction_type="transfer",
            merchant_raw=f"Transfer {amount}",
        ),
    )
    assert resp.status_code == 201


def test_post_spend_negative_amount_201(
    client: TestClient,
    axis_account: Account,
) -> None:
    """The ordinary (non-refund) spend direction still works — `spend` accepts
    either sign since ADR-0009 dropped the `< 0` guard, so this is now just
    the happy path rather than a 422 case."""
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, amount_paise=-5000, transaction_type="spend"),
    )
    assert resp.status_code == 201
    assert resp.json()["amount_paise"] == -5000


def test_post_negative_income_is_a_reversal(
    client: TestClient,
    axis_account: Account,
) -> None:
    """A negative `income` IS the income-reversal representation (ADR-0009 rules 2-3)
    — a salary clawback nets the income category down; no distinct type, no 422."""
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, amount_paise=-5000, transaction_type="income"),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["transaction_type"] == "income"
    assert resp.json()["amount_paise"] == -5000


@pytest.mark.parametrize("txn_type", ["spend", "income", "transfer"])
def test_post_zero_amount_422(
    txn_type: str,
    client: TestClient,
    axis_account: Account,
) -> None:
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, amount_paise=0, transaction_type=txn_type),
    )
    assert resp.status_code == 422
    assert "non-zero" in resp.text


def test_post_no_merchant_happy_path(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A manual row may have no merchant: omitted, ``""`` and whitespace all
    persist ``merchant_raw IS NULL`` with ``merchant_normalized == ""``.

    Inverts the old empty/whitespace-only 422 contract (§A merchant-optional).
    NULL is the honest "no merchant" representation; the derived match key
    ``merchant_normalized`` stays a string so the PRD §F4 fingerprint holds.
    """
    # 1) merchant_raw omitted entirely.
    body = _post_body(account_id=axis_account.id)
    del body["merchant_raw"]
    resp = client.post("/api/v1/transactions", json=body)
    assert resp.status_code == 201
    assert resp.json()["merchant_raw"] is None

    persisted = session.scalar(select(Transaction).where(Transaction.id == resp.json()["id"]))
    assert persisted is not None
    assert persisted.merchant_raw is None
    assert persisted.merchant_normalized == ""

    # 2) explicit "" — same persisted shape, different amount so the
    # fingerprint doesn't collide with the omitted-merchant row above.
    resp_blank = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="", amount_paise=-1234),
    )
    assert resp_blank.status_code == 201
    assert resp_blank.json()["merchant_raw"] is None

    persisted_blank = session.scalar(
        select(Transaction).where(Transaction.id == resp_blank.json()["id"])
    )
    assert persisted_blank is not None
    assert persisted_blank.merchant_raw is None
    assert persisted_blank.merchant_normalized == ""


def test_post_long_merchant_at_cap_accepted(
    client: TestClient,
    axis_account: Account,
) -> None:
    """256 chars accepted; 257 rejected. Schema cap → DB column cap symmetry."""
    at_cap = "a" * 256
    over_cap = "a" * 257

    resp_ok = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw=at_cap),
    )
    assert resp_ok.status_code == 201

    resp_bad = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id,
            merchant_raw=over_cap,
            amount_paise=-1234,  # different so fingerprint doesn't collide
        ),
    )
    assert resp_bad.status_code == 422


def test_post_unknown_account_422(
    client: TestClient,
    seeded_user: User,  # noqa: ARG001 — seeds the v1 user
) -> None:
    resp = client.post("/api/v1/transactions", json=_post_body(account_id=99999))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "account not found or archived"


def test_post_foreign_user_account_422(
    client: TestClient,
    session: Session,
) -> None:
    other = User(id=uuid4())
    session.add(other)
    session.flush()
    foreign = Account(user_id=other.id, name="Foreign", type="bank", issuer=None, last4=None)
    session.add(foreign)
    session.commit()
    session.refresh(foreign)

    resp = client.post("/api/v1/transactions", json=_post_body(account_id=foreign.id))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "account not found or archived"


def test_post_archived_account_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    axis_account.archived_at = datetime.now(UTC)
    session.commit()

    resp = client.post("/api/v1/transactions", json=_post_body(account_id=axis_account.id))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "account not found or archived"


def test_post_investment_account_422(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    investment = Account(
        user_id=seeded_user.id,
        name="Zerodha",
        type="investment",
        issuer=None,
        last4=None,
    )
    session.add(investment)
    session.commit()
    session.refresh(investment)

    resp = client.post("/api/v1/transactions", json=_post_body(account_id=investment.id))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "transactions cannot be posted to investment accounts"


def test_post_unknown_category_422(
    client: TestClient,
    axis_account: Account,
) -> None:
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, category_id=99999),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_post_archived_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    cat = _seed_category(session, axis_account.user_id)
    cat.archived_at = datetime.now(UTC)
    session.commit()

    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, category_id=cat.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_post_foreign_user_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    other = User(id=uuid4())
    session.add(other)
    session.flush()
    foreign_cat = Category(
        color="#2a78d6",
        user_id=other.id,
        name="ForeignFood",
        nature="variable",
        is_seeded=False,
    )
    session.add(foreign_cat)
    session.commit()
    session.refresh(foreign_cat)

    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, category_id=foreign_cat.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_post_spend_with_income_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A spend row pointing at an income category is rejected at the API — kind
    matching is now DB-query enforced, not UI-only."""
    income_cat = _seed_category(session, axis_account.user_id, name="Salary", kind="income")
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id, transaction_type="spend", category_id=income_cat.id
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_patch_spend_with_income_category_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """PATCHing an income category onto a spend row is rejected (mirror of POST)."""
    txn = _seed_one(session, axis_account=axis_account)  # spend by default
    income_cat = _seed_category(session, axis_account.user_id, name="Salary", kind="income")
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": income_cat.id})
    assert resp.status_code == 422
    assert resp.json()["detail"] == _WRONG_KIND_DETAIL


def test_post_duplicate_fingerprint_409(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Second POST with identical date+amount+merchant+account returns 409.

    Also asserts the parent transaction rolled back atomically: if the second
    POST had `category_id` set, the tag-map state from that failed attempt
    must NOT be visible (only the first POST's tag-map row should remain).
    """
    cat = _seed_category(session, axis_account.user_id)
    body = _post_body(account_id=axis_account.id, category_id=cat.id)

    first = client.post("/api/v1/transactions", json=body)
    assert first.status_code == 201

    second = client.post("/api/v1/transactions", json=body)
    assert second.status_code == 409
    assert second.json()["detail"] == "transaction already exists"

    # Atomicity guard: the failed second POST must not have bumped hit_count.
    session.expire_all()
    rows = session.scalars(select(MerchantTagMap)).all()
    assert len(rows) == 1
    assert rows[0].hit_count == 1


def test_post_decomposed_spelling_of_an_existing_merchant_409(
    client: TestClient,
    axis_account: Account,
) -> None:
    """ADR-0006 rule 3: ``Caf\u00e9`` and ``Cafe`` + a combining acute are one merchant, so the
    second spelling collides on the fingerprint."""
    first = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="Caf\u00e9"),
    )
    assert first.status_code == 201

    second = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="Cafe\u0301"),
    )
    assert second.status_code == 409
    assert second.json()["detail"] == "transaction already exists"


# U+FB2C normalizes (NFC) to three code points, so 171 of them are 171 raw and 513 normalized.
_FB2C = "\ufb2c"


def test_post_merchant_normalizing_past_512_chars_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """ADR-0006 rule 3b: a merchant that normalizes past the 512-wide column is refused, not
    stored (SQLite ignores the width, Postgres would 500)."""
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw=_FB2C * 171),
    )

    assert resp.status_code == 422
    assert session.scalar(select(func.count()).select_from(Transaction)) == 0


def test_post_merchant_normalizing_to_exactly_512_chars_201(
    client: TestClient,
    axis_account: Account,
) -> None:
    """The cap is inclusive: 170 x 3 + 2 = 512 normalized characters fits."""
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw=_FB2C * 170 + "ab"),
    )

    assert resp.status_code == 201, resp.text


def test_patch_merchant_normalizing_past_512_chars_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    created = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="Chai-wala"),
    )
    assert created.status_code == 201
    txn_id = created.json()["id"]

    resp = client.patch(f"/api/v1/transactions/{txn_id}", json={"merchant_raw": _FB2C * 171})

    assert resp.status_code == 422
    session.expire_all()
    assert session.get(Transaction, txn_id).merchant_raw == "Chai-wala"


def test_post_extra_field_422(
    client: TestClient,
    axis_account: Account,
) -> None:
    body = _post_body(account_id=axis_account.id)
    body["foo"] = "bar"
    resp = client.post("/api/v1/transactions", json=body)
    assert resp.status_code == 422


def test_post_without_category_no_tag_map_row(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    resp = client.post("/api/v1/transactions", json=_post_body(account_id=axis_account.id))
    assert resp.status_code == 201

    assert session.scalars(select(MerchantTagMap)).all() == []


def test_post_transfer_with_category_does_not_learn(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Manual entry is type-gated like the import auto-tag (PRD §F3).

    Only `spend` (refunds included — positive-amount spend rows) feeds the
    merchant→category map. A transfer (or income)
    row with a category must NOT learn a tag: income/transfer are hand-classified
    in a separate taxonomy and would only ever resurface as a cross-taxonomy
    spend suggestion. This reverses the earlier type-agnostic manual-entry rule;
    the gate lives at the POST/PATCH call sites via ``AUTO_TAGGABLE_TYPES``.
    """
    cat = _seed_category(session, axis_account.user_id, name="Rent")
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id,
            amount_paise=-50000,
            transaction_type="transfer",
            merchant_raw="Transfer to landlord",
            category_id=cat.id,
        ),
    )
    assert resp.status_code == 201

    session.expire_all()
    assert session.scalars(select(MerchantTagMap)).all() == []


def test_post_income_with_category_does_not_learn(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Income with a category must not write a tag-map row (PRD §F3 gate).

    Learning "merchant → <income category>" would mis-suggest that category on
    a future spend from the same merchant, so the POST path skips it.
    """
    cat = _seed_category(session, axis_account.user_id, name="Salary", kind="income")
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(
            account_id=axis_account.id,
            amount_paise=50000,  # ordinary income (a negative one is a reversal)
            transaction_type="income",
            merchant_raw="ACME Payroll",
            category_id=cat.id,
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["category_id"] == cat.id  # gate skips learning, not the category

    session.expire_all()
    assert session.scalars(select(MerchantTagMap)).all() == []


def test_patch_income_category_does_not_learn(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """PATCHing a category onto an income row must not write a tag-map row.

    Mirrors the POST gate on the update path — the merchant→category map is
    `spend`-only (``AUTO_TAGGABLE_TYPES``); refunds are spend rows, so they're
    included. The category still persists on
    the txn; only the tag-map learning is skipped.
    """
    income = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 12),
        amount_paise=50000,
        fingerprint="fp-income-patch",
        transaction_type="income",
        merchant_raw="ACME Payroll",
    )
    session.add(income)
    session.commit()
    session.refresh(income)
    cat = _seed_category(session, axis_account.user_id, name="Salary", kind="income")

    resp = client.patch(f"/api/v1/transactions/{income.id}", json={"category_id": cat.id})
    assert resp.status_code == 200
    assert resp.json()["category_id"] == cat.id

    session.expire_all()
    persisted = session.get(Transaction, income.id)
    assert persisted is not None
    assert persisted.category_id == cat.id
    assert session.scalars(select(MerchantTagMap)).all() == []


def test_post_labels_round_trip(
    client: TestClient,
    axis_account: Account,
) -> None:
    body = _post_body(account_id=axis_account.id, labels=["#Cash", "chai"])
    resp = client.post("/api/v1/transactions", json=body)
    assert resp.status_code == 201
    txn_id = resp.json()["id"]
    # Auto-created + normalized on the created row.
    assert {lab["name"] for lab in resp.json()["labels"]} == {"cash", "chai"}

    listing = client.get("/api/v1/transactions")
    row = next(r for r in listing.json() if r["id"] == txn_id)
    assert {lab["name"] for lab in row["labels"]} == {"cash", "chai"}


def test_post_duplicate_fingerprint_with_labels_409(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A duplicate POST that also carries labels still maps to 409, not 500 —
    the label get-or-create + flush sit inside the fingerprint→409 guard."""
    body = _post_body(account_id=axis_account.id, labels=["online"])
    assert client.post("/api/v1/transactions", json=body).status_code == 201
    second = client.post("/api/v1/transactions", json=body)
    assert second.status_code == 409
    assert second.json()["detail"] == "transaction already exists"


def test_post_tag_race_recovery_keeps_txn(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory,  # noqa: ANN001 — sessionmaker injected from conftest
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault-injection: simulate ``record_tag``'s INSERT-then-IntegrityError
    fallback path and assert the POST's transaction insert survives the
    SAVEPOINT rollback.

    TestClient with StaticPool serializes through one connection — this is
    NOT a real two-connection concurrent race. We inject the race window by
    (a) pre-inserting the conflicting tag-map row via a parallel session, and
    (b) monkeypatching ``Session.scalar`` so ``record_tag``'s existence probe
    misses once, forcing the INSERT branch to fire and trip the unique
    constraint. The real production scenario this exercises lives in
    multi-worker Postgres v2; in v0.1 SQLite the race window is essentially
    zero, but the recovery code path matters for the eventual Postgres swap.
    """
    from sqlalchemy.orm import Session as SaSession

    cat = _seed_category(session, axis_account.user_id)

    # Pre-insert tag-map row via parallel session so the route's record_tag
    # will hit the unique constraint when it tries to INSERT.
    other = session_factory()
    try:
        other.add(
            MerchantTagMap(
                user_id=axis_account.user_id,
                merchant_normalized="chai-wala",
                category_id=cat.id,
                hit_count=1,
            )
        )
        other.commit()
    finally:
        other.close()

    # Patch Session.scalar to return None on its FIRST call within record_tag's
    # existence probe — only patching the class method so the account/category
    # pre-flight SELECTs (which run first inside the same request session)
    # behave normally. Track the call count manually.
    real_scalar = SaSession.scalar
    state = {"miss_remaining": 1, "probe_signature": "merchant_tag_map"}

    def stub_scalar(self: SaSession, *args: object, **kwargs: object) -> object:
        # Heuristic: only stub the SELECT against merchant_tag_map (the probe).
        # Account + category pre-flight SELECTs touch other tables.
        if state["miss_remaining"] > 0 and args and "merchant_tag_map" in str(args[0]).lower():
            state["miss_remaining"] -= 1
            return None
        return real_scalar(self, *args, **kwargs)

    monkeypatch.setattr(SaSession, "scalar", stub_scalar)

    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, category_id=cat.id),
    )
    assert resp.status_code == 201
    txn_id = resp.json()["id"]

    # Fresh session read for both assertions.
    monkeypatch.undo()
    session.expire_all()
    persisted = session.get(Transaction, txn_id)
    assert persisted is not None
    assert persisted.category_id == cat.id

    rows = session.scalars(select(MerchantTagMap)).all()
    assert len(rows) == 1
    assert rows[0].hit_count == 2


def test_post_whitespace_collision_409(
    client: TestClient,
    axis_account: Account,
) -> None:
    """Two merchants differing only in surrounding whitespace dedupe.

    ``normalize_merchant`` strips + collapses whitespace, so ``"Swiggy "``
    and ``"Swiggy"`` produce the same normalized → same fingerprint → 409
    on the second POST. Locks the contract that user-visible merchant
    typos in whitespace don't create duplicate rows.
    """
    first = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="Swiggy"),
    )
    assert first.status_code == 201

    second = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="  Swiggy  "),
    )
    assert second.status_code == 409


def test_post_then_patch_tag_map_increments_via_post(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """PATCH learning + POST learning compose: same (merchant, category) bumps once each.

    Round-trips the cross-route invariant: POST inserts the tag-map row,
    a later PATCH of a *different* transaction to the same (merchant, category)
    pair increments hit_count rather than creating a second row. The unique
    constraint ``uq_merchant_tag_map_user_merchant_category`` is what keeps
    the map flat across F2 + F3 PATCH callers.
    """
    cat = _seed_category(session, axis_account.user_id)

    # POST a manual txn → inserts merchant_tag_map row (hit_count=1).
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, category_id=cat.id),
    )
    assert resp.status_code == 201

    # Seed a SECOND transaction with the same merchant_normalized but a
    # different fingerprint (different amount) so we have a row to PATCH.
    other = _seed_one(
        session,
        axis_account=axis_account,
        fingerprint="fp-other-amount",
    )
    other.merchant_raw = "Chai-wala"
    other.merchant_normalized = normalize_merchant("Chai-wala")
    session.commit()

    # PATCH it to the same category → record_tag finds the existing map row
    # and bumps hit_count rather than inserting a duplicate.
    patch = client.patch(f"/api/v1/transactions/{other.id}", json={"category_id": cat.id})
    assert patch.status_code == 200

    session.expire_all()
    rows = session.scalars(select(MerchantTagMap)).all()
    assert len(rows) == 1
    assert rows[0].hit_count == 2


def test_post_non_fingerprint_integrity_error_propagates(
    client: TestClient,
    axis_account: Account,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_fp_dup` heuristic only catches fingerprint conflicts → other
    IntegrityErrors must NOT be translated to 409.

    Fault-injection: monkeypatch ``Session.flush`` to raise an IntegrityError
    whose ``orig`` text doesn't match the fingerprint heuristic. The route now
    flushes the pending Transaction (to assign its id for the label links) inside
    the same try that maps fingerprint dups to 409, so a non-fingerprint
    IntegrityError surfaces there; the `raise` branch must re-raise rather than
    mask a real schema bug as a friendly 409. TestClient re-raises server
    exceptions by default — we assert the exception propagates rather than
    checking a status code, which is the stronger guarantee (no silent 200/409).
    """
    from sqlalchemy.orm import Session as SaSession

    class _FakeOrig(Exception):
        def __str__(self) -> str:
            return "FOREIGN KEY constraint failed"

    real_flush = SaSession.flush

    def boom(self: SaSession, *args: object, **kwargs: object) -> None:
        # Fail the route's flush of the pending Transaction. The flushed row
        # leaves ``self.new``, so keying on it fires exactly once — at the route's
        # id-assigning flush inside the 409 guard (labels/category are absent in
        # this body, so no earlier flush carries a pending Transaction).
        if any(isinstance(obj, Transaction) for obj in self.new):
            raise IntegrityError("INSERT INTO transactions", {}, _FakeOrig())
        real_flush(self, *args, **kwargs)

    monkeypatch.setattr(SaSession, "flush", boom)

    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        client.post("/api/v1/transactions", json=_post_body(account_id=axis_account.id))


# ---------------------------------------------------------------------------
# DELETE /transactions/{id}
# ---------------------------------------------------------------------------


def test_delete_transaction_removes_row(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    txn = _seed_one(session, axis_account=axis_account)
    txn_id = txn.id

    resp = client.delete(f"/api/v1/transactions/{txn_id}")
    assert resp.status_code == 204
    assert resp.content == b""

    # Fresh session — the test fixture's `session` still has the deleted
    # instance in its identity map, so .get() raises ObjectDeletedError.
    with session_factory() as s:
        assert s.scalar(select(Transaction).where(Transaction.id == txn_id)) is None

    follow = client.get("/api/v1/transactions").json()
    assert all(row["id"] != txn_id for row in follow)


def test_delete_transaction_cascades_labels(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """Deleting a transaction cascades its transaction_labels links (ON DELETE
    CASCADE), but the labels themselves survive for other transactions."""
    txn = _seed_one(session, axis_account=axis_account, labels=("travel", "goa"))

    resp = client.delete(f"/api/v1/transactions/{txn.id}")
    assert resp.status_code == 204

    with session_factory() as s:
        assert s.scalars(select(TransactionLabel)).all() == []  # links gone
        assert {lab.name for lab in s.scalars(select(Label))} == {"travel", "goa"}  # labels kept


def test_delete_transaction_unknown_returns_404(
    client: TestClient,
    seeded_user: User,
) -> None:
    resp = client.delete("/api/v1/transactions/99999")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "transaction not found"


def test_delete_transaction_foreign_user_returns_404(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    """A txn belonging to another user is unreachable via DELETE (404, no mutation)."""
    other_user = User(id=uuid4())
    session.add(other_user)
    session.flush()
    foreign_account = Account(
        user_id=other_user.id,
        name="Foreign CC",
        type="credit_card",
        issuer="axis",
        last4="9999",
    )
    session.add(foreign_account)
    session.flush()
    foreign_txn = _make_txn(
        user_id=other_user.id,
        account_id=foreign_account.id,
        txn_date=date(2026, 4, 1),
        amount_paise=-100,
        fingerprint="fp-foreign-delete",
    )
    session.add(foreign_txn)
    session.commit()
    foreign_id = foreign_txn.id

    resp = client.delete(f"/api/v1/transactions/{foreign_id}")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "transaction not found"

    # Confirm the foreign row is still present.
    session.expire_all()
    assert session.get(Transaction, foreign_id) is not None


def test_delete_transaction_paired_unlinks_partner(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """DELETE on a paired row nulls the partner's transfer_pair_id atomically.

    Pre-flight added in the F4a-1 PR so deleting one half of an F4a auto-link
    doesn't trip the composite FK from migration 0005. These legs are born as
    transfers (no ``pre_link_type``), so the partner stays 'transfer' (ADR-0002
    rule 9); ``test_delete_paired_leg_restores_partner_pre_link_type`` covers a
    linked existing row.
    """
    # Seed two cross-linked rows directly via ORM (no F4a service call —
    # this test is about the DELETE route, not the link path). Both rows
    # belong to the same user, satisfying the composite FK invariant from
    # PR-B.
    cc_row = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-pair-cc",
        transaction_type="transfer",
    )
    session.add(cc_row)
    session.flush()

    # Bank account in the same user's space — the partner can live on any
    # account; we only need the composite FK target (id, user_id) to match.
    bank_row = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=-500000,
        fingerprint="fp-pair-bank",
        transaction_type="transfer",
    )
    session.add(bank_row)
    session.flush()

    cc_row.transfer_pair_id = bank_row.id
    bank_row.transfer_pair_id = cc_row.id
    session.commit()
    cc_id, bank_id = cc_row.id, bank_row.id

    # DELETE the CC row.
    resp = client.delete(f"/api/v1/transactions/{cc_id}")
    assert resp.status_code == 204, resp.text

    # Fresh session — the test session still has cc_row in its identity map.
    with session_factory() as s:
        assert s.scalar(select(Transaction).where(Transaction.id == cc_id)) is None
        partner = s.scalar(select(Transaction).where(Transaction.id == bank_id))
        assert partner is not None
        assert partner.transfer_pair_id is None
        # Born a transfer, so there is no pre-link type to restore.
        assert partner.transaction_type == "transfer"


def _auto_linked_pair(
    session: Session,
    *,
    axis_account: Account,
    bank_account: Account,
    cc_category_id: int | None = None,
    bank_category_id: int | None = None,
) -> tuple[int, int]:
    """An F4a auto-link over two existing confirmed rows: a CC "PAYMENT RECEIVED"
    ``income`` (+) and a bank ``spend`` (−), each optionally categorised before the link
    (the link moves the category aside, ADR-0002 rule 9). Returns ``(cc_id, bank_id)``."""
    axis_account.parent_account_id = bank_account.id
    cc_row = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-f4a-cc",
        transaction_type="income",
        merchant_raw="PAYMENT RECEIVED THANK YOU",
        category_id=cc_category_id,
    )
    bank_row = _make_txn(
        user_id=bank_account.user_id,
        account_id=bank_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=-500000,
        fingerprint="fp-f4a-bank",
        transaction_type="spend",
        merchant_raw="AXIS CARD BILL",
        category_id=bank_category_id,
    )
    session.add_all([cc_row, bank_row])
    session.commit()
    auto_link_cc_bill(session, user_id=axis_account.user_id, txn=cc_row)
    session.commit()
    assert cc_row.transfer_pair_id == bank_row.id  # precondition: the link happened
    return cc_row.id, bank_row.id


def test_delete_paired_leg_restores_partner_pre_link_type(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0002 rule 9: partner-delete restores the partner's pre-link type and clears it."""
    cc_id, bank_id = _auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )

    assert client.delete(f"/api/v1/transactions/{cc_id}").status_code == 204

    with session_factory() as s:
        bank_after = s.get(Transaction, bank_id)
        assert bank_after is not None
        assert bank_after.transfer_pair_id is None
        assert bank_after.transaction_type == "spend"
        assert bank_after.pre_link_type is None


def test_unlink_restores_pre_link_type(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0002 rule 9: unlinking an F4a auto-link puts each leg back to the type it had
    before the link, and clears the stored pre-link type on both."""
    cc_id, bank_id = _auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )

    assert client.post(f"/api/v1/transactions/{cc_id}/unlink").status_code == 204

    with session_factory() as s:
        cc_after = s.get(Transaction, cc_id)
        bank_after = s.get(Transaction, bank_id)
        assert cc_after is not None and bank_after is not None
        assert (cc_after.transaction_type, bank_after.transaction_type) == ("income", "spend")
        assert cc_after.pre_link_type is None and bank_after.pre_link_type is None
        assert cc_after.transfer_pair_id is None and bank_after.transfer_pair_id is None


def _categorised_auto_linked_pair(
    session: Session, *, axis_account: Account, bank_account: Account
) -> tuple[int, int, int, int]:
    """An auto-link over a categorised pair. Returns ``(cc_id, bank_id, salary_id, food_id)``."""
    salary = _seed_category(session, axis_account.user_id, name="Salary", kind="income")
    food = _seed_category(session, axis_account.user_id, name="Food")
    cc_id, bank_id = _auto_linked_pair(
        session,
        axis_account=axis_account,
        bank_account=bank_account,
        cc_category_id=salary.id,
        bank_category_id=food.id,
    )
    return cc_id, bank_id, salary.id, food.id


def test_unlink_restores_pre_link_category(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0002 rule 9: a link clears each leg's category into ``pre_link_category_id``;
    unlink gives both back and clears the saved column."""
    cc_id, bank_id, salary_id, food_id = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )
    with session_factory() as s:
        cc, bank = s.get(Transaction, cc_id), s.get(Transaction, bank_id)
        assert cc is not None and bank is not None
        assert (cc.category_id, bank.category_id) == (None, None)
        assert (cc.pre_link_category_id, bank.pre_link_category_id) == (salary_id, food_id)

    assert client.post(f"/api/v1/transactions/{cc_id}/unlink").status_code == 204

    with session_factory() as s:
        cc, bank = s.get(Transaction, cc_id), s.get(Transaction, bank_id)
        assert cc is not None and bank is not None
        assert (cc.category_id, bank.category_id) == (salary_id, food_id)
        assert (cc.pre_link_category_id, bank.pre_link_category_id) == (None, None)


def test_delete_paired_leg_restores_partner_pre_link_category(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    cc_id, bank_id, _, food_id = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )

    assert client.delete(f"/api/v1/transactions/{cc_id}").status_code == 204

    with session_factory() as s:
        bank = s.get(Transaction, bank_id)
        assert bank is not None
        assert (bank.category_id, bank.pre_link_category_id) == (food_id, None)


@pytest.mark.parametrize("then_clear", [False, True], ids=["set", "set_then_cleared"])
def test_a_category_set_after_linking_survives_unlink(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
    then_clear: bool,
) -> None:
    """The newer choice wins (ADR-0002 rule 9): a category written on a linked leg discards
    the saved one, even when the user then clears it again."""
    cc_id, bank_id, _, food_id = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )
    other = _seed_category(session, axis_account.user_id, name="Fuel")
    resp = client.patch(f"/api/v1/transactions/{bank_id}", json={"category_id": other.id})
    assert resp.status_code == 200, resp.text
    if then_clear:
        resp = client.patch(f"/api/v1/transactions/{bank_id}", json={"category_id": None})
        assert resp.status_code == 200, resp.text

    assert client.post(f"/api/v1/transactions/{cc_id}/unlink").status_code == 204

    with session_factory() as s:
        bank = s.get(Transaction, bank_id)
        assert bank is not None
        assert bank.transaction_type == "spend"
        assert bank.category_id == (None if then_clear else other.id)
        assert bank.category_id != food_id
        assert bank.pre_link_category_id is None


def test_patch_echoing_a_linked_legs_null_category_keeps_the_pre_link_category(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """An echo of the stored value is not a change (ADR-0006 rule 15)."""
    cc_id, bank_id, _, food_id = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )

    resp = client.patch(f"/api/v1/transactions/{bank_id}", json={"category_id": None})
    assert resp.status_code == 200, resp.text
    assert client.post(f"/api/v1/transactions/{cc_id}/unlink").status_code == 204

    with session_factory() as s:
        bank = s.get(Transaction, bank_id)
        assert bank is not None
        assert bank.category_id == food_id


def test_bulk_categorise_on_a_linked_leg_discards_its_pre_link_category(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    cc_id, bank_id, _, food_id = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )
    fuel = _seed_category(session, axis_account.user_id, name="Fuel")

    resp = client.post(
        "/api/v1/transactions/bulk-categorise",
        json={"transaction_ids": [bank_id], "category_id": fuel.id},
    )
    assert resp.status_code == 200, resp.text
    assert client.post(f"/api/v1/transactions/{cc_id}/unlink").status_code == 204

    with session_factory() as s:
        bank = s.get(Transaction, bank_id)
        assert bank is not None
        assert bank.category_id == fuel.id
        assert bank.category_id != food_id
        assert bank.pre_link_category_id is None


# ---------------------------------------------------------------------------
# POST /transactions/transfer (PRD §F2 manual transfer)
# ---------------------------------------------------------------------------


def _transfer_body(
    *,
    source_account_id: int,
    dest_account_id: int,
    amount_paise: int = 500000,
    txn_date: str = "2026-05-24",
) -> dict[str, object]:
    return {
        "date": txn_date,
        "source_account_id": source_account_id,
        "dest_account_id": dest_account_id,
        "amount_paise": amount_paise,
    }


def test_transfer_happy_path(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session_factory: sessionmaker[Session],
) -> None:
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert set(body.keys()) == {"source", "dest"}
    leg_keys = {
        "id",
        "account_id",
        "date",
        "amount_paise",
        "transaction_type",
        "merchant_raw",
        "category_id",
        # Denormalised display names for `category_id`, resolved without the
        # `archived_at` filter so an archived category still renders its real name
        # instead of "Uncategorized" (see `_to_read` / `resolve_category_labels`).
        "category_name",
        "category_parent_name",
        "transfer_pair_id",
        "refund_of_id",
        "labels",
        "card_bill_link_offered",
    }
    assert set(body["source"].keys()) == leg_keys
    assert set(body["dest"].keys()) == leg_keys

    # Server-derived signs: source out (negative), dest in (positive).
    assert body["source"]["amount_paise"] == -500000
    assert body["dest"]["amount_paise"] == 500000
    assert body["source"]["account_id"] == bank_account.id
    assert body["dest"]["account_id"] == axis_account.id
    assert body["source"]["transaction_type"] == "transfer"
    assert body["dest"]["transaction_type"] == "transfer"
    # Auto-generated labels from the account names.
    assert body["source"]["merchant_raw"] == "Transfer to Axis CC"
    assert body["dest"]["merchant_raw"] == "Transfer from HDFC Bank"

    # Fresh session — the route's writes aren't in the test session identity map.
    with session_factory() as s:
        src = s.scalar(select(Transaction).where(Transaction.id == body["source"]["id"]))
        dst = s.scalar(select(Transaction).where(Transaction.id == body["dest"]["id"]))
        assert src is not None and dst is not None
        # Symmetry — ADR-0002 §3, both directions of the pair.
        assert src.transfer_pair_id == dst.id
        assert dst.transfer_pair_id == src.id
        for leg in (src, dst):
            assert leg.source == "manual"
            assert leg.import_batch_id is None
            assert leg.confirmed_at is not None  # born on the board
            assert leg.category_id is None
        # One event, one timestamp — both legs share the route's single now().
        assert src.confirmed_at == dst.confirmed_at


def test_transfer_fingerprint_parity(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session_factory: sessionmaker[Session],
) -> None:
    """Lock the PRD §F4 fingerprint formula for both legs (date + signed amount
    + auto-merchant + account_id)."""
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 201
    body = resp.json()
    with session_factory() as s:
        src = s.scalar(select(Transaction).where(Transaction.id == body["source"]["id"]))
        dst = s.scalar(select(Transaction).where(Transaction.id == body["dest"]["id"]))
        assert src is not None and dst is not None
        assert src.fingerprint == transaction_fingerprint(
            txn_date=date(2026, 5, 24),
            amount_paise=-500000,
            normalized_merchant=normalize_merchant("Transfer to Axis CC"),
            account_id=bank_account.id,
        )
        assert dst.fingerprint == transaction_fingerprint(
            txn_date=date(2026, 5, 24),
            amount_paise=500000,
            normalized_merchant=normalize_merchant("Transfer from HDFC Bank"),
            account_id=axis_account.id,
        )


@pytest.mark.parametrize("amount", [0, -100])
def test_transfer_non_positive_amount_422(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    amount: int,
) -> None:
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(
            source_account_id=bank_account.id,
            dest_account_id=axis_account.id,
            amount_paise=amount,
        ),
    )
    assert resp.status_code == 422


def test_transfer_same_account_422(
    client: TestClient,
    axis_account: Account,
) -> None:
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=axis_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 422


def test_transfer_extra_field_422(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
) -> None:
    body = _transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id)
    body["foo"] = "bar"
    resp = client.post("/api/v1/transactions/transfer", json=body)
    assert resp.status_code == 422


def test_transfer_unknown_source_422(
    client: TestClient,
    axis_account: Account,
) -> None:
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=99999, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "source account not found or archived"


def test_transfer_archived_source_422(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session: Session,
) -> None:
    bank_account.archived_at = datetime.now(UTC)
    session.commit()

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "source account not found or archived"


def test_transfer_foreign_user_source_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    other = User(id=uuid4())
    session.add(other)
    session.flush()
    foreign = Account(user_id=other.id, name="Foreign", type="bank", issuer=None, last4=None)
    session.add(foreign)
    session.commit()
    session.refresh(foreign)

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=foreign.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "source account not found or archived"


def test_transfer_unknown_dest_422(
    client: TestClient,
    bank_account: Account,
) -> None:
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=99999),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "destination account not found or archived"


def test_transfer_source_investment_422(
    client: TestClient,
    axis_account: Account,
    seeded_user: User,
    session: Session,
) -> None:
    investment = Account(
        user_id=seeded_user.id, name="Zerodha", type="investment", issuer=None, last4=None
    )
    session.add(investment)
    session.commit()
    session.refresh(investment)

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=investment.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "transfers cannot involve investment accounts"


def test_transfer_dest_investment_422(
    client: TestClient,
    bank_account: Account,
    seeded_user: User,
    session: Session,
) -> None:
    investment = Account(
        user_id=seeded_user.id, name="Zerodha", type="investment", issuer=None, last4=None
    )
    session.add(investment)
    session.commit()
    session.refresh(investment)

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=investment.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "transfers cannot involve investment accounts"


def test_transfer_cross_currency_422(
    client: TestClient,
    bank_account: Account,
    seeded_user: User,
    session: Session,
) -> None:
    """INR source + USD dest → 422. USD accounts are reachable (no INR-only
    guard on AccountCreate), so this is a real boundary check."""
    usd = Account(
        user_id=seeded_user.id,
        name="US Brokerage Cash",
        type="bank",
        issuer=None,
        last4=None,
        currency="USD",
    )
    session.add(usd)
    session.commit()
    session.refresh(usd)

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=usd.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "transfer accounts must share a currency"


def _seed_usd_account(session: Session, user_id: UUID, name: str) -> Account:
    """A USD account built via the model — bypasses AccountCreate's INR-only
    gate to exercise the transaction-boundary guards (defense in depth)."""
    acct = Account(
        user_id=user_id,
        name=name,
        type="bank",
        issuer=None,
        last4=None,
        currency="USD",
    )
    session.add(acct)
    session.commit()
    session.refresh(acct)
    return acct


def test_create_spend_on_usd_account_422(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    """v1 spending is INR-only — a spend posted to a (model-seeded) USD account
    is rejected before it can be summed as INR paise by the dashboards."""
    usd = _seed_usd_account(session, seeded_user.id, "US Cash")
    resp = client.post("/api/v1/transactions", json=_post_body(account_id=usd.id))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "spending transactions must be on an INR account"


def test_create_income_on_usd_account_422(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    """Same gate applies to income (not just spend)."""
    usd = _seed_usd_account(session, seeded_user.id, "US Cash")
    resp = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=usd.id, amount_paise=100000, transaction_type="income"),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "spending transactions must be on an INR account"


def test_transfer_usd_to_usd_422(
    client: TestClient,
    seeded_user: User,
    session: Session,
) -> None:
    """A same-currency USD↔USD transfer passes the cross-currency check but is
    still rejected — v1 money movement is INR-only."""
    src = _seed_usd_account(session, seeded_user.id, "US Cash A")
    dst = _seed_usd_account(session, seeded_user.id, "US Cash B")
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=src.id, dest_account_id=dst.id),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "transfers must be on INR accounts"


def test_transfer_dup_dest_leg_409_and_source_rolled_back(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """A pre-existing row matching the DEST leg's fingerprint → 409, and the
    rollback discards the already-inserted SOURCE leg (no orphan).

    Dest-leg-specifically because ``add_all([source, dest])`` flushes the source
    INSERT first; the collision fires on the dest INSERT, so this exercises the
    'roll back the source leg too' path.
    """
    dest_fp = transaction_fingerprint(
        txn_date=date(2026, 5, 24),
        amount_paise=500000,
        normalized_merchant=normalize_merchant("Transfer from HDFC Bank"),
        account_id=axis_account.id,
    )
    existing = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 24),
        amount_paise=500000,
        fingerprint=dest_fp,
        transaction_type="transfer",
        merchant_raw="Transfer from HDFC Bank",
    )
    session.add(existing)
    session.commit()
    existing_id = existing.id

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == "transaction already exists"

    with session_factory() as s:
        # The failed transfer left NO row on the source (bank) account.
        src_rows = s.scalars(
            select(Transaction).where(Transaction.account_id == bank_account.id)
        ).all()
        assert src_rows == []
        # The dest account still has only the pre-seeded row.
        dst_rows = s.scalars(
            select(Transaction).where(Transaction.account_id == axis_account.id)
        ).all()
        assert [row.id for row in dst_rows] == [existing_id]


def test_transfer_source_leg_collision_409(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """A pre-existing row matching the SOURCE leg's fingerprint → 409.

    Mirror of the dest-leg case: ``add_all([source, dest])`` flushes the source
    INSERT first, so a source collision aborts flush #1 before the dest INSERT
    is attempted — the more common real-world re-entry (re-logging the outflow
    you remember). Neither leg should persist.
    """
    source_fp = transaction_fingerprint(
        txn_date=date(2026, 5, 24),
        amount_paise=-500000,
        normalized_merchant=normalize_merchant("Transfer to Axis CC"),
        account_id=bank_account.id,
    )
    existing = _make_txn(
        user_id=bank_account.user_id,
        account_id=bank_account.id,
        txn_date=date(2026, 5, 24),
        amount_paise=-500000,
        fingerprint=source_fp,
        transaction_type="transfer",
        merchant_raw="Transfer to Axis CC",
    )
    session.add(existing)
    session.commit()
    existing_id = existing.id

    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == "transaction already exists"

    with session_factory() as s:
        # No row persisted on the dest (axis) account.
        dst_rows = s.scalars(
            select(Transaction).where(Transaction.account_id == axis_account.id)
        ).all()
        assert dst_rows == []
        # Source account still has only the pre-seeded row.
        src_rows = s.scalars(
            select(Transaction).where(Transaction.account_id == bank_account.id)
        ).all()
        assert [row.id for row in src_rows] == [existing_id]


def test_transfer_non_fingerprint_integrity_error_propagates(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-fingerprint IntegrityError must propagate (→ 500), not be masked as
    409. Fault-injection: make the flush of the two pending transfer legs raise
    an IntegrityError whose ``orig`` text doesn't match the fingerprint
    heuristic; the route's ``raise`` branch must re-raise rather than 409.

    Mirrors ``test_post_non_fingerprint_integrity_error_propagates`` but patches
    ``flush`` (not ``commit``) because the transfer route flushes explicitly to
    assign ids before cross-linking.
    """
    from sqlalchemy.orm import Session as SaSession

    class _FakeOrig(Exception):
        def __str__(self) -> str:
            return "FOREIGN KEY constraint failed"

    real_flush = SaSession.flush

    def boom(self: SaSession, *args: object, **kwargs: object) -> None:
        # Only break the flush that carries the pending transfer legs.
        if any(isinstance(obj, Transaction) for obj in self.new):
            raise IntegrityError("INSERT INTO transactions", {}, _FakeOrig())
        real_flush(self, *args, **kwargs)

    monkeypatch.setattr(SaSession, "flush", boom)

    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        client.post(
            "/api/v1/transactions/transfer",
            json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
        )


def test_transfer_then_delete_one_leg_unlinks_partner(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session_factory: sessionmaker[Session],
) -> None:
    """Interop with the existing DELETE pre-flight: a transfer created via the
    endpoint, then DELETE one leg, nulls the partner's transfer_pair_id."""
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 201
    body = resp.json()
    source_id = body["source"]["id"]
    dest_id = body["dest"]["id"]

    delete_resp = client.delete(f"/api/v1/transactions/{source_id}")
    assert delete_resp.status_code == 204, delete_resp.text

    with session_factory() as s:
        assert s.scalar(select(Transaction).where(Transaction.id == source_id)) is None
        partner = s.scalar(select(Transaction).where(Transaction.id == dest_id))
        assert partner is not None
        assert partner.transfer_pair_id is None
        assert partner.transaction_type == "transfer"


# ---------------------------------------------------------------------------
# POST /transactions/{id}/unlink (PRD §F4a-1 break-the-link)
# ---------------------------------------------------------------------------


def test_unlink_clears_both_legs(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """Unlinking one leg clears transfer_pair_id on BOTH; legs born as transfers
    (no pre-link type) survive as transfers."""
    cc_row = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-unlink-cc",
        transaction_type="transfer",
    )
    session.add(cc_row)
    session.flush()
    bank_row = _make_txn(
        user_id=bank_account.user_id,
        account_id=bank_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=-500000,
        fingerprint="fp-unlink-bank",
        transaction_type="transfer",
    )
    session.add(bank_row)
    session.flush()
    cc_row.transfer_pair_id = bank_row.id
    bank_row.transfer_pair_id = cc_row.id
    session.commit()
    cc_id, bank_id = cc_row.id, bank_row.id

    resp = client.post(f"/api/v1/transactions/{cc_id}/unlink")
    assert resp.status_code == 204, resp.text

    with session_factory() as s:
        cc_after = s.scalar(select(Transaction).where(Transaction.id == cc_id))
        bank_after = s.scalar(select(Transaction).where(Transaction.id == bank_id))
        assert cc_after is not None and bank_after is not None
        assert cc_after.transfer_pair_id is None
        assert bank_after.transfer_pair_id is None
        # Born as transfers, so no pre-link type: both stay 'transfer' (ADR-0002 rule 9).
        assert cc_after.transaction_type == "transfer"
        assert bank_after.transaction_type == "transfer"

    # Re-unlinking the freshly-orphaned partner is a clean 204 no-op — it was
    # paired moments ago, so this pins the no-op path on a just-cleared row
    # (distinct from test_unlink_idempotent_on_unpaired's never-paired row).
    assert client.post(f"/api/v1/transactions/{bank_id}/unlink").status_code == 204

    # Orphan transfers stay board-listable under the transfer filter
    # (they keep confirmed_at; confirmed_only doesn't filter type).
    listed_ids = {
        row["id"] for row in client.get("/api/v1/transactions?transaction_type=transfer").json()
    }
    assert {cc_id, bank_id} <= listed_ids


def test_unlink_idempotent_on_unpaired(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """Unlinking a row with no transfer_pair_id is a 204 no-op (retryable)."""
    # A transfer-typed row that was never paired — the realistic already-unlinked
    # target (not the _make_txn default 'spend').
    row = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-unlink-solo",
        transaction_type="transfer",
    )
    session.add(row)
    session.commit()
    row_id = row.id

    resp = client.post(f"/api/v1/transactions/{row_id}/unlink")
    assert resp.status_code == 204, resp.text

    with session_factory() as s:
        after = s.scalar(select(Transaction).where(Transaction.id == row_id))
        assert after is not None
        assert after.transfer_pair_id is None
        assert after.transaction_type == "transfer"


def test_unlink_unknown_id_404(
    client: TestClient,
) -> None:
    resp = client.post("/api/v1/transactions/99999/unlink")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "transaction not found"


def test_unlink_foreign_user_404(
    client: TestClient,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """A paired pair owned by ANOTHER user → 404, and the foreign pair is left
    UNCHANGED — the ownership check must precede any mutation."""
    other = User(id=uuid4())
    session.add(other)
    session.flush()
    foreign_acct = Account(user_id=other.id, name="Foreign", type="bank", issuer=None, last4=None)
    session.add(foreign_acct)
    session.flush()
    a = _make_txn(
        user_id=other.id,
        account_id=foreign_acct.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-foreign-a",
        transaction_type="transfer",
    )
    session.add(a)
    session.flush()
    b = _make_txn(
        user_id=other.id,
        account_id=foreign_acct.id,
        txn_date=date(2026, 5, 10),
        amount_paise=-500000,
        fingerprint="fp-foreign-b",
        transaction_type="transfer",
    )
    session.add(b)
    session.flush()
    a.transfer_pair_id = b.id
    b.transfer_pair_id = a.id
    session.commit()
    a_id, b_id = a.id, b.id

    resp = client.post(f"/api/v1/transactions/{a_id}/unlink")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "transaction not found"

    with session_factory() as s:
        a_after = s.scalar(select(Transaction).where(Transaction.id == a_id))
        b_after = s.scalar(select(Transaction).where(Transaction.id == b_id))
        assert a_after is not None and b_after is not None
        # Foreign pair untouched — unlink mutated nothing before the 404.
        assert a_after.transfer_pair_id == b_id
        assert b_after.transfer_pair_id == a_id


def test_transfer_then_unlink_end_to_end(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session_factory: sessionmaker[Session],
) -> None:
    """Create a pair via the real F2 writer, then unlink one leg → both cleared."""
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=bank_account.id, dest_account_id=axis_account.id),
    )
    assert resp.status_code == 201
    body = resp.json()
    source_id = body["source"]["id"]
    dest_id = body["dest"]["id"]

    unlink_resp = client.post(f"/api/v1/transactions/{source_id}/unlink")
    assert unlink_resp.status_code == 204, unlink_resp.text

    with session_factory() as s:
        src = s.scalar(select(Transaction).where(Transaction.id == source_id))
        dst = s.scalar(select(Transaction).where(Transaction.id == dest_id))
        assert src is not None and dst is not None
        assert src.transfer_pair_id is None
        assert dst.transfer_pair_id is None
        assert src.transaction_type == "transfer"
        assert dst.transaction_type == "transfer"


# --- ADR-0007: the widened PATCH mutable set -----------------------------------------


def _fp_of(txn: Transaction) -> str:
    """The PRD §F4 fingerprint the row's CURRENT columns should hash to."""
    return transaction_fingerprint(
        txn_date=txn.date,
        amount_paise=txn.amount_paise,
        normalized_merchant=txn.merchant_normalized,
        account_id=txn.account_id,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("date", "2026-06-01"),
        ("amount_paise", -99999),
        ("merchant_raw", "Corrected Merchant"),
    ],
)
def test_patch_identity_field_recomputes_the_fingerprint(
    client: TestClient,
    axis_account: Account,
    session: Session,
    field: str,
    value: object,
) -> None:
    """Rule 3: each identity input recomputes the hash and re-enters the F4 contract."""
    txn = _seed_one(session, axis_account=axis_account)
    before = txn.fingerprint

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={field: value})
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.fingerprint != before
    assert txn.fingerprint == _fp_of(txn)
    assert txn.occurrence == 0


def test_patch_account_id_recomputes_the_fingerprint(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
) -> None:
    """The fourth identity input — account_id is hashed too (PRD §F4)."""
    txn = _seed_one(session, axis_account=axis_account)
    before = txn.fingerprint

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"account_id": bank_account.id})
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.account_id == bank_account.id
    assert txn.fingerprint != before
    assert txn.fingerprint == _fp_of(txn)


def test_patch_merchant_raw_recomputes_merchant_normalized(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """merchant_normalized is derived, never accepted from the body (rule 1)."""
    txn = _seed_one(session, axis_account=axis_account)

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}", json={"merchant_raw": "  SWIGGY   Bangalore "}
    )
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.merchant_raw == "SWIGGY   Bangalore"  # stripped, not normalized
    assert txn.merchant_normalized == normalize_merchant("SWIGGY   Bangalore")
    assert txn.fingerprint == _fp_of(txn)


def test_patch_clearing_merchant_hashes_like_a_row_created_without_one(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The create path's ``None`` → ``""`` convention, applied on PATCH.

    A stored ``""`` would take a different branch than a stored NULL, so a merchant
    cleared here must land in exactly the state a blank one lands in on POST.
    """
    txn = _seed_one(session, axis_account=axis_account)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"merchant_raw": "   "})
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.merchant_raw is None
    assert txn.merchant_normalized == ""
    assert txn.fingerprint == transaction_fingerprint(
        txn_date=txn.date,
        amount_paise=txn.amount_paise,
        normalized_merchant="",
        account_id=txn.account_id,
    )


def test_patch_identity_field_to_the_same_value_is_a_no_op(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 2: the route branches on whether an identity input ACTUALLY changed.

    Re-sending the stored value must not recompute, must not reset ``occurrence``,
    and must not 409 against the row's own fingerprint.
    """
    txn = _seed_one(session, axis_account=axis_account)
    txn.occurrence = 3
    txn.fingerprint = _fp_of(txn)
    session.commit()
    before = txn.fingerprint

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"amount_paise": txn.amount_paise, "date": txn.date.isoformat()},
    )
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.fingerprint == before
    assert txn.occurrence == 3  # not vacated


def test_patch_cosmetic_merchant_recasing_keeps_the_occurrence(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """``occurrence`` resets only when the FINGERPRINT actually moved.

    ``normalize_merchant`` lowercases and collapses whitespace, so re-casing
    ``merchant_raw`` changes a user-visible column without changing identity. Keying
    the reset on the recomputed hash rather than on the raw input is what stops a
    tidy-up inside a duplicate group from vacating occurrence 1 onto the occupied 0
    and 409-ing on its own twin.
    """
    txn = _seed_one(session, axis_account=axis_account)
    txn.merchant_raw = "UBER INDIA"
    txn.merchant_normalized = normalize_merchant("UBER INDIA")
    txn.fingerprint = _fp_of(txn)
    txn.occurrence = 1
    session.commit()
    # The twin at occurrence 0 that a spurious reset would collide with.
    twin = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=txn.date,
        amount_paise=txn.amount_paise,
        fingerprint=txn.fingerprint,
        merchant_raw="UBER INDIA",
    )
    session.add(twin)
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"merchant_raw": "Uber India"})
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.merchant_raw == "Uber India"
    assert txn.occurrence == 1


def test_patch_amount_into_an_existing_fingerprint_409s(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """ADR-0007 §Verification 3: edit into a collision → 409, not a silent duplicate."""
    victim = _seed_one(session, axis_account=axis_account, fingerprint="fp-a")
    other = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=victim.date,
        amount_paise=-77777,
        fingerprint="fp-b",
        merchant_raw=victim.merchant_raw or "TEST MERCHANT",
    )
    other.fingerprint = _fp_of(other)
    session.add(other)
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{victim.id}", json={"amount_paise": -77777})
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "transaction already exists"


def test_patch_colliding_amount_with_a_label_change_409s_not_500(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The 409 must survive the label/learning SAVEPOINTs.

    ``set_labels_on_transaction`` and ``learn_merchant_memory`` open
    ``begin_nested()`` SAVEPOINTs whose entry-flush emits any pending UPDATE. If the
    dedup conflict were left to surface at ``session.commit()``, that flush would
    raise it inside a savepoint whose conflict predicate is the LABEL/TAG one — which
    re-raises past the route's handler as a 500. The route flushes the column edits
    itself, inside its own guard, exactly to keep this a 409.
    """
    victim = _seed_one(session, axis_account=axis_account, fingerprint="fp-a")
    other = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=victim.date,
        amount_paise=-77777,
        fingerprint="fp-b",
        merchant_raw=victim.merchant_raw or "TEST MERCHANT",
    )
    other.fingerprint = _fp_of(other)
    session.add(other)
    session.commit()

    resp = client.patch(
        f"/api/v1/transactions/{victim.id}",
        json={"amount_paise": -77777, "labels": ["reimbursable"]},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "transaction already exists"


def test_patch_income_to_spend_with_a_spend_category_is_a_refund(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The correctness case the whole ADR turns on.

    ``_REFUND_RE`` cannot separate a merchant refund from a cashback credit, so an
    unmatched credit imports as ``income``. Only the user knows which it was — and
    since ADR-0009, that correction is a **category-kind** choice (a spend category
    vs an income category in one merged list), not a type value: PATCHing
    ``transaction_type`` to ``spend`` alongside a spend category is what makes the
    row a refund, because its amount is already positive. The sign, not the type,
    is what every F8 aggregate discriminates on now.
    """
    txn = _seed_one(session, axis_account=axis_account)
    txn.transaction_type = "income"
    txn.amount_paise = 45000
    txn.category_id = _seed_category(session, axis_account.user_id, "Cashback", "income").id
    txn.fingerprint = _fp_of(txn)
    session.commit()
    food = _seed_category(session, axis_account.user_id, "Food", "spend")

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"transaction_type": "spend", "category_id": food.id},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction_type"] == "spend"
    assert resp.json()["amount_paise"] == 45000  # positive spend == a refund
    assert resp.json()["category_id"] == food.id

    session.refresh(txn)
    # The type is NOT in the ADR-0006 payload, so identity is untouched (rule 2).
    assert txn.fingerprint == _fp_of(txn)


def test_patch_type_kind_flip_without_a_compatible_category_422s(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 5: the kind follows the POST-patch type, and clearing is never silent.

    Alternative 5 was rejected — the picker already knows the required kind, so one
    round-trip covers it, and auto-clearing would destroy a choice the user made.
    """
    txn = _seed_one(session, axis_account=axis_account)
    txn.transaction_type = "income"
    txn.amount_paise = 45000
    txn.category_id = _seed_category(session, axis_account.user_id, "Cashback", "income").id
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"transaction_type": "spend"})
    assert resp.status_code == 422, resp.text
    assert "compatible category_id" in resp.json()["detail"]

    session.refresh(txn)
    assert txn.transaction_type == "income"  # rejected before the first setattr


def test_patch_type_kind_flip_with_an_explicit_null_category_succeeds(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The explicit-null escape hatch rule 5 names."""
    txn = _seed_one(session, axis_account=axis_account)
    txn.transaction_type = "income"
    txn.amount_paise = 45000
    txn.category_id = _seed_category(session, axis_account.user_id, "Cashback", "income").id
    session.commit()

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"transaction_type": "spend", "category_id": None},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["category_id"] is None


def test_patch_type_kind_flip_with_no_category_at_all_succeeds(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Nothing to strand — an uncategorized row flips kind freely."""
    txn = _seed_one(session, axis_account=axis_account)
    txn.transaction_type = "income"
    txn.amount_paise = 45000
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"transaction_type": "spend"})
    assert resp.status_code == 200, resp.text


def test_patch_amount_sign_flip_to_a_refund_keeps_the_category(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Flipping a spend row's amount to positive (making it a refund, ADR-0009)
    is not a kind flip — there's no type change to trigger rule 5 — so the
    spend category is untouched without needing to be resent."""
    txn = _seed_one(session, axis_account=axis_account)
    food = _seed_category(session, axis_account.user_id, "Food", "spend")
    txn.category_id = food.id
    session.commit()

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"amount_paise": 12345},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction_type"] == "spend"
    assert resp.json()["amount_paise"] == 12345
    assert resp.json()["category_id"] == food.id


@pytest.mark.parametrize(
    ("stored_amount", "body", "expected"),
    [
        # A stored zero (only a direct DB write can make one) + a type-only body.
        (0, {"transaction_type": "income"}, "amount_paise must be non-zero"),
        (-12345, {"amount_paise": 0}, "amount_paise must be non-zero"),
    ],
    ids=["type-only-onto-a-stored-zero", "amount-zero"],
)
def test_patch_sign_and_type_are_validated_as_a_merged_pair(
    client: TestClient,
    axis_account: Account,
    session: Session,
    stored_amount: int,
    body: dict[str, object],
    expected: str,
) -> None:
    """ADR-0006 rule 12 — ``sign_error`` (ADR-0009 rule 3) applied to the MERGED state.

    A schema validator cannot see the stored row, so a type-only body is legal in
    isolation and wrong once merged with a stored zero amount. Since ADR-0009 every
    type accepts any non-zero sign, so zero is the only invalid pair: a merged
    ``{"amount_paise": 500}`` against a spend row is a refund (see
    ``test_patch_spend_positive_amount_becomes_a_refund`` below), and
    ``{"transaction_type": "income"}`` against a negative spend is an income reversal.
    """
    txn = _seed_one(session, axis_account=axis_account)  # spend, -12345
    txn.amount_paise = stored_amount  # straight to the DB, past sign_error
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json=body)
    assert resp.status_code == 422, resp.text
    assert expected in str(resp.json()["detail"])


def test_patch_spend_positive_amount_becomes_a_refund(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """A merged pair that used to 422 under the old `spend < 0` guard is now
    legal outright (ADR-0009) — no `transaction_type` change needed, since a
    refund is not a distinct type."""
    txn = _seed_one(session, axis_account=axis_account)  # spend, -12345

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"amount_paise": 500})
    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction_type"] == "spend"
    assert resp.json()["amount_paise"] == 500


def test_patch_type_and_amount_together_can_flip_the_sign(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The merged pair is what is checked, so one request can legally do both."""
    txn = _seed_one(session, axis_account=axis_account)

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"transaction_type": "income", "amount_paise": 45000},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    ("amount", "txn_type", "cat_kind", "body_category", "expect_kept"),
    [
        pytest.param(-12345, "spend", "spend", "absent", True, id="spend_keeps_its_category"),
        pytest.param(5000, "income", "income", "null", False, id="income_clears_its_category"),
    ],
)
def test_patch_an_unpaired_row_to_transfer(
    client: TestClient,
    axis_account: Account,
    session: Session,
    amount: int,
    txn_type: str,
    cat_kind: CategoryKindStr,
    body_category: str,
    expect_kept: bool,
) -> None:
    """ADR-0002 rule 7d: a user may retype an unpaired row to ``transfer``. No pair column is
    written. ``transfer`` shares the spend kind (rule 5), so a spend category rides along; an
    income row crosses a kind and must send ``category_id: null`` (ADR-0006 rule 13)."""
    cat = _seed_category(session, axis_account.user_id, name="Kept", kind=cat_kind)
    txn = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 10),
        amount_paise=amount,
        fingerprint="fp-to-transfer",
        transaction_type=txn_type,
        category_id=cat.id,
    )
    session.add(txn)
    session.commit()
    body: dict[str, object] = {"transaction_type": "transfer"}
    if body_category == "null":
        body["category_id"] = None

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction_type"] == "transfer"
    assert resp.json()["amount_paise"] == amount
    assert resp.json()["category_id"] == (cat.id if expect_kept else None)


def _live_pair(client: TestClient, *, source_id: int, dest_id: int) -> dict[str, object]:
    resp = client.post(
        "/api/v1/transactions/transfer",
        json=_transfer_body(source_account_id=source_id, dest_account_id=dest_id),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.parametrize(
    "body",
    [
        {"amount_paise": -600000},
        {"date": "2026-06-02"},
        {"merchant_raw": "Corrected"},
        {"transaction_type": "spend", "amount_paise": -600000},
    ],
)
def test_patch_a_live_transfer_leg_422s(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    body: dict[str, object],
) -> None:
    """Rule 7: a paired row rejects identity and type edits — unlink first.

    The two legs are one money movement with server-derived signs; editing one alone
    breaks ADR-0002's symmetry invariant (Alternative 6, rejected).
    """
    pair = _live_pair(client, source_id=bank_account.id, dest_id=axis_account.id)
    leg_id = pair["source"]["id"]

    resp = client.patch(f"/api/v1/transactions/{leg_id}", json=body)
    assert resp.status_code == 422, resp.text
    assert "unlink" in resp.json()["detail"]


def test_patch_resending_the_stored_transfer_type_is_a_no_op(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """ADR-0006 rule 15: re-sending the stored ``transfer`` on an unpaired transfer row
    is not a change — a client that echoes the whole row back must not 422 on it."""
    txn = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 10),
        amount_paise=-12345,
        fingerprint="fp-unpaired-transfer",
        transaction_type="transfer",
    )
    session.add(txn)
    session.commit()
    before = (txn.transaction_type, txn.amount_paise, txn.fingerprint, txn.occurrence)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"transaction_type": "transfer"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction_type"] == "transfer"

    session.refresh(txn)
    assert (txn.transaction_type, txn.amount_paise, txn.fingerprint, txn.occurrence) == before


@pytest.mark.parametrize(
    "body",
    [
        {"transaction_type": "transfer"},
        {"amount_paise": -500000},
        {"transaction_type": "transfer", "amount_paise": -500000, "date": "2026-05-24"},
    ],
    ids=["type", "amount", "type-amount-date"],
)
def test_patch_resending_a_live_legs_own_values_is_a_no_op(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    body: dict[str, object],
) -> None:
    """ADR-0006 rule 15 locks a paired row's identity and type against CHANGES; a body
    that re-sends the leg's own stored values changes nothing, so it is a 200."""
    pair = _live_pair(client, source_id=bank_account.id, dest_id=axis_account.id)
    leg = pair["source"]
    assert leg["amount_paise"] == -500000  # what `body` re-sends

    resp = client.patch(f"/api/v1/transactions/{leg['id']}", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json() == leg


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("fingerprint", "0" * 64),
        ("origin_fingerprint", "0" * 64),
        ("occurrence", 1),
        ("source", "manual"),
        ("merchant_normalized", "hacked"),
        ("import_batch_id", 1),
        ("confirmed_at", "2026-04-10T00:00:00"),
        ("auto_category_id", 1),
        ("transfer_pair_id", 1),
        ("pre_link_type", "spend"),
        ("pre_link_category_id", 1),
        ("refund_of_id", 1),
    ],
)
def test_patch_server_managed_key_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
    key: str,
    value: object,
) -> None:
    """ADR-0006 rule 10: PATCH accepts the seven user-visible fields only. A
    server-managed key is a 422, and the row is left exactly as it was."""
    txn = _seed_one(session, axis_account=axis_account)
    before = session.execute(select(Transaction.__table__).where(Transaction.id == txn.id)).one()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={key: value})
    assert resp.status_code == 422, resp.text

    session.expire_all()
    after = session.execute(select(Transaction.__table__).where(Transaction.id == txn.id)).one()
    assert after == before


def test_patch_a_live_transfer_legs_category_and_labels_still_work(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 7 keeps ``category_id`` AND ``labels`` editable on a paired row.

    Neither participates in the pairing, and a transfer legitimately carries a spend
    category — which is what lets the F4a banner offer a relabel without unlinking.
    """
    pair = _live_pair(client, source_id=bank_account.id, dest_id=axis_account.id)
    leg_id = pair["source"]["id"]
    food = _seed_category(session, bank_account.user_id, "Food", "spend")

    resp = client.patch(
        f"/api/v1/transactions/{leg_id}",
        json={"category_id": food.id, "labels": ["cc-bill"]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["category_id"] == food.id
    assert [lbl["name"] for lbl in resp.json()["labels"]] == ["cc-bill"]


def test_patch_an_unlinked_transfer_leg_is_editable(
    client: TestClient,
    bank_account: Account,
    axis_account: Account,
) -> None:
    """Unpaired transfers are legal (survivors of delete/unlink, or an unlinked card-bill debit,
    ADR-0002 rule 7b) and fully editable.

    ADR-0002 rule 7d lets a user write one too.
    """
    pair = _live_pair(client, source_id=bank_account.id, dest_id=axis_account.id)
    leg_id = pair["source"]["id"]
    assert client.post(f"/api/v1/transactions/{leg_id}/unlink").status_code == 204

    resp = client.patch(f"/api/v1/transactions/{leg_id}", json={"amount_paise": -600000})
    assert resp.status_code == 200, resp.text


def test_patch_account_id_cross_user_422s(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 6 + tenant rule 3: a body FK pointing at another user's row is 422."""
    txn = _seed_one(session, axis_account=axis_account)
    other = User(id=uuid4())
    session.add(other)
    session.flush()
    foreign = Account(user_id=other.id, name="Their Card", type="credit_card", last4="9999")
    session.add(foreign)
    session.commit()
    session.refresh(foreign)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"account_id": foreign.id})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "account not found or archived"

    session.refresh(txn)
    assert txn.account_id == axis_account.id


def test_patch_account_id_archived_422s(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 6, check 2 — the same archived-account refusal the create path makes."""
    txn = _seed_one(session, axis_account=axis_account)
    archived = Account(
        user_id=axis_account.user_id,
        name="Old Card",
        type="credit_card",
        last4="0000",
        archived_at=datetime.now(UTC),
    )
    session.add(archived)
    session.commit()
    session.refresh(archived)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"account_id": archived.id})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "account not found or archived"


def test_patch_account_id_investment_422s(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 6, check 3 — F7 owns investment txns on a separate table."""
    txn = _seed_one(session, axis_account=axis_account)
    demat = Account(user_id=axis_account.user_id, name="Zerodha", type="investment")
    session.add(demat)
    session.commit()
    session.refresh(demat)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"account_id": demat.id})
    assert resp.status_code == 422, resp.text
    assert "investment" in resp.json()["detail"]


def test_patch_account_id_non_inr_422s(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 6, check 4 — the currency-blind F8 aggregates would sum cents as paise."""
    txn = _seed_one(session, axis_account=axis_account)
    usd = _seed_usd_account(session, axis_account.user_id, "Chase")

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"account_id": usd.id})
    assert resp.status_code == 422, resp.text
    assert "INR" in resp.json()["detail"]


@pytest.mark.parametrize("field", ["date", "amount_paise", "account_id", "transaction_type"])
def test_patch_explicit_null_on_a_not_null_column_422s(
    client: TestClient,
    axis_account: Account,
    session: Session,
    field: str,
) -> None:
    """ "Unset the date" has no meaning — and a silent no-op would read as success."""
    txn = _seed_one(session, axis_account=axis_account)

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={field: None})
    assert resp.status_code == 422, resp.text


def test_patch_a_pending_row_identity_field(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 10: no ``confirmed_at`` gate — the queue is a confirmation gate, not a lock."""
    txn = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 10),
        amount_paise=-12345,
        fingerprint="fp-pending",
        confirmed_at=None,
    )
    session.add(txn)
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"amount_paise": -13000})
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.confirmed_at is None  # still pending
    assert txn.fingerprint == _fp_of(txn)


def test_patch_never_touches_origin_fingerprint(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 9 through the route: provenance is written once, by the importer.

    This is what stops the edit re-staging its own pre-edit row on the next upload
    of the same statement.
    """
    txn = _seed_one(session, axis_account=axis_account)
    txn.fingerprint = _fp_of(txn)
    txn.origin_fingerprint = txn.fingerprint
    session.commit()
    stamped = txn.origin_fingerprint

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"amount_paise": -55555})
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.origin_fingerprint == stamped
    assert txn.fingerprint != stamped


def test_patch_identity_edit_leaves_auto_category_id_frozen(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 8: ``auto_category_id`` is the import-time suggestion the metric reads."""
    txn = _seed_one(session, axis_account=axis_account)
    suggested = _seed_category(session, axis_account.user_id, "Food", "spend")
    txn.auto_category_id = suggested.id
    txn.category_id = suggested.id
    session.commit()

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"merchant_raw": "Different Merchant", "amount_paise": -22222},
    )
    assert resp.status_code == 200, resp.text

    session.refresh(txn)
    assert txn.auto_category_id == suggested.id


def test_patch_merchant_rename_with_a_category_change_teaches_the_new_merchant(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """Rule 8's accepted consequence, made explicit.

    The learn block reads ``merchant_normalized`` AFTER the setattr loop, so a rename
    plus a category change in one request teaches the corrected merchant — the right
    key — and the old merchant's rule is left alone (no decay in v1).
    """
    txn = _seed_one(session, axis_account=axis_account)
    food = _seed_category(session, axis_account.user_id, "Food", "spend")

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"merchant_raw": "SWIGGY", "category_id": food.id},
    )
    assert resp.status_code == 200, resp.text

    rules = session.scalars(select(MerchantTagMap)).all()
    assert [(r.merchant_normalized, r.category_id) for r in rules] == [("swiggy", food.id)]


def test_patch_retyping_a_pending_row_to_income_does_not_learn(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """The learning gate reads the POST-patch type (rule 8) and the pending gate holds.

    Belt and braces on both: income never teaches, and a pending row learns only at
    import commit (ADR-0004).
    """
    txn = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 10),
        amount_paise=-12345,
        fingerprint="fp-pending-learn",
        confirmed_at=None,
    )
    session.add(txn)
    session.commit()
    income_cat = _seed_category(session, axis_account.user_id, "Cashback", "income")

    resp = client.patch(
        f"/api/v1/transactions/{txn.id}",
        json={"transaction_type": "income", "amount_paise": 12345, "category_id": income_cat.id},
    )
    assert resp.status_code == 200, resp.text
    assert session.scalars(select(MerchantTagMap)).all() == []


def test_patch_labels_only_does_not_revalidate_an_untouched_sign(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """ADR-0006 rule 12 fires only when the request puts the sign/type pair in play.

    Since ADR-0009 the only invalid pair is a zero amount, which no API path writes;
    the row below is written straight to the DB to stand for one that slipped in. A
    labels-only PATCH must not 422 on state it never touched.
    """
    txn = _seed_one(session, axis_account=axis_account)
    txn.amount_paise = 0  # violates sign_error: only a direct DB write gets here
    session.commit()

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"labels": ["disputed"]})
    assert resp.status_code == 200, resp.text
    assert [lbl["name"] for lbl in resp.json()["labels"]] == ["disputed"]

    # But touching either half of the pair does re-validate it.
    still_bad = client.patch(f"/api/v1/transactions/{txn.id}", json={"transaction_type": "income"})
    assert still_bad.status_code == 422
    assert "amount_paise must be non-zero" in str(still_bad.json()["detail"])


# ---------------------------------------------------------------------------
# Refund → original link (ADR-0009 rule 13)
# ---------------------------------------------------------------------------


def _refund_and_original(
    session: Session,
    account: Account,
    *,
    original_type: str = "spend",
    original_amount: int = -50000,
    original_confirmed: bool = True,
    refund_type: str = "spend",
    refund_amount: int = 20000,
) -> tuple[int, int]:
    """A refund row and the row it would point at. Returns ``(refund_id, original_id)``."""
    original = _make_txn(
        user_id=account.user_id,
        account_id=account.id,
        txn_date=date(2026, 5, 1),
        amount_paise=original_amount,
        fingerprint="fp-original",
        transaction_type=original_type,
        merchant_raw="SHOP",
        confirmed_at=_DEFAULT_CONFIRMED if original_confirmed else None,
    )
    refund = _make_txn(
        user_id=account.user_id,
        account_id=account.id,
        txn_date=date(2026, 5, 9),
        amount_paise=refund_amount,
        fingerprint="fp-refund",
        transaction_type=refund_type,
        merchant_raw="SHOP REFUND",
    )
    session.add_all([original, refund])
    session.commit()
    return refund.id, original.id


def _refund_of_id(session_factory: sessionmaker[Session], txn_id: int) -> int | None:
    with session_factory() as s:
        txn = s.get(Transaction, txn_id)
        assert txn is not None
        return txn.refund_of_id


def _link(client: TestClient, refund_id: int, original_id: int) -> Any:
    return client.put(
        f"/api/v1/transactions/{refund_id}/refund-link", json={"original_id": original_id}
    )


def test_refund_link_to_a_negative_spend_is_stored(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)

    resp = _link(client, refund_id, original_id)
    assert resp.status_code == 204, resp.text
    assert _refund_of_id(session_factory, refund_id) == original_id
    rows = {t["id"]: t for t in client.get("/api/v1/transactions").json()}
    assert rows[refund_id]["refund_of_id"] == original_id
    assert rows[original_id]["refund_of_id"] is None


@pytest.mark.parametrize(
    ("original_type", "original_amount"),
    [("income", 50000), ("spend", 50000), ("transfer", -50000)],
    ids=["income", "positive_spend", "transfer"],
)
def test_refund_link_rejects_a_non_spend_target(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
    original_type: str,
    original_amount: int,
) -> None:
    """ADR-0009 rule 13: the original must be a negative ``spend``."""
    refund_id, original_id = _refund_and_original(
        session, axis_account, original_type=original_type, original_amount=original_amount
    )

    resp = _link(client, refund_id, original_id)
    assert resp.status_code == 422, resp.text
    assert _refund_of_id(session_factory, refund_id) is None


def test_refund_link_to_a_pending_original_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """The original must be confirmed: a review-queue discard deletes pending rows only, so
    a confirmed target can never vanish under the link that way."""
    refund_id, original_id = _refund_and_original(session, axis_account, original_confirmed=False)

    assert _link(client, refund_id, original_id).status_code == 422
    assert _refund_of_id(session_factory, refund_id) is None


@pytest.mark.parametrize(
    ("refund_type", "refund_amount"),
    [("spend", -20000), ("income", 20000)],
    ids=["negative_spend", "income"],
)
def test_refund_link_from_a_non_refund_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
    refund_type: str,
    refund_amount: int,
) -> None:
    refund_id, original_id = _refund_and_original(
        session, axis_account, refund_type=refund_type, refund_amount=refund_amount
    )

    resp = _link(client, refund_id, original_id)
    assert resp.status_code == 422, resp.text
    assert "only a refund" in resp.json()["detail"]
    assert _refund_of_id(session_factory, refund_id) is None


def _foreign_spend(session: Session, *, amount_paise: int) -> int:
    other_user = User(id=uuid4())
    session.add(other_user)
    session.flush()
    other_account = Account(
        user_id=other_user.id, name="Foreign CC", type="credit_card", issuer="axis", last4="9995"
    )
    session.add(other_account)
    session.flush()
    row = _make_txn(
        user_id=other_user.id,
        account_id=other_account.id,
        txn_date=date(2026, 5, 1),
        amount_paise=amount_paise,
        fingerprint="fp-foreign",
    )
    session.add(row)
    session.commit()
    return row.id


def test_refund_link_to_another_users_row_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0003 rule 9: a body FK at another user's row is 422, never honoured."""
    refund_id, _ = _refund_and_original(session, axis_account)
    foreign_id = _foreign_spend(session, amount_paise=-50000)

    assert _link(client, refund_id, foreign_id).status_code == 422
    assert _refund_of_id(session_factory, refund_id) is None


def test_refund_link_on_another_users_row_404(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0003 rule 8: another user's row is a 404 on both verbs, never a 403."""
    _, original_id = _refund_and_original(session, axis_account)
    foreign_id = _foreign_spend(session, amount_paise=20000)

    assert _link(client, foreign_id, original_id).status_code == 404
    assert client.delete(f"/api/v1/transactions/{foreign_id}/refund-link").status_code == 404
    assert _refund_of_id(session_factory, foreign_id) is None


def _candidate_ids(client: TestClient, refund_id: int) -> list[int]:
    resp = client.get(f"/api/v1/transactions/{refund_id}/refund-candidates")
    assert resp.status_code == 200, resp.text
    return [t["id"] for t in resp.json()]


def _add_txn(session: Session, account: Account, **kw: Any) -> int:
    row = _make_txn(user_id=account.user_id, account_id=account.id, **kw)
    session.add(row)
    session.commit()
    return row.id


def test_refund_candidates_offer_only_linkable_originals(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)  # refund on 2026-05-09
    pending = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 5, 2),
        amount_paise=-100,
        fingerprint="a",
        confirmed_at=None,
    )
    positive = _add_txn(
        session, axis_account, txn_date=date(2026, 5, 2), amount_paise=100, fingerprint="b"
    )
    income = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 5, 2),
        amount_paise=-100,
        fingerprint="c",
        transaction_type="income",
    )
    transfer = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 5, 2),
        amount_paise=-100,
        fingerprint="d",
        transaction_type="transfer",
    )
    too_old = _add_txn(
        session, axis_account, txn_date=date(2025, 11, 1), amount_paise=-100, fingerprint="e"
    )
    after = _add_txn(
        session, axis_account, txn_date=date(2026, 5, 10), amount_paise=-100, fingerprint="f"
    )

    ids = _candidate_ids(client, refund_id)

    assert ids == [original_id]
    assert not {pending, positive, income, transfer, too_old, after} & set(ids)


def test_refund_candidates_rank_same_merchant_first(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)  # SHOP REFUND
    other = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 5, 8),
        amount_paise=-20000,
        fingerprint="o",
        merchant_raw="ELSEWHERE",
    )
    # A nearer, equal-amount row from another merchant does not outrank the same merchant.
    same = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 4, 1),
        amount_paise=-999,
        fingerprint="s",
        merchant_raw="SHOP REFUND",
    )
    assert _candidate_ids(client, refund_id)[0] == same
    # Equal magnitude beats a nearer date among rows of one merchant.
    equal = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 3, 1),
        amount_paise=-20000,
        fingerprint="q",
        merchant_raw="SHOP REFUND",
    )
    ids = _candidate_ids(client, refund_id)
    assert ids[:2] == [equal, same]
    assert set(ids) == {equal, same, other, original_id}


def test_refund_candidates_lead_with_the_current_original(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)
    old = _add_txn(
        session, axis_account, txn_date=date(2025, 1, 1), amount_paise=-5, fingerprint="old"
    )
    better = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 5, 8),
        amount_paise=-20000,
        fingerprint="bt",
        merchant_raw="SHOP REFUND",
    )
    assert _candidate_ids(client, refund_id)[0] == better
    assert _link(client, refund_id, old).status_code == 204

    ids = _candidate_ids(client, refund_id)

    assert ids[0] == old  # outside the window, still first
    assert set(ids) == {old, better, original_id}


def test_refund_candidates_of_a_non_refund_are_empty(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    _, original_id = _refund_and_original(session, axis_account)
    # Another purchase that WOULD be a candidate for a refund on the same day.
    _add_txn(session, axis_account, txn_date=date(2026, 5, 2), amount_paise=-700, fingerprint="p")
    income_id = _add_txn(
        session,
        axis_account,
        txn_date=date(2026, 5, 9),
        amount_paise=900,
        fingerprint="inc",
        transaction_type="income",
    )

    assert _candidate_ids(client, original_id) == []  # a purchase is not a refund
    assert _candidate_ids(client, income_id) == []  # nor is an income


def test_delete_refund_link_is_idempotent(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)
    assert _link(client, refund_id, original_id).status_code == 204

    assert client.delete(f"/api/v1/transactions/{refund_id}/refund-link").status_code == 204
    assert _refund_of_id(session_factory, refund_id) is None
    assert client.delete(f"/api/v1/transactions/{refund_id}/refund-link").status_code == 204


def test_deleting_the_original_clears_the_refund_link(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """The self-FK is ON DELETE NO ACTION, so DELETE nulls the refunds pointing at the
    row first; the refund itself survives."""
    refund_id, original_id = _refund_and_original(session, axis_account)
    assert _link(client, refund_id, original_id).status_code == 204

    assert client.delete(f"/api/v1/transactions/{original_id}").status_code == 204
    assert _refund_of_id(session_factory, refund_id) is None


def test_patch_a_linked_refund_to_a_negative_amount_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)
    assert _link(client, refund_id, original_id).status_code == 204

    for body in ({"amount_paise": -20000}, {"transaction_type": "income"}):
        resp = client.patch(f"/api/v1/transactions/{refund_id}", json=body)
        assert resp.status_code == 422, resp.text
        assert "remove the refund link" in resp.json()["detail"]

    # A change that keeps it a positive spend is fine.
    ok = client.patch(f"/api/v1/transactions/{refund_id}", json={"amount_paise": 15000})
    assert ok.status_code == 200, ok.text
    assert _refund_of_id(session_factory, refund_id) == original_id


def test_patch_the_original_to_a_refund_while_linked_422(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    refund_id, original_id = _refund_and_original(session, axis_account)
    assert _link(client, refund_id, original_id).status_code == 204

    for body in ({"amount_paise": 50000}, {"transaction_type": "income"}):
        resp = client.patch(f"/api/v1/transactions/{original_id}", json=body)
        assert resp.status_code == 422, resp.text
        assert "refund" in resp.json()["detail"]

    ok = client.patch(f"/api/v1/transactions/{original_id}", json={"amount_paise": -60000})
    assert ok.status_code == 200, ok.text


# ---------------------------------------------------------------------------
# A36 — learning writes the canonical merchant (ADR-0004 rule 1)
# ---------------------------------------------------------------------------


def test_patch_board_row_teaches_the_canonical_merchant(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    session.add(MerchantAlias(user_id=axis_account.user_id, pattern="swiggy", canonical="swiggy"))
    food = _seed_category(session, axis_account.user_id)
    created = client.post(
        "/api/v1/transactions",
        json=_post_body(account_id=axis_account.id, merchant_raw="SWIGGY BLR 999"),
    )
    assert created.status_code == 201, created.text

    resp = client.patch(
        f"/api/v1/transactions/{created.json()['id']}", json={"category_id": food.id}
    )
    assert resp.status_code == 200, resp.text

    rows = session.scalars(select(MerchantTagMap)).all()
    assert [(r.merchant_normalized, r.category_id, r.hit_count) for r in rows] == [
        ("swiggy", food.id, 1)
    ]


# ---------------------------------------------------------------------------
# A22 — POST /transactions/bulk-categorise (ADR-0004 rules 2b and 4)
# ---------------------------------------------------------------------------


def _post_rows(
    client: TestClient,
    account_id: int,
    merchants: list[str],
    *,
    transaction_type: str = "spend",
    txn_date: str = "2026-05-24",
) -> list[int]:
    """POST one uncategorised board row per merchant (distinct amounts keep fingerprints apart)."""
    sign = 1 if transaction_type == "income" else -1
    ids: list[int] = []
    for i, merchant in enumerate(merchants):
        resp = client.post(
            "/api/v1/transactions",
            json=_post_body(
                account_id=account_id,
                merchant_raw=merchant,
                amount_paise=sign * (10_000 + i),
                transaction_type=transaction_type,
                txn_date=txn_date,
            ),
        )
        assert resp.status_code == 201, resp.text
        ids.append(resp.json()["id"])
    return ids


def _bulk(client: TestClient, ids: list[int], category_id: int) -> Any:
    return client.post(
        "/api/v1/transactions/bulk-categorise",
        json={"transaction_ids": ids, "category_id": category_id},
    )


def _cat_of(session: Session, txn_id: int) -> int | None:
    session.expire_all()
    txn = session.get(Transaction, txn_id)
    assert txn is not None
    return txn.category_id


def _tag_map(session: Session) -> dict[tuple[str, int], int]:
    session.expire_all()
    return {
        (r.merchant_normalized, r.category_id): r.hit_count
        for r in session.scalars(select(MerchantTagMap))
    }


def test_bulk_categorise_teaches_once_per_merchant(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    session.add(MerchantAlias(user_id=axis_account.user_id, pattern="swiggy", canonical="swiggy"))
    session.commit()
    food = _seed_category(session, axis_account.user_id)
    ids = _post_rows(
        client,
        axis_account.id,
        ["SWIGGY BLR 111", "SWIGGY HYD 222", "SWIGGY*333", "ZOMATO", "ZOMATO"],
    )
    assert _tag_map(session) == {}

    resp = _bulk(client, ids, food.id)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"updated": 5, "taught": 2}
    assert {_cat_of(session, i) for i in ids} == {food.id}
    assert _tag_map(session) == {("swiggy", food.id): 1, ("zomato", food.id): 1}


def test_bulk_categorise_unchanged_rows_do_not_teach(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    food = _seed_category(session, axis_account.user_id)
    ids = _post_rows(client, axis_account.id, ["ZOMATO", "ZOMATO"])
    assert _bulk(client, ids, food.id).json() == {"updated": 2, "taught": 1}

    resp = _bulk(client, ids, food.id)

    assert resp.status_code == 200
    assert resp.json() == {"updated": 0, "taught": 0}
    assert _tag_map(session) == {("zomato", food.id): 1}


def test_bulk_categorise_is_all_or_nothing(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    food = _seed_category(session, axis_account.user_id)
    ids = _post_rows(client, axis_account.id, ["ZOMATO"])
    pending = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 4, 10),
        amount_paise=-500,
        fingerprint="fp-pending",
        confirmed_at=None,
    )
    session.add(pending)
    session.commit()

    resp = _bulk(client, [*ids, pending.id], food.id)

    assert resp.status_code == 422
    assert resp.json()["detail"]["invalid_ids"] == [pending.id]
    assert _cat_of(session, ids[0]) is None
    assert _tag_map(session) == {}


def test_bulk_categorise_kind_mismatch_422(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    food = _seed_category(session, axis_account.user_id)
    [income_id] = _post_rows(client, axis_account.id, ["ACME PAYROLL"], transaction_type="income")

    resp = _bulk(client, [income_id], food.id)

    assert resp.status_code == 422
    assert resp.json()["detail"]["invalid_ids"] == [income_id]


def test_bulk_categorise_income_rows_move_but_do_not_teach(
    client: TestClient, axis_account: Account, session: Session
) -> None:
    salary = _seed_category(session, axis_account.user_id, name="Salary", kind="income")
    ids = _post_rows(
        client, axis_account.id, ["ACME PAYROLL", "ACME PAYROLL"], transaction_type="income"
    )

    resp = _bulk(client, ids, salary.id)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"updated": 2, "taught": 0}
    assert {_cat_of(session, i) for i in ids} == {salary.id}
    assert _tag_map(session) == {}


# ---------------------------------------------------------------------------
# A60 — POST /transactions/bulk-delete
# ---------------------------------------------------------------------------


def _bulk_delete(client: TestClient, ids: list[int]) -> Any:
    return client.post("/api/v1/transactions/bulk-delete", json={"transaction_ids": ids})


def _existing_ids(session_factory: sessionmaker[Session], ids: list[int]) -> set[int]:
    with session_factory() as s:
        return set(s.scalars(select(Transaction.id).where(Transaction.id.in_(ids))))


def test_bulk_delete_is_all_or_nothing(
    client: TestClient, axis_account: Account, session_factory: sessionmaker[Session]
) -> None:
    ids = _post_rows(client, axis_account.id, ["ZOMATO", "SWIGGY"])
    missing = max(ids) + 1000

    resp = _bulk_delete(client, [*ids, missing])

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == {
        "message": "some transactions cannot be deleted",
        "invalid_ids": [missing],
    }
    assert _existing_ids(session_factory, ids) == set(ids)


def test_bulk_delete_releases_partners_outside_the_request(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0002 rules 5 and 9, ADR-0009 rule 13: a partner outside the request gets its pre-link
    type and category back; a refund whose original is deleted survives unlinked."""
    cc_id, bank_id, _, food_id = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )
    refund_id, original_id = _refund_and_original(session, axis_account)
    assert _link(client, refund_id, original_id).status_code == 204

    assert _bulk_delete(client, [cc_id, original_id]).status_code == 204

    with session_factory() as s:
        bank = s.get(Transaction, bank_id)
        assert bank is not None
        assert (
            bank.transfer_pair_id,
            bank.transaction_type,
            bank.category_id,
            bank.pre_link_type,
            bank.pre_link_category_id,
        ) == (None, "spend", food_id, None, None)
        assert s.get(Transaction, refund_id) is not None
    assert _refund_of_id(session_factory, refund_id) is None


def test_bulk_delete_takes_both_legs_of_a_pair(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """Both legs of a pair, or a refund with its original, go in one statement: neither is
    released."""
    cc_id, bank_id, _, _ = _categorised_auto_linked_pair(
        session, axis_account=axis_account, bank_account=bank_account
    )
    refund_id, original_id = _refund_and_original(session, axis_account)
    assert _link(client, refund_id, original_id).status_code == 204
    ids = [cc_id, bank_id, refund_id, original_id]

    assert _bulk_delete(client, ids).status_code == 204

    assert _existing_ids(session_factory, ids) == set()


def test_bulk_delete_accepts_pending_rows(
    client: TestClient,
    axis_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    (board_id,) = _post_rows(client, axis_account.id, ["ZOMATO"])
    pending = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 2),
        amount_paise=-777,
        fingerprint="fp-bulk-pending",
        confirmed_at=None,
    )
    session.add(pending)
    session.commit()

    resp = _bulk_delete(client, [board_id, board_id, pending.id])

    assert resp.status_code == 204, resp.text
    assert _existing_ids(session_factory, [board_id, pending.id]) == set()


def test_bulk_delete_is_capped_at_bulk_max(client: TestClient) -> None:
    resp = _bulk_delete(client, list(range(1, BULK_MAX + 2)))

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, list)
    assert detail[0]["type"] == "too_long"


# ---------------------------------------------------------------------------
# A30 — GET /transactions/{id}/past-rows ("apply to past rows", ADR-0004 2b/4)
# ---------------------------------------------------------------------------


def _recent_date(days_ago: int = 1) -> str:
    return (clock.today() - timedelta(days=days_ago)).isoformat()


def _past_rows(client: TestClient, txn_id: int) -> Any:
    return client.get(f"/api/v1/transactions/{txn_id}/past-rows")


def test_apply_to_past_rows_teaches_once(
    client: TestClient, axis_account: Account, session: Session, seeded_categories: list[Category]
) -> None:
    session.add(MerchantAlias(user_id=axis_account.user_id, pattern="swiggy", canonical="swiggy"))
    session.commit()
    food = _seed_category(session, axis_account.user_id, name="Eating Out")
    row1, row2, row3, zomato = _post_rows(
        client,
        axis_account.id,
        ["SWIGGY BLR 1", "SWIGGY HYD 2", "SWIGGY*3", "ZOMATO"],
        txn_date=_recent_date(),
    )
    assert (
        client.patch(f"/api/v1/transactions/{row1}", json={"category_id": food.id}).status_code
        == 200
    )
    assert _tag_map(session) == {("swiggy", food.id): 1}

    preview = _past_rows(client, row1)

    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["merchant"] == "swiggy"
    assert body["category_id"] == food.id
    assert sorted(body["transaction_ids"]) == sorted([row2, row3])
    assert zomato not in body["transaction_ids"]

    applied = _bulk(client, body["transaction_ids"], food.id)

    assert applied.json() == {"updated": 2, "taught": 1}
    assert _tag_map(session) == {("swiggy", food.id): 2}
    assert {_cat_of(session, i) for i in (row1, row2, row3)} == {food.id}
    assert _cat_of(session, zomato) is None


def test_past_rows_excludes_pending_and_other_types_and_old_rows(
    client: TestClient, axis_account: Account, session: Session, seeded_categories: list[Category]
) -> None:
    food = _seed_category(session, axis_account.user_id, name="Eating Out")
    [source, recent_match] = _post_rows(
        client, axis_account.id, ["SWIGGY", "SWIGGY"], txn_date=_recent_date()
    )
    [old] = _post_rows(client, axis_account.id, ["SWIGGY"], txn_date=_recent_date(400))
    [income] = _post_rows(
        client, axis_account.id, ["SWIGGY"], transaction_type="income", txn_date=_recent_date()
    )
    pending = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=clock.today() - timedelta(days=2),
        amount_paise=-777,
        fingerprint="fp-pending-past",
        merchant_raw="SWIGGY",
        confirmed_at=None,
    )
    session.add(pending)
    session.commit()
    assert (
        client.patch(f"/api/v1/transactions/{source}", json={"category_id": food.id}).status_code
        == 200
    )

    ids = _past_rows(client, source).json()["transaction_ids"]

    assert ids == [recent_match]
    assert old not in ids and income not in ids and pending.id not in ids


def test_past_rows_skip_hand_categorised_rows(
    client: TestClient, axis_account: Account, session: Session, seeded_categories: list[Category]
) -> None:
    """Only rows still on a machine-assigned category are offered: uncategorised, the
    fallback "Other", or the row's own auto suggestion. A row the user put somewhere
    deliberately is never offered."""
    uid = axis_account.user_id
    food = _seed_category(session, uid, name="Eating Out")
    dining = _seed_category(session, uid, name="Dining Out")
    other = session.scalars(
        select(Category).where(
            Category.user_id == uid, Category.name == "Other", Category.kind == "spend"
        )
    ).one()
    source, uncategorised, on_other, auto_hit, hand = _post_rows(
        client, axis_account.id, ["SWIGGY"] * 5, txn_date=_recent_date()
    )
    assert (
        client.patch(f"/api/v1/transactions/{source}", json={"category_id": food.id}).status_code
        == 200
    )
    assert (
        client.patch(f"/api/v1/transactions/{hand}", json={"category_id": dining.id}).status_code
        == 200
    )
    on_other_row = session.get(Transaction, on_other)
    auto_row = session.get(Transaction, auto_hit)
    assert on_other_row is not None and auto_row is not None
    on_other_row.category_id = other.id
    auto_row.category_id = dining.id  # the machine put it here and the user left it
    auto_row.auto_category_id = dining.id
    session.commit()

    ids = set(_past_rows(client, source).json()["transaction_ids"])

    assert ids == {uncategorised, on_other, auto_hit}
    assert hand not in ids


def test_past_rows_for_pending_or_uncategorised_source_is_empty(
    client: TestClient, axis_account: Account, session: Session, seeded_categories: list[Category]
) -> None:
    [source, _other] = _post_rows(
        client, axis_account.id, ["SWIGGY", "SWIGGY"], txn_date=_recent_date()
    )

    resp = _past_rows(client, source)

    assert resp.status_code == 200
    assert resp.json()["transaction_ids"] == []


def test_first_identity_edit_freezes_the_origin_inputs(
    client: TestClient,
    axis_account: Account,
    session: Session,
) -> None:
    """ADR-0006 rule 17: the first identity edit of an imported row stores the pre-edit inputs
    next to ``origin_fingerprint`` (which is untouched and still equals H(inputs)); a second
    edit leaves them; a category-only edit and any edit of a manual row store nothing."""
    txn = _seed_one(session, axis_account=axis_account)
    txn.fingerprint = _fp_of(txn)
    txn.origin_fingerprint = txn.fingerprint
    manual = _seed_one(session, axis_account=axis_account, fingerprint="fp-manual")
    manual.amount_paise = -777  # a distinct identity from the imported row
    manual.fingerprint = _fp_of(manual)
    session.commit()
    before = (txn.date, txn.amount_paise, txn.merchant_normalized, txn.account_id)
    stamped = txn.origin_fingerprint

    category = _seed_category(session, axis_account.user_id, "Food", "spend")
    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"category_id": category.id})
    assert resp.status_code == 200, resp.text
    session.refresh(txn)
    assert txn.origin_date is None  # not an identity edit

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"amount_paise": -55555})
    assert resp.status_code == 200, resp.text
    session.refresh(txn)
    assert (
        txn.origin_date,
        txn.origin_amount_paise,
        txn.origin_merchant_normalized,
        txn.origin_account_id,
    ) == before
    assert txn.origin_fingerprint == stamped
    assert stamped == transaction_fingerprint(
        txn_date=before[0],
        amount_paise=before[1],
        normalized_merchant=before[2],
        account_id=before[3],
    )

    resp = client.patch(f"/api/v1/transactions/{txn.id}", json={"date": "2026-04-11"})
    assert resp.status_code == 200, resp.text
    session.refresh(txn)
    assert txn.origin_date == before[0]  # the first edit's inputs, not the second's
    assert txn.origin_amount_paise == before[1]

    resp = client.patch(f"/api/v1/transactions/{manual.id}", json={"amount_paise": -99})
    assert resp.status_code == 200, resp.text
    session.refresh(manual)
    assert manual.origin_date is None
    assert manual.origin_fingerprint is None


# ---------------------------------------------------------------------------
# POST /transactions/{id}/link: the manual link (ADR-0002 rule 11b)
# ---------------------------------------------------------------------------


def _link_candidate_rows(
    session: Session,
    *,
    axis_account: Account,
    bank_account: Account,
    bank_category_id: int | None = None,
    amount_paise: int = 500000,
) -> tuple[int, int]:
    """A confirmed card ``income`` (+) and a confirmed bank ``spend`` (-) of the same amount,
    ten days apart and unlinked. Returns ``(card_id, bank_id)``."""
    card = _make_txn(
        user_id=axis_account.user_id,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=amount_paise,
        fingerprint="fp-ml-card",
        transaction_type="income",
        merchant_raw="PAYMENT RECEIVED",
    )
    bank = _make_txn(
        user_id=bank_account.user_id,
        account_id=bank_account.id,
        txn_date=date(2026, 5, 20),
        amount_paise=-500000,
        fingerprint="fp-ml-bank",
        category_id=bank_category_id,
    )
    session.add_all([card, bank])
    session.commit()
    return card.id, bank.id


def _link_state(
    session_factory: sessionmaker[Session], ids: list[int]
) -> list[tuple[int | None, str, str | None, int | None]]:
    with session_factory() as s:
        rows = [s.get(Transaction, i) for i in ids]
        return [
            (r.transfer_pair_id, r.transaction_type, r.pre_link_type, r.pre_link_category_id)
            for r in rows
            if r is not None
        ]


def test_manual_link_pairs_equal_opposite_rows(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """ADR-0002 rule 11b: two equal-and-opposite confirmed rows on different accounts pair up
    with no "Paid from" set and dates ten days apart; each stores its pre-link type and
    category, and a link never teaches."""
    food = _seed_category(session, axis_account.user_id)
    card_id, bank_id = _link_candidate_rows(
        session, axis_account=axis_account, bank_account=bank_account, bank_category_id=food.id
    )

    resp = client.post(f"/api/v1/transactions/{card_id}/link", json={"partner_id": bank_id})

    assert resp.status_code == 204, resp.text
    with session_factory() as s:
        card, bank = s.get(Transaction, card_id), s.get(Transaction, bank_id)
        assert card is not None and bank is not None
        assert (card.transfer_pair_id, bank.transfer_pair_id) == (bank_id, card_id)
        assert (card.transaction_type, bank.transaction_type) == ("transfer", "transfer")
        assert (card.pre_link_type, bank.pre_link_type) == ("income", "spend")
        assert (card.category_id, bank.category_id) == (None, None)
        assert (card.pre_link_category_id, bank.pre_link_category_id) == (None, food.id)
        assert s.scalars(select(MerchantTagMap)).all() == []


def test_manual_link_amount_mismatch_422(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    card_id, bank_id = _link_candidate_rows(
        session, axis_account=axis_account, bank_account=bank_account, amount_paise=500100
    )
    before = _link_state(session_factory, [card_id, bank_id])

    resp = client.post(f"/api/v1/transactions/{card_id}/link", json={"partner_id": bank_id})

    assert resp.status_code == 422
    assert "equal and opposite" in resp.json()["detail"]
    assert _link_state(session_factory, [card_id, bank_id]) == before


@pytest.mark.parametrize(
    "case",
    [
        "self",
        "same_account",
        "partner_pending",
        "already_linked",
        "archived_account",
        "investment_account",
        "non_inr_account",
        "refund_original",
        "linked_refund",
    ],
)
def test_manual_link_refused_422(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
    case: str,
) -> None:
    """Every ineligible shape is a 422 that changes nothing (ADR-0002 rule 11b)."""
    uid = axis_account.user_id
    card_id, bank_id = _link_candidate_rows(
        session, axis_account=axis_account, bank_account=bank_account
    )
    row_id, partner_id = card_id, bank_id
    extra: list[int] = []
    if case == "self":
        partner_id = card_id
    elif case == "same_account":
        twin = _make_txn(
            user_id=uid,
            account_id=axis_account.id,
            txn_date=date(2026, 5, 20),
            amount_paise=-500000,
            fingerprint="fp-ml-twin",
        )
        session.add(twin)
        session.commit()
        partner_id = twin.id
    elif case == "partner_pending":
        bank = session.get(Transaction, bank_id)
        assert bank is not None
        bank.confirmed_at = None
        session.commit()
    elif case == "already_linked":
        pair = _live_pair(client, source_id=bank_account.id, dest_id=axis_account.id)
        row_id = pair["dest"]["id"]
        extra = [pair["source"]["id"]]  # type: ignore[index]
    elif case in {"archived_account", "investment_account", "non_inr_account"}:
        odd = Account(
            user_id=uid,
            name="Odd",
            type="investment" if case == "investment_account" else "bank",
            currency="USD" if case == "non_inr_account" else "INR",
            archived_at=datetime(2026, 1, 1) if case == "archived_account" else None,
        )
        session.add(odd)
        session.flush()
        row = _make_txn(
            user_id=uid,
            account_id=odd.id,
            txn_date=date(2026, 5, 20),
            amount_paise=-500000,
            fingerprint="fp-ml-odd",
        )
        session.add(row)
        session.commit()
        partner_id = row.id
    elif case == "refund_original":
        refund = _make_txn(
            user_id=uid,
            account_id=bank_account.id,
            txn_date=date(2026, 5, 21),
            amount_paise=1000,
            fingerprint="fp-ml-refund",
        )
        refund.refund_of_id = bank_id
        session.add(refund)
        session.commit()
        extra = [refund.id]
    else:  # linked_refund: the partner is a refund that already points at an original
        original = _make_txn(
            user_id=uid,
            account_id=bank_account.id,
            txn_date=date(2026, 5, 1),
            amount_paise=-1000,
            fingerprint="fp-ml-original",
        )
        session.add(original)
        session.flush()
        refund = _make_txn(
            user_id=uid,
            account_id=axis_account.id,
            txn_date=date(2026, 5, 20),
            amount_paise=500000,
            fingerprint="fp-ml-linked-refund",
        )
        refund.refund_of_id = original.id
        session.add(refund)
        session.commit()
        row_id, partner_id = bank_id, refund.id
        extra = [original.id]
    ids = [row_id, partner_id, *extra]
    before = _link_state(session_factory, ids)

    resp = client.post(f"/api/v1/transactions/{row_id}/link", json={"partner_id": partner_id})

    assert resp.status_code == 422, resp.text
    assert _link_state(session_factory, ids) == before


def test_manual_link_extra_field_422(
    client: TestClient, axis_account: Account, bank_account: Account, session: Session
) -> None:
    card_id, bank_id = _link_candidate_rows(
        session, axis_account=axis_account, bank_account=bank_account
    )
    resp = client.post(
        f"/api/v1/transactions/{card_id}/link", json={"partner_id": bank_id, "amount_paise": 1}
    )
    assert resp.status_code == 422


def test_manual_link_then_unlink_restores_types_and_categories(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
    session_factory: sessionmaker[Session],
) -> None:
    """PRD §Verification 6: a manual link is undone by unlink, type and category both."""
    food = _seed_category(session, axis_account.user_id)
    card_id, bank_id = _link_candidate_rows(
        session, axis_account=axis_account, bank_account=bank_account, bank_category_id=food.id
    )
    assert (
        client.post(
            f"/api/v1/transactions/{card_id}/link", json={"partner_id": bank_id}
        ).status_code
        == 204
    )

    assert client.post(f"/api/v1/transactions/{bank_id}/unlink").status_code == 204

    with session_factory() as s:
        card, bank = s.get(Transaction, card_id), s.get(Transaction, bank_id)
        assert card is not None and bank is not None
        assert (card.transaction_type, bank.transaction_type) == ("income", "spend")
        assert (card.category_id, bank.category_id) == (None, food.id)
        assert (card.transfer_pair_id, bank.transfer_pair_id) == (None, None)
        assert (bank.pre_link_type, bank.pre_link_category_id) == (None, None)


# ---------------------------------------------------------------------------
# GET /transactions/{id}/link-candidates (ADR-0002 rule 11b)
# ---------------------------------------------------------------------------


def _candidate_row(
    uid: object,
    account_id: int,
    fingerprint: str,
    *,
    amount_paise: int = -500000,
    day: int = 11,
    confirmed: bool = True,
) -> Transaction:
    return _make_txn(
        user_id=uid,  # ty: ignore[invalid-argument-type]
        account_id=account_id,
        txn_date=date(2026, 5, day),
        amount_paise=amount_paise,
        fingerprint=fingerprint,
        confirmed_at=_DEFAULT_CONFIRMED if confirmed else None,
    )


def test_link_candidates_lists_only_linkable_rows(
    client: TestClient,
    axis_account: Account,
    bank_account: Account,
    session: Session,
) -> None:
    """The list is the rows the POST would accept, nearest date first."""
    uid = axis_account.user_id
    card = _make_txn(
        user_id=uid,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-lc-card",
        transaction_type="income",
    )
    far = _candidate_row(uid, bank_account.id, "fp-lc-far", day=18)
    near = _candidate_row(uid, bank_account.id, "fp-lc-near", day=11)
    original = _candidate_row(uid, bank_account.id, "fp-lc-original")
    paired = _candidate_row(uid, bank_account.id, "fp-lc-paired")
    other = User(email="other-lc@example.com")
    session.add(other)
    session.flush()
    other_account = Account(user_id=other.id, name="Theirs", type="bank")
    session.add_all([card, far, near, original, paired, other_account])
    session.flush()
    partner_of_paired = _candidate_row(uid, bank_account.id, "fp-lc-pp", amount_paise=500000)
    session.add_all(
        [
            partner_of_paired,
            _candidate_row(uid, bank_account.id, "fp-lc-amount", amount_paise=-500100),
            _candidate_row(uid, bank_account.id, "fp-lc-pending", confirmed=False),
            _candidate_row(uid, bank_account.id, "fp-lc-positive", amount_paise=500000),
            _candidate_row(uid, axis_account.id, "fp-lc-same-account"),
            _candidate_row(other.id, other_account.id, "fp-lc-foreign"),
        ]
    )
    session.flush()
    refund = _candidate_row(uid, bank_account.id, "fp-lc-refund", amount_paise=1000)
    refund.refund_of_id = original.id
    session.add(refund)
    session.commit()
    pair_existing_rows(session, paired, partner_of_paired)
    session.commit()

    resp = client.get(f"/api/v1/transactions/{card.id}/link-candidates")

    assert resp.status_code == 200, resp.text
    assert [r["id"] for r in resp.json()] == [near.id, far.id]


def test_link_candidates_caps_at_20(
    client: TestClient, axis_account: Account, bank_account: Account, session: Session
) -> None:
    uid = axis_account.user_id
    card = _make_txn(
        user_id=uid,
        account_id=axis_account.id,
        txn_date=date(2026, 5, 10),
        amount_paise=500000,
        fingerprint="fp-cap-card",
        transaction_type="income",
    )
    session.add(card)
    # Monthly autopays: 22 same-amount debits, each a month further from the card row.
    rows = [
        _make_txn(
            user_id=uid,
            account_id=bank_account.id,
            txn_date=date(2024, 1, 1) + timedelta(days=30 * i),
            amount_paise=-500000,
            fingerprint=f"fp-cap-{i:02d}",
        )
        for i in range(22)
    ]
    session.add_all(rows)
    session.commit()

    resp = client.get(f"/api/v1/transactions/{card.id}/link-candidates")

    assert resp.status_code == 200, resp.text
    ids = [r["id"] for r in resp.json()]
    assert len(ids) == 20
    expected = sorted(rows, key=lambda r: (abs((r.date - card.date).days), r.id))[:20]
    assert ids == [r.id for r in expected]


def test_link_candidates_of_an_unlinkable_row_is_empty(
    client: TestClient, axis_account: Account, bank_account: Account, session: Session
) -> None:
    uid = axis_account.user_id
    pending = _candidate_row(
        uid, axis_account.id, "fp-lc-self", amount_paise=500000, confirmed=False
    )
    session.add_all([pending, _candidate_row(uid, bank_account.id, "fp-lc-b")])
    session.commit()

    resp = client.get(f"/api/v1/transactions/{pending.id}/link-candidates")

    assert resp.status_code == 200
    assert resp.json() == []
