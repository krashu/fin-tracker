"""Service-level tests for the direct-DB demo seeder (app.services.demo_seed).

Exercises :func:`seed_demo_data` against an in-memory session — no TestClient,
no lifespan. The lifespan wiring itself is covered separately in
``tests/test_startup_seed.py``.

Locks the behaviours the frontend/demo depend on: correct row counts, labels
written from the shared dataset, PRD §F4 fingerprints unique across seeded rows,
F3 rule rows written for spend/refund only (not income), and — the point of
the rolling-window redesign — that calling the seeder again with a later
``clock.today()`` rolls the transaction window forward instead of accumulating.
``clock.today`` is frozen for every test in this file so the generated dataset
(and its expected counts) are deterministic.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.config import get_settings
from app.core.demo_data import (
    ACCOUNTS,
    DEMO_ALLOCATION_TARGETS,
    INSTRUMENTS,
    build_demo_card_bills,
    build_demo_dataset,
    build_demo_sip_spends,
    build_demo_transfers,
)
from app.models import (
    Account,
    AllocationTarget,
    Base,
    Benchmark,
    Category,
    FxRateQuote,
    Instrument,
    InvestmentAccount,
    InvestmentTransaction,
    Label,
    MerchantLabelMap,
    MerchantTagMap,
    PeerContact,
    PeerEntry,
    RealisedLot,
    Transaction,
    User,
)
from app.services.category_service import (
    CASHBACK_CATEGORY_NAME,
    INVESTMENT_TRANSFER_CATEGORY_NAME,
)
from app.services.demo_seed import seed_demo_data
from app.services.holdings_service import compute_holdings
from app.services.merchant_labels import LABEL_PREFILL_MIN
from app.services.provisioning import provision_default_categories
from app.services.rebalancing_service import evaluate_rebalancing
from app.services.reconciliation_service import (
    card_bill_link_offered_ids,
    is_card_bill_debit,
    is_cc_payment,
    link_candidates,
    pair_existing_rows,
)
from app.services.refund_link import refund_link_problem
from tests.owned_tables import GLOBAL_TABLES

# Fixed anchor so the generated dataset (and its expected counts) is
# deterministic regardless of when the suite runs. Day 20 is comfortably mid-
# month so the current-month truncation includes most of that slot's rows.
_ANCHOR = date(2026, 8, 20)
_SPENDS, _REFUNDS, _INCOME = build_demo_dataset(_ANCHOR)
_BILLS = build_demo_card_bills(_ANCHOR)
_SIP_SPENDS = build_demo_sip_spends(_ANCHOR)
_TXN_TOTAL = (
    len(_SPENDS)
    + len(_REFUNDS)
    + len(_INCOME)
    + len(_SIP_SPENDS)
    + 2 * len(build_demo_transfers(_ANCHOR))
    + 2 * len(_BILLS)
)
_INV_TXN_TOTAL = sum(len(spec["txns"]) for spec in INSTRUMENTS)


@pytest.fixture(autouse=True)
def _frozen_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze ``clock.today()`` to ``_ANCHOR`` for every test in this module —
    ``seed_demo_data`` calls it internally, and must agree with the expected
    dataset computed above."""
    monkeypatch.setattr(clock, "today", lambda: _ANCHOR)


@pytest.fixture
def seeded_user(session: Session) -> User:
    """User + default categories — the runtime state right after migrations on a
    fresh DB (categories come from the same provisioning source the seeder reads)."""
    user = User(id=get_settings().v1_user_id)
    session.add(user)
    session.flush()  # user row must exist before its categories' FK
    provision_default_categories(session, user.id)
    session.commit()
    return user


def test_seed_creates_expected_counts(session: Session, seeded_user: User) -> None:
    counts = seed_demo_data(session, user_id=seeded_user.id)

    assert counts.accounts == len(ACCOUNTS)
    assert counts.transactions == _TXN_TOTAL
    assert counts.instruments == len(INSTRUMENTS)
    assert counts.investment_transactions == _INV_TXN_TOTAL

    assert session.scalar(select(func.count()).select_from(Account)) == len(ACCOUNTS)
    assert session.scalar(select(func.count()).select_from(Transaction)) == _TXN_TOTAL
    assert session.scalar(select(func.count()).select_from(Instrument)) == len(INSTRUMENTS)
    assert session.scalar(select(func.count()).select_from(InvestmentTransaction)) == _INV_TXN_TOTAL


def test_seed_writes_labels(session: Session, seeded_user: User) -> None:
    seed_demo_data(session, user_id=seeded_user.id)

    # A spend row with labels from the dataset (MakeMyTrip → #travel #goa).
    trip = session.scalar(select(Transaction).where(Transaction.merchant_raw == "MakeMyTrip"))
    assert trip is not None
    assert {lab.name for lab in trip.labels} == {"travel", "goa"}

    # A refund row carries its labels too.
    refund = session.scalar(select(Transaction).where(Transaction.merchant_raw == "Myntra refund"))
    assert refund is not None
    assert {lab.name for lab in refund.labels} == {"festive"}

    # An unlabeled row has no links.
    metro = session.scalar(select(Transaction).where(Transaction.merchant_raw == "Metro"))
    assert metro is not None
    assert list(metro.labels) == []

    # Investment txn note still round-trips (investments keep their free-text note).
    inv_note = session.scalar(
        select(InvestmentTransaction.note)
        .join(Instrument, Instrument.id == InvestmentTransaction.instrument_id)
        .where(Instrument.symbol == "INFY", InvestmentTransaction.transaction_type == "sell")
    )
    assert inv_note == "Booked partial profit"


def test_seed_cashback_posts_to_the_card_not_the_bank(session: Session, seeded_user: User) -> None:
    """Card cashback is credited on the card statement itself (real Axis
    Flipkart behaviour), not the linked bank account."""
    seed_demo_data(session, user_id=seeded_user.id)

    cashback = session.scalars(
        select(Transaction).where(Transaction.merchant_raw == "Card Cashback")
    ).all()
    assert cashback  # dataset seeds at least one
    card = session.scalar(select(Account).where(Account.name == "Axis Flipkart"))
    assert card is not None
    assert all(txn.account_id == card.id for txn in cashback)


def test_seed_cashback_is_positive_spend_in_the_cashback_category(
    session: Session, seeded_user: User
) -> None:
    """Demo cashback is a rebate: a positive ``spend`` in the spend "Cashback"
    category, never income (ADR-0013)."""
    seed_demo_data(session, user_id=seeded_user.id)

    cashback_cat = session.scalar(
        select(Category).where(
            Category.user_id == seeded_user.id,
            Category.name == CASHBACK_CATEGORY_NAME,
            Category.kind == "spend",
        )
    )
    assert cashback_cat is not None
    cashback = session.scalars(
        select(Transaction).where(Transaction.merchant_raw == "Card Cashback")
    ).all()
    assert cashback
    assert all(txn.transaction_type == "spend" for txn in cashback)
    assert all(txn.amount_paise > 0 for txn in cashback)
    assert all(txn.category_id == cashback_cat.id for txn in cashback)


def test_seed_fingerprints_unique_and_present(session: Session, seeded_user: User) -> None:
    seed_demo_data(session, user_id=seeded_user.id)

    fingerprints = list(session.scalars(select(Transaction.fingerprint)))
    assert len(fingerprints) == _TXN_TOTAL
    assert all(fp is not None for fp in fingerprints)
    assert len(set(fingerprints)) == _TXN_TOTAL  # no collisions across the dataset


def test_seed_records_tags_for_spend_refund_only(session: Session, seeded_user: User) -> None:
    seed_demo_data(session, user_id=seeded_user.id)

    tagged = set(session.scalars(select(MerchantTagMap.merchant_normalized)))
    assert tagged  # F3 learning populated from spend/refund rows
    # Income merchants must NOT feed the spend→category map (AUTO_TAGGABLE_TYPES).
    assert not any("acme payroll" in m for m in tagged)


def test_seed_records_labels_for_prefill(session: Session, seeded_user: User) -> None:
    """demo_seed must learn merchant→label (not just link labels), else the shipped
    F3a Phase-2 prefill never fires in the 'Try the demo' account. Swiggy is seeded
    with #online many times (≥ LABEL_PREFILL_MIN) across the rolling window, so its
    map row must clear the prefill bar."""
    seed_demo_data(session, user_id=seeded_user.id)

    online = session.scalar(select(Label).where(Label.name == "online"))
    assert online is not None
    rows = list(
        session.scalars(select(MerchantLabelMap).where(MerchantLabelMap.label_id == online.id))
    )
    assert rows, "merchant→label map not populated by the seeder"
    assert max(r.hit_count for r in rows) >= LABEL_PREFILL_MIN


def test_seed_is_find_or_create_for_accounts(session: Session, seeded_user: User) -> None:
    """Accounts are matched by name so a pre-existing demo account isn't duplicated."""
    session.add(
        Account(
            user_id=seeded_user.id,
            name="Axis Flipkart",
            type="credit_card",
            issuer="axis",
            last4="4321",
            currency="INR",
        )
    )
    session.commit()

    counts = seed_demo_data(session, user_id=seeded_user.id)

    assert counts.accounts == len(ACCOUNTS)  # reused Axis Flipkart, created the rest
    axis_rows = session.scalar(
        select(func.count()).select_from(Account).where(Account.name == "Axis Flipkart")
    )
    assert axis_rows == 1


def test_seed_same_day_rerun_does_not_duplicate(session: Session, seeded_user: User) -> None:
    """Calling the seeder twice with an unchanged ``clock.today()`` must land on
    the same transaction count, not double it — the wipe-and-regenerate in
    ``seed_demo_data`` is what replaces the old empty-DB-only gate."""
    first = seed_demo_data(session, user_id=seeded_user.id)
    second = seed_demo_data(session, user_id=seeded_user.id)

    assert second.accounts == first.accounts == len(ACCOUNTS)
    assert second.transactions == first.transactions == _TXN_TOTAL
    assert session.scalar(select(func.count()).select_from(Transaction)) == _TXN_TOTAL


def test_seed_rolls_the_window_forward(
    session: Session, seeded_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A boot a month later must replace the window, not accumulate on top of
    it: the oldest transaction moves forward and the total matches a fresh
    ``build_demo_dataset`` at the new anchor, not the old total plus the new one."""
    seed_demo_data(session, user_id=seeded_user.id)
    oldest_before = session.scalar(select(func.min(Transaction.date)))
    assert oldest_before is not None

    later_anchor = date(2026, 9, 20)
    monkeypatch.setattr(clock, "today", lambda: later_anchor)
    expected_spends, expected_refunds, expected_income = build_demo_dataset(later_anchor)
    expected_total = (
        len(expected_spends)
        + len(expected_refunds)
        + len(expected_income)
        + len(build_demo_sip_spends(later_anchor))
        + 2 * len(build_demo_transfers(later_anchor))
        + 2 * len(build_demo_card_bills(later_anchor))
    )

    counts = seed_demo_data(session, user_id=seeded_user.id)

    assert counts.transactions == expected_total
    assert session.scalar(select(func.count()).select_from(Transaction)) == expected_total
    oldest_after = session.scalar(select(func.min(Transaction.date)))
    assert oldest_after is not None
    assert oldest_after > oldest_before  # window rolled forward, not accumulated


def test_reseed_clears_a_refund_link_into_the_wiped_rows(
    session: Session, seeded_user: User
) -> None:
    """ADR-0009 rule 13: the self-FK ``refund_of_id`` is ON DELETE NO ACTION, so the
    wipe nulls any refund pointing into the wiped rows first — here one the user keeps
    on an account the seeder never touches. The refund survives, unlinked."""
    seed_demo_data(session, user_id=seeded_user.id)
    original = session.scalars(
        select(Transaction).where(
            Transaction.user_id == seeded_user.id,
            Transaction.transaction_type == "spend",
            Transaction.amount_paise < 0,
        )
    ).first()
    assert original is not None
    mine = Account(user_id=seeded_user.id, name="Mine", type="bank", currency="INR")
    session.add(mine)
    session.flush()
    refund = Transaction(
        user_id=seeded_user.id,
        account_id=mine.id,
        date=_ANCHOR,
        amount_paise=1000,
        transaction_type="spend",
        merchant_normalized="shop",
        fingerprint="f" * 64,
        source="manual",
        refund_of_id=original.id,
    )
    session.add(refund)
    session.commit()

    seed_demo_data(session, user_id=seeded_user.id)

    session.expire_all()
    survivor = session.get(Transaction, refund.id)
    assert survivor is not None
    assert survivor.refund_of_id is None


def test_reseed_wipes_a_linked_pair_with_a_pre_link_category(
    session: Session, seeded_user: User
) -> None:
    """ADR-0002 rule 5: a pair inside the wiped set goes in the shared delete's one statement, so
    neither leg is released and nothing trips CHECK ``pre_link_category_while_linked``."""
    seed_demo_data(session, user_id=seeded_user.id)
    a, b = session.scalars(
        select(Transaction)
        .where(Transaction.user_id == seeded_user.id, Transaction.category_id.is_not(None))
        .order_by(Transaction.id)
    ).all()[:2]
    saved = a.category_id
    a.transaction_type = b.transaction_type = "transfer"
    a.transfer_pair_id, b.transfer_pair_id = b.id, a.id
    a.pre_link_category_id, a.category_id = saved, None
    session.commit()

    seed_demo_data(session, user_id=seeded_user.id)

    # Ids may be reused by the regenerated rows, so assert on the link columns instead:
    # the only linked rows left are the seeded ATM and card-bill pairs, none carrying a
    # pre-link category.
    linked = session.scalars(
        select(Transaction).where(
            Transaction.user_id == seeded_user.id, Transaction.transfer_pair_id.is_not(None)
        )
    ).all()
    linked_bills = [bill for bill in _BILLS if bill.linked]
    assert len(linked) == 2 * (len(build_demo_transfers(_ANCHOR)) + len(linked_bills))
    assert all(t.pre_link_category_id is None for t in linked)


def test_reseed_releases_a_partner_outside_the_wiped_rows(
    session: Session, seeded_user: User
) -> None:
    """ADR-0002 rules 5 and 9: a kept row on an account the seeder never touches, linked to a
    demo row, gets its pre-link type and category back when the demo row is wiped."""
    seed_demo_data(session, user_id=seeded_user.id)
    demo = session.scalars(
        select(Transaction)
        .where(
            Transaction.user_id == seeded_user.id,
            Transaction.transaction_type == "spend",
            Transaction.amount_paise < 0,
            Transaction.category_id.is_not(None),
        )
        .order_by(Transaction.id)
    ).first()
    assert demo is not None
    income_cat = session.scalar(
        select(Category.id).where(Category.user_id == seeded_user.id, Category.kind == "income")
    )
    assert income_cat is not None
    mine = Account(user_id=seeded_user.id, name="Mine", type="bank", currency="INR")
    session.add(mine)
    session.flush()
    kept = Transaction(
        user_id=seeded_user.id,
        account_id=mine.id,
        date=_ANCHOR,
        amount_paise=-demo.amount_paise,
        transaction_type="income",
        category_id=income_cat,
        merchant_normalized="employer",
        fingerprint="k" * 64,
        source="manual",
        confirmed_at=clock.naive_utcnow(),
    )
    session.add(kept)
    session.flush()
    pair_existing_rows(session, kept, demo)
    session.commit()

    seed_demo_data(session, user_id=seeded_user.id)
    session.expire_all()

    assert (
        kept.transfer_pair_id,
        kept.transaction_type,
        kept.category_id,
        kept.pre_link_type,
        kept.pre_link_category_id,
    ) == (None, "income", income_cat, None, None)


def test_seeder_never_calls_learn_merchant_memory(
    session: Session, seeded_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0004 rule 12: seeding writes rule rows directly and never teaches."""
    from app.services import demo_seed, merchant_labels, tag_service

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("the seeder must not teach")

    monkeypatch.setattr(merchant_labels, "learn_merchant_memory", boom)
    monkeypatch.setattr(merchant_labels, "record_label", boom)
    monkeypatch.setattr(merchant_labels, "record_tag", boom)
    monkeypatch.setattr(tag_service, "record_tag", boom)

    seed_demo_data(session, user_id=seeded_user.id)

    assert not hasattr(demo_seed, "learn_merchant_memory")
    tagged = set(session.scalars(select(MerchantTagMap.merchant_normalized)))
    assert tagged
    assert not any("acme payroll" in m for m in tagged)
    online = session.scalar(select(Label).where(Label.name == "online"))
    assert online is not None
    label_rows = session.scalars(
        select(MerchantLabelMap).where(MerchantLabelMap.label_id == online.id)
    ).all()
    assert max(r.hit_count for r in label_rows) >= LABEL_PREFILL_MIN


def _rule_snapshot(
    session: Session,
) -> tuple[dict[tuple[str, int], int], dict[tuple[str, int], int]]:
    session.expire_all()
    tags = {
        (r.merchant_normalized, r.category_id): r.hit_count
        for r in session.scalars(select(MerchantTagMap))
    }
    labels = {
        (r.merchant_normalized, r.label_id): r.hit_count
        for r in session.scalars(select(MerchantLabelMap))
    }
    return tags, labels


def test_reseed_does_not_inflate_rule_hit_counts(session: Session, seeded_user: User) -> None:
    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()
    first = _rule_snapshot(session)
    assert first[0] and first[1]

    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()

    assert _rule_snapshot(session) == first


def test_seed_never_lowers_or_unpins_an_existing_rule(session: Session, seeded_user: User) -> None:
    """A pre-existing row above the dataset count keeps its count; pinned stays pinned."""
    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()
    row = session.scalars(select(MerchantTagMap).order_by(MerchantTagMap.id)).first()
    assert row is not None
    row.hit_count += 40
    row.pinned = True
    session.commit()
    row_id, bumped = row.id, row.hit_count

    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()

    session.expire_all()
    after = session.get(MerchantTagMap, row_id)
    assert after is not None
    assert after.hit_count == bumped
    assert after.pinned is True


def test_every_dataset_category_exists_for_the_user(session: Session, seeded_user: User) -> None:
    """The seeder silently files an unknown category name under "Other"; a typo in
    app.core.demo_data would hide there, so check every name against the provisioned tree."""
    spends, refunds, income = build_demo_dataset(_ANCHOR)
    names = {
        (c.kind, c.name)
        for c in session.scalars(
            select(Category).where(
                Category.user_id == seeded_user.id, Category.archived_at.is_(None)
            )
        )
    }
    for row in (*spends, *refunds):
        assert ("spend", row.category) in names, row
    for row in income:
        assert ("income", row.category) in names, row


def test_cards_are_paid_from_the_bank(session: Session, seeded_user: User) -> None:
    seed_demo_data(session, user_id=seeded_user.id)

    by_name = {a.name: a for a in session.scalars(select(Account))}
    bank = by_name["HDFC Savings"]
    for card in ("Axis Flipkart", "ICICI Amazon Pay"):
        assert by_name[card].parent_account_id == bank.id
    assert by_name["Cash wallet"].parent_account_id is None


def test_reseed_links_an_existing_card_to_the_bank(session: Session, seeded_user: User) -> None:
    """A DB seeded before cards had a paying bank picks the link up on the next boot."""
    session.add(
        Account(user_id=seeded_user.id, name="Axis Flipkart", type="credit_card", currency="INR")
    )
    session.commit()

    seed_demo_data(session, user_id=seeded_user.id)

    axis = session.scalar(select(Account).where(Account.name == "Axis Flipkart"))
    bank = session.scalar(select(Account).where(Account.name == "HDFC Savings"))
    assert axis is not None and bank is not None
    assert axis.parent_account_id == bank.id


def test_atm_withdrawals_are_linked_transfer_pairs(session: Session, seeded_user: User) -> None:
    """ADR-0002: each withdrawal is two ``transfer`` rows, no category, equal and
    opposite, each pointing at the other."""
    seed_demo_data(session, user_id=seeded_user.id)

    legs = {
        t.id: t
        for t in session.scalars(
            select(Transaction).where(
                Transaction.transaction_type == "transfer",
                Transaction.merchant_raw.startswith("Transfer "),
            )
        )
    }
    assert len(legs) == 2 * len(build_demo_transfers(_ANCHOR))
    by_name = {a.name: a.id for a in session.scalars(select(Account))}
    for leg in legs.values():
        partner = legs[leg.transfer_pair_id]
        assert partner.transfer_pair_id == leg.id
        assert leg.amount_paise == -partner.amount_paise
        assert leg.date == partner.date
        assert leg.category_id is None
        if leg.amount_paise < 0:
            assert (leg.account_id, partner.account_id) == (
                by_name["HDFC Savings"],
                by_name["Cash wallet"],
            )
            assert leg.merchant_raw == "Transfer to Cash wallet"


def _bill_legs(session: Session) -> list[Transaction]:
    return list(
        session.scalars(
            select(Transaction).where(
                Transaction.merchant_raw.startswith("Credit Card Payment")
                | (Transaction.merchant_raw == "Payment Received - Thank You")
            )
        )
    )


def test_card_bills_are_linked_pairs_from_the_bank(session: Session, seeded_user: User) -> None:
    """ADR-0002: each paid bill is the bank's card-bill debit and the card's payment
    credit, both ``transfer``, uncategorised, equal and opposite, each pointing at the
    other, the bank leg on the card's "Paid from" account. Each leg matches the F4a
    vocabulary for its side, and remembers it was a ``transfer`` before the link (the
    shape a statement import commits, rules 7b and 7c), so an unlink keeps both out of
    spend and income."""
    seed_demo_data(session, user_id=seeded_user.id)

    legs = {t.id: t for t in _bill_legs(session)}
    linked = [t for t in legs.values() if t.transfer_pair_id is not None]
    assert len(linked) == 2 * sum(bill.linked for bill in _BILLS)
    cards = {a.id: a for a in session.scalars(select(Account).where(Account.type == "credit_card"))}
    for leg in linked:
        partner = legs[leg.transfer_pair_id]
        assert partner.transfer_pair_id == leg.id
        assert (leg.transaction_type, leg.pre_link_type) == ("transfer", "transfer")
        assert leg.category_id is None and leg.pre_link_category_id is None
        assert leg.amount_paise == -partner.amount_paise
        assert leg.date == partner.date
        if leg.amount_paise > 0:
            assert is_cc_payment(leg.merchant_normalized)
            assert partner.account_id == cards[leg.account_id].parent_account_id
            assert is_card_bill_debit(partner.merchant_normalized)


def test_card_bill_amounts_are_the_previous_months_card_spend(
    session: Session, seeded_user: User
) -> None:
    """A card's balance returns to just its current month's spend after each bill: the
    bill pays exactly the previous calendar month, refunds and cashback netted off."""
    seed_demo_data(session, user_id=seeded_user.id)

    cards = session.scalars(select(Account).where(Account.type == "credit_card")).all()
    for card in cards:
        for credit in session.scalars(
            select(Transaction).where(
                Transaction.account_id == card.id,
                Transaction.merchant_raw == "Payment Received - Thank You",
            )
        ):
            month_start = credit.date.replace(day=1)
            prev_start = (month_start - timedelta(days=1)).replace(day=1)
            spent = session.scalar(
                select(func.sum(Transaction.amount_paise)).where(
                    Transaction.account_id == card.id,
                    Transaction.transaction_type == "spend",
                    Transaction.date >= prev_start,
                    Transaction.date < month_start,
                )
            )
            assert credit.amount_paise == -spent


def test_the_second_cards_latest_bill_is_left_to_link_by_hand(
    session: Session, seeded_user: User
) -> None:
    """ADR-0002 rule 11b: one bill is seeded unlinked, so the manual link has something
    to show. The dialog offers the link on its card leg, and the bank leg is the one
    candidate."""
    seed_demo_data(session, user_id=seeded_user.id)

    unlinked = [t for t in _bill_legs(session) if t.transfer_pair_id is None]
    assert len(unlinked) == 2
    credit, debit = sorted(unlinked, key=lambda t: -t.amount_paise)
    card = session.scalar(select(Account).where(Account.name == "ICICI Amazon Pay"))
    assert card is not None
    assert credit.account_id == card.id
    assert credit.date == max(t.date for t in _bill_legs(session) if t.account_id == card.id)
    assert card_bill_link_offered_ids(session, user_id=seeded_user.id, txns=[credit]) == {credit.id}
    assert link_candidates(session, user_id=seeded_user.id, txn=credit) == [debit]


def test_card_bill_legs_feed_no_tag_rule(session: Session, seeded_user: User) -> None:
    """A transfer is never learned from (``should_learn_tag``), so no rule ever
    auto-categorises a later card payment."""
    seed_demo_data(session, user_id=seeded_user.id)

    learned = set(session.scalars(select(MerchantTagMap.merchant_normalized)))
    assert not any(is_card_bill_debit(m) or is_cc_payment(m) for m in learned)


def test_refunds_link_to_the_spend_they_reverse(session: Session, seeded_user: User) -> None:
    """ADR-0009 rule 13: every dataset refund points at a valid original, an earlier
    spend on the same card in the same category; cashback reverses nothing."""
    seed_demo_data(session, user_id=seeded_user.id)

    refunds = session.scalars(
        select(Transaction).where(
            Transaction.transaction_type == "spend", Transaction.amount_paise > 0
        )
    ).all()
    linked = [r for r in refunds if r.refund_of_id is not None]
    assert len(linked) == sum(row.refund_of is not None for row in _REFUNDS) > 0
    for refund in linked:
        original = session.get(Transaction, refund.refund_of_id)
        assert original is not None
        assert refund_link_problem(refund, original) is None
        assert original.account_id == refund.account_id
        assert original.category_id == refund.category_id
        assert original.date <= refund.date


def _usd_specs() -> list[dict]:
    return [spec for spec in INSTRUMENTS if spec.get("currency") == "USD"]


def test_usd_instruments_stamp_each_rows_literal_rate(session: Session, seeded_user: User) -> None:
    """ADR-0016: each USD row carries the rate for its own date, from the dataset; INR
    rows stay exactly 1."""
    seed_demo_data(session, user_id=seeded_user.id)

    assert {spec["asset_class"] for spec in _usd_specs()} == {"us_equity", "us_etf"}
    for spec in INSTRUMENTS:
        instrument = session.scalar(select(Instrument).where(Instrument.symbol == spec["symbol"]))
        assert instrument is not None
        assert instrument.currency == spec.get("currency", "INR")
        stamps = [
            t.fx_rate_to_inr
            for t in session.scalars(
                select(InvestmentTransaction)
                .where(InvestmentTransaction.instrument_id == instrument.id)
                .order_by(InvestmentTransaction.id)
            )
        ]
        assert stamps == [Decimal(str(t.get("fx", "1"))) for t in spec["txns"]]


def test_reseed_finds_the_usd_instruments_instead_of_recreating_them(
    session: Session, seeded_user: User
) -> None:
    """The instrument lookup matches the spec's currency, so a second boot finds AAPL
    rather than creating it again beside the first."""
    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()

    again = seed_demo_data(session, user_id=seeded_user.id)
    session.commit()

    assert (again.instruments, again.investment_transactions) == (0, 0)
    assert session.scalar(select(func.count()).select_from(Instrument)) == len(INSTRUMENTS)


def test_partial_sells_book_fifo_lots_in_both_currencies(
    session: Session, seeded_user: User
) -> None:
    """ADR-0015: HDFC Bank's sell and Apple's each span two buy lots."""
    seed_demo_data(session, user_id=seeded_user.id)

    rows = session.execute(
        select(Instrument.symbol, func.count(RealisedLot.id))
        .select_from(RealisedLot)
        .join(InvestmentTransaction, InvestmentTransaction.id == RealisedLot.sell_txn_id)
        .join(Instrument, Instrument.id == InvestmentTransaction.instrument_id)
        .group_by(Instrument.symbol)
    ).all()
    lots_by_symbol = {symbol: count for symbol, count in rows}
    assert lots_by_symbol["HDFCBANK"] == 2
    assert lots_by_symbol["AAPL"] == 2  # 3 units from the first buy, 1 from the second


def test_seed_writes_no_fx_rates(session: Session, seeded_user: User) -> None:
    """``fx_rates`` is global, so a made-up demo rate there would stand in for the real one
    (ADR-0016 rule 2). Compared before and after, not against zero."""
    before = session.scalar(select(func.count()).select_from(FxRateQuote))

    seed_demo_data(session, user_id=seeded_user.id)
    session.flush()

    assert session.scalar(select(func.count()).select_from(FxRateQuote)) == before


def test_seed_writes_no_global_rows(session: Session, seeded_user: User) -> None:
    """The demo account and guest sandboxes share the database with real users, so the seed
    must not write to any table without an owner (ADR-0003): a made-up benchmark NAV there
    would stand in for the real one. Counts are compared before and after, not against
    zero, because the baseline migration seeds ``benchmarks``."""

    def counts() -> dict[str, int]:
        return {
            name: session.scalar(select(func.count()).select_from(Base.metadata.tables[name])) or 0
            for name in sorted(GLOBAL_TABLES)
        }

    # The test database is built from the models, not migrations, so add the Nifty 50 row
    # the baseline would have seeded: the NAV writer this guards against needs it.
    if session.scalar(select(Benchmark).where(Benchmark.amfi_code == "120716")) is None:
        session.add(
            Benchmark(name="Nifty 50", kind="index_fund", amfi_code="120716", currency="INR")
        )
        session.commit()
    before = counts()

    seed_demo_data(session, user_id=seeded_user.id)
    session.flush()

    assert counts() == before


def test_usd_holdings_value_in_inr_once_a_rate_is_cached(
    session: Session, seeded_user: User
) -> None:
    session.add(
        FxRateQuote(
            date=date(2026, 1, 2),
            from_currency="USD",
            to_currency="INR",
            rate=Decimal("90.12"),
            source="frankfurter",
        )
    )
    session.commit()

    seed_demo_data(session, user_id=seeded_user.id)

    holdings = compute_holdings(session, user_id=seeded_user.id)
    usd = [h for h in holdings if h.currency == "USD"]
    assert usd
    assert all(h.current_value_inr_paise is not None for h in usd)


def test_seed_reads_today_once(
    session: Session, seeded_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seed spanning midnight at a month's end must build its spends, transfers, bills
    and instruments for one window, so the date is read once."""
    calls: list[date] = []

    def today() -> date:
        calls.append(_ANCHOR)
        return _ANCHOR

    monkeypatch.setattr(clock, "today", today)
    seed_demo_data(session, user_id=seeded_user.id)
    assert len(calls) == 1


def test_seed_links_sip_spend_seam_and_leaves_latest_utinifty_unlinked(
    session: Session, seeded_user: User
) -> None:
    """Spend Seam (Milestone 1 Step 3): MF SIPs link to bank spend debits under
    Investments & Savings, with the latest UTINIFTY SIP left unlinked to demo
    the link candidate modal in the UI."""
    seed_demo_data(session, user_id=seeded_user.id)

    # 1. Bank spends exist under Investments & Savings
    sip_debits = session.scalars(
        select(Transaction)
        .join(Category, Category.id == Transaction.category_id)
        .where(
            Transaction.user_id == seeded_user.id,
            Category.name == INVESTMENT_TRANSFER_CATEGORY_NAME,
        )
    ).all()
    assert len(sip_debits) == len(_SIP_SPENDS)
    assert all(t.amount_paise < 0 for t in sip_debits)

    # 2. PPFCF SIPs are 100% linked
    ppfcf = session.scalar(
        select(Instrument).where(Instrument.user_id == seeded_user.id, Instrument.symbol == "PPFCF")
    )
    assert ppfcf is not None
    ppfcf_sips = session.scalars(
        select(InvestmentTransaction).where(
            InvestmentTransaction.instrument_id == ppfcf.id,
            InvestmentTransaction.transaction_type == "sip",
        )
    ).all()
    assert len(ppfcf_sips) > 0
    assert all(s.linked_spend_txn_id is not None for s in ppfcf_sips)

    # 3. UTINIFTY SIPs: all linked except the newest one
    utinifty = session.scalar(
        select(Instrument).where(
            Instrument.user_id == seeded_user.id, Instrument.symbol == "UTINIFTY"
        )
    )
    assert utinifty is not None
    utinifty_sips = session.scalars(
        select(InvestmentTransaction)
        .where(
            InvestmentTransaction.instrument_id == utinifty.id,
            InvestmentTransaction.transaction_type == "sip",
        )
        .order_by(InvestmentTransaction.date.asc())
    ).all()
    assert len(utinifty_sips) > 1
    assert all(s.linked_spend_txn_id is not None for s in utinifty_sips[:-1])
    assert utinifty_sips[-1].linked_spend_txn_id is None

    # 4. The unlinked bank debit is an eligible candidate for manual link
    unlinked_debit = session.scalar(
        select(Transaction).where(
            Transaction.user_id == seeded_user.id,
            Transaction.date == utinifty_sips[-1].date,
            Transaction.merchant_raw == "ACH Debit - UTI Mutual Fund",
        )
    )
    assert unlinked_debit is not None
    assert unlinked_debit.amount_paise == -utinifty_sips[-1].amount_native_paise


def test_seed_allocation_targets_and_drift_evaluation(session: Session, seeded_user: User) -> None:
    """Milestone 4: Target allocation weights are seeded summing to 10,000 bps (100.00%)
    and evaluate_rebalancing evaluates portfolio drift cleanly."""
    seed_demo_data(session, user_id=seeded_user.id)

    targets = session.scalars(
        select(AllocationTarget).where(
            AllocationTarget.user_id == seeded_user.id,
            AllocationTarget.scope_type == "all",
        )
    ).all()
    assert len(targets) == len(DEMO_ALLOCATION_TARGETS)
    assert sum(t.target_bps for t in targets) == 10000

    report = evaluate_rebalancing(session, user_id=seeded_user.id, scope_type="all")
    assert report.total_portfolio_value_paise > 0
    assert len(report.buckets) == len(DEMO_ALLOCATION_TARGETS)
    assert any(b.is_out_of_tolerance for b in report.buckets)


def test_seed_investment_accounts_segmentation(session: Session, seeded_user: User) -> None:
    """Milestone 1 Phases 1 & 2: 4 distinct investment accounts partition brokers:
    Zerodha (demat), Groww (mf_folio), INDmoney (us_broker), HDFC (bank_fd)."""
    seed_demo_data(session, user_id=seeded_user.id)

    accounts = {
        acc.provider: acc
        for acc in session.scalars(
            select(InvestmentAccount).where(InvestmentAccount.user_id == seeded_user.id)
        )
    }
    assert set(accounts.keys()) == {"zerodha", "groww", "indmoney", "hdfc"}
    assert accounts["zerodha"].account_type == "demat"
    assert accounts["groww"].account_type == "mf_folio"
    assert accounts["indmoney"].account_type == "us_broker"
    assert accounts["hdfc"].account_type == "bank_fd"

    # MFs are held under Groww
    ppfcf = session.scalar(
        select(Instrument).where(Instrument.user_id == seeded_user.id, Instrument.symbol == "PPFCF")
    )
    assert ppfcf is not None
    mirae = session.scalar(
        select(Instrument).where(
            Instrument.user_id == seeded_user.id, Instrument.symbol == "MIRAEELSS"
        )
    )
    assert mirae is not None
    for inst in (ppfcf, mirae):
        first_txn = session.scalar(
            select(InvestmentTransaction).where(InvestmentTransaction.instrument_id == inst.id)
        )
        assert first_txn is not None
        assert first_txn.account_id == accounts["groww"].id

    # Indian equities are held under Zerodha
    infy = session.scalar(
        select(Instrument).where(Instrument.user_id == seeded_user.id, Instrument.symbol == "INFY")
    )
    assert infy is not None
    first_infy_txn = session.scalar(
        select(InvestmentTransaction).where(InvestmentTransaction.instrument_id == infy.id)
    )
    assert first_infy_txn is not None
    assert first_infy_txn.account_id == accounts["zerodha"].id

    # US stocks are held under INDmoney
    aapl = session.scalar(
        select(Instrument).where(Instrument.user_id == seeded_user.id, Instrument.symbol == "AAPL")
    )
    assert aapl is not None
    first_aapl_txn = session.scalar(
        select(InvestmentTransaction).where(InvestmentTransaction.instrument_id == aapl.id)
    )
    assert first_aapl_txn is not None
    assert first_aapl_txn.account_id == accounts["indmoney"].id

    # Reseed cleanly migrates any transaction stuck in legacy Default Portfolio
    legacy_default = InvestmentAccount(
        user_id=seeded_user.id,
        name="Default Portfolio",
        account_type="manual",
        provider="manual",
        external_account_ref="default",
        currency="INR",
        is_active=True,
    )
    session.add(legacy_default)
    session.flush()
    first_infy_txn.account_id = legacy_default.id
    session.flush()

    seed_demo_data(session, user_id=seeded_user.id)
    session.refresh(first_infy_txn)
    assert first_infy_txn.account_id == accounts["zerodha"].id
    remaining_default = session.scalar(
        select(InvestmentAccount).where(
            InvestmentAccount.user_id == seeded_user.id,
            InvestmentAccount.provider == "manual",
            InvestmentAccount.external_account_ref == "default",
        )
    )
    assert remaining_default is None


def test_seed_fractional_us_tech_stocks_and_etfs(session: Session, seeded_user: User) -> None:
    """QQQ, NVDA, MSFT, GOOGL, AAPL, VOO seeded with fractional share quantities,
    and NVDA partial sell books fractional lot under FIFO."""
    seed_demo_data(session, user_id=seeded_user.id)

    symbols = set(
        session.scalars(
            select(Instrument.symbol).where(
                Instrument.user_id == seeded_user.id, Instrument.currency == "USD"
            )
        )
    )
    assert symbols == {"QQQ", "VOO", "NVDA", "MSFT", "GOOGL", "AAPL"}

    # QQQ has fractional units
    qqq = session.scalar(
        select(Instrument).where(Instrument.user_id == seeded_user.id, Instrument.symbol == "QQQ")
    )
    assert qqq is not None
    qqq_buys = session.scalars(
        select(InvestmentTransaction).where(
            InvestmentTransaction.instrument_id == qqq.id,
            InvestmentTransaction.transaction_type == "buy",
        )
    ).all()
    assert any(b.units % Decimal("1") != Decimal("0") for b in qqq_buys)

    # NVDA partial sell books a fractional realised lot
    nvda = session.scalar(
        select(Instrument).where(Instrument.user_id == seeded_user.id, Instrument.symbol == "NVDA")
    )
    assert nvda is not None
    nvda_lot = session.scalar(
        select(RealisedLot)
        .join(
            InvestmentTransaction,
            InvestmentTransaction.id == RealisedLot.sell_txn_id,
        )
        .where(InvestmentTransaction.instrument_id == nvda.id)
    )
    assert nvda_lot is not None
    assert nvda_lot.units == Decimal("1.25")


def test_seed_peer_ledger(session: Session, seeded_user: User) -> None:
    """Khatabook peer entries are seeded."""
    seed_demo_data(session, user_id=seeded_user.id)

    contacts = session.scalars(
        select(PeerContact).where(PeerContact.user_id == seeded_user.id)
    ).all()
    assert len(contacts) == 2

    entries = session.scalars(select(PeerEntry).where(PeerEntry.user_id == seeded_user.id)).all()
    assert len(entries) == 2
    assert {e.direction for e in entries} == {"you_gave", "you_got"}


def test_seed_writes_no_valuation_on_a_market_instrument(
    session: Session, seeded_user: User
) -> None:
    """A market-mode demo instrument carries no made-up "today" NAV (ADR-0022): offline it is
    valued at its trade price, and the price sync supplies the real close. Only the hand-priced
    fixed deposit keeps a seeded valuation, dated the seed day."""
    seed_demo_data(session, user_id=seeded_user.id)

    rows = session.scalars(select(Instrument)).all()
    market = [i for i in rows if i.pricing_mode == "market"]
    manual = [i for i in rows if i.pricing_mode == "manual"]
    assert market
    assert [(i.current_nav, i.nav_updated_at) for i in market] == [(None, None)] * len(market)
    assert [i.symbol for i in manual] == ["HDFC-FD-01"]
    assert manual[0].current_nav == Decimal(100)
    assert manual[0].nav_updated_at == clock.as_valuation_stamp(_ANCHOR)


def test_offline_demo_values_market_instruments_at_their_trade_price(
    session: Session, seeded_user: User
) -> None:
    seed_demo_data(session, user_id=seeded_user.id)

    by_symbol = {h.symbol: h for h in compute_holdings(session, user_id=seeded_user.id)}
    assert by_symbol["INFY"].price_source == "trade"
    assert by_symbol["INFY"].nav_staleness_days is None
    assert by_symbol["HDFC-FD-01"].price_source == "manual"


def test_reseed_clears_a_valuation_left_on_a_market_instrument(
    session: Session, seeded_user: User
) -> None:
    """A demo database seeded before this rule still has a NAV on every market instrument."""
    seed_demo_data(session, user_id=seeded_user.id)
    infy = session.scalars(select(Instrument).where(Instrument.symbol == "INFY")).one()
    infy.current_nav = Decimal("1650")
    infy.nav_updated_at = clock.as_valuation_stamp(_ANCHOR - timedelta(days=30))
    session.commit()

    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()

    session.refresh(infy)
    assert (infy.current_nav, infy.nav_updated_at) == (None, None)


def test_reseed_keeps_the_first_seed_date_of_a_manual_valuation(
    session: Session, seeded_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-stamping the date each boot would move the whole gain onto the newest chart day."""
    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()
    monkeypatch.setattr(clock, "today", lambda: _ANCHOR + timedelta(days=3))

    seed_demo_data(session, user_id=seeded_user.id)
    session.commit()

    fd = session.scalars(select(Instrument).where(Instrument.symbol == "HDFC-FD-01")).one()
    assert fd.current_nav == Decimal(100)
    assert fd.nav_updated_at == clock.as_valuation_stamp(_ANCHOR)
