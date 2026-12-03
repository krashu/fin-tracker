"""Unit tests for :mod:`app.services.tag_service`.

Covers:

* :func:`prefetch_tag_map` — aggregates merchant_tag_map rows onto their
  canonical (Phase A2), returns the winning category per canonical (pinned →
  highest hit_count → most-recent last_used → highest id).
* :func:`prefetch_tag_strength` — every (canonical, category) pair's summed
  strength, not just the winner.
* :func:`_aggregate_tag_rows` / :func:`merchant_agg_winner_key` — the
  aggregation + ranking `prefetch_tag_map` is built from.
* :func:`record_tag` — one-statement INSERT … ON CONFLICT DO UPDATE hit_count+1 upsert.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import Category, MerchantTagMap, User
from app.services import tag_service
from app.services.merchant_alias import EMPTY_RESOLVER, AliasResolver
from app.services.tag_service import (
    pin_tag,
    prefetch_tag_map,
    prefetch_tag_strength,
    record_tag,
    set_tag_pinned,
    should_learn_tag,
)
from tests.fk_bypass import foreign_keys_off


def _make_category(session: Session, user_id: uuid.UUID, name: str) -> Category:
    c = Category(color="#2a78d6", user_id=user_id, name=name, nature="variable")
    session.add(c)
    session.flush()
    return c


# ---------- prefetch_tag_map ----------------------------------------------


def test_prefetch_returns_empty_dict_for_empty_map(session: Session, user: User) -> None:
    assert prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER) == {}


def test_prefetch_picks_highest_hit_count_per_merchant(session: Session, user: User) -> None:
    food = _make_category(session, user.id, "Food")
    subs = _make_category(session, user.id, "Subscriptions")
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy",
                category_id=food.id,
                hit_count=5,
            ),
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy",
                category_id=subs.id,
                hit_count=2,
            ),
        ]
    )
    session.flush()

    result = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result == {"swiggy": food.id}


def test_prefetch_tiebreaks_by_last_used_then_id_desc(session: Session, user: User) -> None:
    """Same hit_count + same second-precision last_used → id DESC decides."""
    food = _make_category(session, user.id, "Food")
    subs = _make_category(session, user.id, "Subscriptions")
    same_instant = datetime.now(UTC).replace(microsecond=0)
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="zomato",
                category_id=food.id,
                hit_count=3,
                last_used=same_instant,
            ),
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="zomato",
                category_id=subs.id,
                hit_count=3,
                last_used=same_instant,
            ),
        ]
    )
    session.flush()

    # Sanity: the second insert has the larger id.
    rows = session.scalars(
        select(MerchantTagMap)
        .where(MerchantTagMap.merchant_normalized == "zomato")
        .order_by(MerchantTagMap.id.desc())
    ).all()
    winner_category_id = rows[0].category_id

    result = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result["zomato"] == winner_category_id


def test_prefetch_user_scoped(session: Session, user: User) -> None:
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()

    food = _make_category(session, user.id, "Food")
    other_food = _make_category(session, other.id, "Food")
    session.add_all(
        [
            MerchantTagMap(
                user_id=other.id,
                merchant_normalized="amazon",
                category_id=other_food.id,
                hit_count=10,
            ),
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="amazon",
                category_id=food.id,
                hit_count=1,
            ),
        ]
    )
    session.flush()

    result = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result == {"amazon": food.id}


def test_prefetch_skips_archived_category(session: Session, user: User) -> None:
    """The load-bearing guard: a tag-map row pointing at an archived category is
    invisible to the prefetch. Not defence-in-depth — category DELETE is a pure
    ``archived_at`` UPDATE that deliberately KEEPS the tag-map row, so this JOIN
    filter is the only thing stopping F3 prefilling an archived bucket.
    """
    archived = _make_category(session, user.id, "OldStuff")
    archived.archived_at = datetime.now(UTC)
    session.add(
        MerchantTagMap(
            user_id=user.id,
            merchant_normalized="orphan",
            category_id=archived.id,
            hit_count=5,
        )
    )
    session.flush()

    result = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result == {}


def test_prefetch_ignores_a_map_row_pointing_at_another_users_category(
    session: Session, user: User
) -> None:
    """The join restates ``Category.user_id``, not just ``MerchantTagMap.user_id``.

    ADR-0003 rule 7. The composite same-user FK on ``merchant_tag_map.category_id``
    (rule 10) refuses this row, so it is stored with FKs off: the read must hold on its
    own, independently of the DB guarantee.

    Defence-in-depth, NOT a live leak: every write path into ``category_id`` validates
    ownership first (``create_category_rule`` via ``validate_category_ids``,
    ``patch_category_rule`` touches only ``pinned``, and ``record_tag`` / ``pin_tag``
    are only reached with an id already through ``_assert_category_id_or_422``). What
    makes it worth closing anyway is that this is the one merchant-memory read whose
    result gets WRITTEN onto imported rows as ``auto_category_id``.
    """
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()
    theirs = _make_category(session, other.id, "TheirGroceries")
    with foreign_keys_off(session):
        session.add(
            MerchantTagMap(
                user_id=user.id,  # our row...
                merchant_normalized="bigbasket",
                category_id=theirs.id,  # ...pointing at their category
                hit_count=9,
            )
        )

    assert prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER) == {}


# ---------- record_tag ----------------------------------------------------


def test_record_tag_inserts_when_missing(session: Session, user: User) -> None:
    food = _make_category(session, user.id, "Food")

    record_tag(
        session,
        user_id=user.id,
        merchant_normalized="swiggy",
        category_id=food.id,
    )
    session.flush()

    row = session.scalar(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "swiggy")
    )
    assert row is not None
    assert row.category_id == food.id
    assert row.hit_count == 1


def test_record_tag_increments_existing(session: Session, user: User) -> None:
    food = _make_category(session, user.id, "Food")
    old_last_used = datetime.now(UTC) - timedelta(days=30)
    session.add(
        MerchantTagMap(
            user_id=user.id,
            merchant_normalized="swiggy",
            category_id=food.id,
            hit_count=1,
            last_used=old_last_used,
        )
    )
    session.flush()

    record_tag(
        session,
        user_id=user.id,
        merchant_normalized="swiggy",
        category_id=food.id,
    )
    session.flush()

    row = session.scalar(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "swiggy")
    )
    assert row is not None
    assert row.hit_count == 2
    # last_used advanced — strip tz for cross-dialect compare (SQLite stores naive).
    assert row.last_used.replace(tzinfo=None) > old_last_used.replace(tzinfo=None)


def test_record_tag_retag_leaves_old_row_alone(session: Session, user: User) -> None:
    food = _make_category(session, user.id, "Food")
    subs = _make_category(session, user.id, "Subscriptions")
    session.add(
        MerchantTagMap(
            user_id=user.id,
            merchant_normalized="netflix",
            category_id=food.id,
            hit_count=3,
        )
    )
    session.flush()

    record_tag(
        session,
        user_id=user.id,
        merchant_normalized="netflix",
        category_id=subs.id,
    )
    session.flush()

    food_row = session.scalar(
        select(MerchantTagMap).where(
            MerchantTagMap.merchant_normalized == "netflix",
            MerchantTagMap.category_id == food.id,
        )
    )
    subs_row = session.scalar(
        select(MerchantTagMap).where(
            MerchantTagMap.merchant_normalized == "netflix",
            MerchantTagMap.category_id == subs.id,
        )
    )
    assert food_row is not None
    assert food_row.hit_count == 3  # untouched
    assert subs_row is not None
    assert subs_row.hit_count == 1  # freshly inserted


def test_record_tag_noop_on_empty_merchant(session: Session, user: User) -> None:
    food = _make_category(session, user.id, "Food")

    record_tag(
        session,
        user_id=user.id,
        merchant_normalized="",
        category_id=food.id,
    )
    session.flush()

    assert session.scalars(select(MerchantTagMap)).all() == []


def test_record_tag_handles_concurrent_insert_race(
    engine: Engine, session: Session, user: User
) -> None:
    """A row committed by another connection is bumped, not duplicated.

    The two-connection race is not reproducible on SQLite-with-StaticPool (the writer
    lock serialises it), but the upsert has no read-then-write window to lose: this
    pins the observable outcome — one row, hit_count bumped — for a rule another
    session committed first.
    """
    food = _make_category(session, user.id, "Food")
    session.commit()
    _preinsert_racy(engine, user, food.id)

    record_tag(
        session,
        user_id=user.id,
        merchant_normalized="racy",
        category_id=food.id,
    )
    session.commit()

    rows = session.scalars(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "racy")
    ).all()
    assert len(rows) == 1
    assert rows[0].hit_count == 2


def test_record_tag_race_preserves_caller_pending_state(
    engine: Engine, session: Session, user: User
) -> None:
    """record_tag leaves the caller's pending, unflushed state alone.

    Regression guard for the original silent-data-loss bug (a ``session.rollback()``
    in the conflict path discarded the PATCH route's staged ``setattr``). The upsert
    opens no SAVEPOINT and rolls nothing back, so a pending mutation staged before
    the call must commit with it.
    """
    food = _make_category(session, user.id, "Food")
    session.commit()
    _preinsert_racy(engine, user, food.id)

    pending = Category(color="#2a78d6", user_id=user.id, name="PendingMutation", nature="variable")
    session.add(pending)  # no flush — any rollback would discard it

    record_tag(
        session,
        user_id=user.id,
        merchant_normalized="racy",
        category_id=food.id,
    )
    session.commit()

    assert pending.id is not None
    persisted = session.scalar(select(Category).where(Category.name == "PendingMutation"))
    assert persisted is not None
    rows = session.scalars(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "racy")
    ).all()
    assert len(rows) == 1
    assert rows[0].hit_count == 2


def test_record_tag_repeated_bumps_accumulate(session: Session, user: User) -> None:
    """Two same-triple bumps on a pre-existing rule add +2, not +1.

    Locks ADR-0004 rule 7 against a regression to a deferred increment, which under
    ``autoflush=False`` would collapse repeated same-instance bumps to a single +1.
    """
    food = _make_category(session, user.id, "Food")
    session.add(
        MerchantTagMap(
            user_id=user.id, merchant_normalized="swiggy", category_id=food.id, hit_count=5
        )
    )
    session.flush()

    for _ in range(2):
        record_tag(session, user_id=user.id, merchant_normalized="swiggy", category_id=food.id)
    session.flush()

    row = session.scalar(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "swiggy")
    )
    assert row is not None
    assert row.hit_count == 7  # 5 + 2


def test_record_tag_increment_is_a_single_statement(
    engine: Engine, session: Session, user: User
) -> None:
    """ADR-0004 rule 7: the bump is one ``INSERT … ON CONFLICT DO UPDATE``, no SELECT."""
    food = _make_category(session, user.id, "Food")
    session.add(
        MerchantTagMap(
            user_id=user.id, merchant_normalized="swiggy", category_id=food.id, hit_count=5
        )
    )
    session.flush()

    statements: list[str] = []

    def capture(conn: object, cursor: object, statement: str, *rest: object) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        record_tag(session, user_id=user.id, merchant_normalized="swiggy", category_id=food.id)
        assert len(statements) == 1
        sql = statements[0].upper()
        assert sql.startswith("INSERT INTO MERCHANT_TAG_MAP")
        assert "ON CONFLICT" in sql
        assert "DO UPDATE" in sql
        assert "SELECT" not in sql.split("RETURNING")[0]
        row = session.scalar(select(MerchantTagMap))
        assert row is not None
        assert row.hit_count == 6

        # Missing-row case: still exactly one statement, row lands at 1.
        statements.clear()
        record_tag(session, user_id=user.id, merchant_normalized="zomato", category_id=food.id)
        assert len(statements) == 1
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    zomato = session.scalar(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "zomato")
    )
    assert zomato is not None
    assert zomato.hit_count == 1


# ---------- should_learn_tag ----------------------------------------------


@pytest.mark.parametrize(
    ("transaction_type", "merchant", "expected"),
    [
        ("spend", "swiggy", True),  # refunds are spend rows (positive amount) — same type
        ("income", "swiggy", False),
        ("transfer", "swiggy", False),
        ("spend", "", False),
    ],
)
def test_should_learn_tag(transaction_type: str, merchant: str, expected: bool) -> None:
    assert (
        should_learn_tag(transaction_type=transaction_type, merchant_normalized=merchant)
        is expected
    )


# ---------- record_tag: narrowed IntegrityError handling ------------------


def _preinsert_racy(engine: Engine, user: User, category_id: int) -> None:
    """Commit a (user, "racy", category_id) rule via a parallel session so the
    row exists and the next INSERT of the same triple trips the unique constraint."""
    other_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    other = other_factory()
    try:
        other.add(
            MerchantTagMap(
                user_id=user.id, merchant_normalized="racy", category_id=category_id, hit_count=1
            )
        )
        other.commit()
    finally:
        other.close()


def _stub_scalar_misses(session: Session, monkeypatch: pytest.MonkeyPatch, misses: int) -> None:
    """Force ``session.scalar`` to return None for its next ``misses`` calls
    (record_tag's existence probe, and optionally its post-conflict refetch)."""
    real_scalar = session.scalar
    remaining = [misses]

    def stubbed(*args: object, **kwargs: object) -> object:
        if remaining[0] > 0:
            remaining[0] -= 1
            return None
        return real_scalar(*args, **kwargs)

    monkeypatch.setattr(session, "scalar", stubbed)


def test_record_tag_reraises_unexpected_integrity_error(session: Session, user: User) -> None:
    """A non-conflict IntegrityError (FK to a nonexistent category) propagates."""
    with pytest.raises(IntegrityError):
        record_tag(session, user_id=user.id, merchant_normalized="racy", category_id=999_999)


# ---------- pin_tag / set_tag_pinned (F3 rule authoring) ------------------


def test_prefetch_all_unpinned_unchanged(session: Session, user: User) -> None:
    """Regression: with no pinned rows the ``pinned DESC`` tiebreak is a no-op, so
    the winner is still the highest hit_count — byte-identical to pre-authoring."""
    food = _make_category(session, user.id, "Food")
    subs = _make_category(session, user.id, "Subscriptions")
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy", category_id=food.id, hit_count=5
            ),
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy", category_id=subs.id, hit_count=9
            ),
        ]
    )
    session.flush()
    assert prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER) == {
        "swiggy": subs.id
    }


def test_prefetch_pinned_beats_higher_hit_count(session: Session, user: User) -> None:
    """The load-bearing behaviour: a pinned rule outranks any higher-hit_count
    learned row for the same merchant."""
    food = _make_category(session, user.id, "Food")
    subs = _make_category(session, user.id, "Subscriptions")
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy",
                category_id=food.id,
                hit_count=1,
                pinned=True,
            ),
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy", category_id=subs.id, hit_count=99
            ),
        ]
    )
    session.flush()
    assert prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER) == {
        "swiggy": food.id
    }


def test_pin_tag_inserts_new_pinned_row(session: Session, user: User) -> None:
    food = _make_category(session, user.id, "Food")
    row = pin_tag(session, user_id=user.id, merchant_normalized="swiggy", category_id=food.id)
    session.flush()
    assert row.pinned is True
    assert row.hit_count == 1  # authored floor
    assert row.category_id == food.id


def test_pin_tag_pins_existing_without_touching_hit_count(session: Session, user: User) -> None:
    """A pin is an assertion, not an observed decision — hit_count/last_used stay."""
    food = _make_category(session, user.id, "Food")
    old = datetime.now(UTC) - timedelta(days=30)
    session.add(
        MerchantTagMap(
            user_id=user.id,
            merchant_normalized="swiggy",
            category_id=food.id,
            hit_count=7,
            last_used=old,
        )
    )
    session.flush()

    pin_tag(session, user_id=user.id, merchant_normalized="swiggy", category_id=food.id)
    session.flush()

    row = session.scalar(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "swiggy")
    )
    assert row is not None
    assert row.pinned is True
    assert row.hit_count == 7  # untouched
    assert row.last_used.replace(tzinfo=None) == old.replace(tzinfo=None)  # untouched


def test_pin_tag_unpins_sibling_categories(session: Session, user: User) -> None:
    """Pinning a second category un-pins the first (single pinned category per
    merchant), but the sibling row survives with its learned hit_count intact."""
    food = _make_category(session, user.id, "Food")
    gift = _make_category(session, user.id, "Gift")
    session.add(
        MerchantTagMap(
            user_id=user.id,
            merchant_normalized="amazon",
            category_id=food.id,
            hit_count=3,
            pinned=True,
        )
    )
    session.flush()

    pin_tag(session, user_id=user.id, merchant_normalized="amazon", category_id=gift.id)
    session.flush()

    food_row = session.scalar(
        select(MerchantTagMap).where(
            MerchantTagMap.merchant_normalized == "amazon",
            MerchantTagMap.category_id == food.id,
        )
    )
    assert food_row is not None
    assert food_row.pinned is False  # un-pinned
    assert food_row.hit_count == 3  # learning intact
    pinned = session.scalars(
        select(MerchantTagMap).where(
            MerchantTagMap.merchant_normalized == "amazon",
            MerchantTagMap.pinned.is_(True),
        )
    ).all()
    assert len(pinned) == 1
    assert pinned[0].category_id == gift.id


def test_pin_tag_recovers_from_insert_race(
    engine: Engine, session: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loser of the insert race refetches the existing row and pins it (no bump)."""
    food = _make_category(session, user.id, "Food")
    session.commit()
    _preinsert_racy(engine, user, food.id)  # hit_count=1, unpinned

    _stub_scalar_misses(session, monkeypatch, 1)  # probe miss → INSERT → conflict → refetch
    row = pin_tag(session, user_id=user.id, merchant_normalized="racy", category_id=food.id)
    session.commit()

    assert row.pinned is True
    assert row.hit_count == 1  # refetched existing row — hit_count untouched
    rows = session.scalars(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "racy")
    ).all()
    assert len(rows) == 1


def test_pin_tag_conflict_no_winner_raises(
    engine: Engine, session: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlike record_tag (logs + returns), an explicit pin FAILS LOUDLY if the
    post-conflict refetch finds no winner — it must never 'succeed' creating nothing."""
    food = _make_category(session, user.id, "Food")
    session.commit()
    _preinsert_racy(engine, user, food.id)

    _stub_scalar_misses(session, monkeypatch, 2)  # probe miss + refetch miss
    with pytest.raises(RuntimeError, match="winner refetch missed"):
        pin_tag(session, user_id=user.id, merchant_normalized="racy", category_id=food.id)


def test_set_tag_pinned_toggle_preserves_hit_count(session: Session, user: User) -> None:
    """Pin the lower-hit_count category → it wins; un-pin → reverts to the higher.
    hit_count is never touched by either toggle."""
    food = _make_category(session, user.id, "Food")
    subs = _make_category(session, user.id, "Subscriptions")
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy", category_id=food.id, hit_count=2
            ),
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy", category_id=subs.id, hit_count=8
            ),
        ]
    )
    session.flush()
    food_row = session.scalar(
        select(MerchantTagMap).where(
            MerchantTagMap.merchant_normalized == "swiggy",
            MerchantTagMap.category_id == food.id,
        )
    )
    assert food_row is not None

    set_tag_pinned(session, user_id=user.id, map_id=food_row.id, pinned=True)
    session.flush()
    result = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result == {"swiggy": food.id}
    assert food_row.hit_count == 2  # untouched

    set_tag_pinned(session, user_id=user.id, map_id=food_row.id, pinned=False)
    session.flush()
    result = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result == {"swiggy": subs.id}  # reverted
    assert food_row.hit_count == 2  # still untouched


def test_set_tag_pinned_missing_returns_none(session: Session, user: User) -> None:
    assert set_tag_pinned(session, user_id=user.id, map_id=999999, pinned=True) is None


# ---------- Phase A2: aggregation, ranking agreement, isolation -----------


def test_merchant_agg_winner_key_agrees_with_sql_ordering(session: Session, user: User) -> None:
    """Ranking agreement (required test 2): the Python winner pick over an
    aggregated group must agree with the SQL ORDER BY over raw rows, on a
    fixture exercising pinned, a hit_count tie, and a last_used tie."""
    food = _make_category(session, user.id, "Food")
    gift = _make_category(session, user.id, "Gift")
    subs = _make_category(session, user.id, "Subscriptions")
    ts = datetime(2026, 5, 1, 12, 0, 0)
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy",
                category_id=food.id,
                hit_count=4,
                last_used=ts,
                pinned=True,
            ),
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy",
                category_id=gift.id,
                hit_count=4,
                last_used=ts,
            ),
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy",
                category_id=subs.id,
                hit_count=1,
                last_used=ts,
            ),
        ]
    )
    session.flush()

    sql_winner = session.execute(
        select(MerchantTagMap.category_id)
        .join(Category, Category.id == MerchantTagMap.category_id)
        .where(MerchantTagMap.user_id == user.id, Category.user_id == user.id)
        .order_by(*tag_service.merchant_map_winner_order(MerchantTagMap))
        .limit(1)
    ).scalar_one()

    groups = tag_service._aggregate_tag_rows(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    py_winner = max(
        groups["swiggy"].items(), key=lambda kv: tag_service.merchant_agg_winner_key(kv[1])
    )[0]
    assert py_winner == sql_winner


def test_aggregate_tag_rows_sums_across_aliased_merchants(session: Session, user: User) -> None:
    """Aggregation (required test 3): three distinct raw descriptors under one
    alias sum to a canonical hit_count of 3."""
    food = _make_category(session, user.id, "Food")
    resolver = AliasResolver(((("swiggy",), "food"),))
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy blr 111", category_id=food.id
            ),
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy blr 222", category_id=food.id
            ),
            MerchantTagMap(
                user_id=user.id, merchant_normalized="upi swiggy 333", category_id=food.id
            ),
        ]
    )
    session.flush()

    assert prefetch_tag_map(session, user_id=user.id, resolver=resolver) == {"food": food.id}
    strength = prefetch_tag_strength(session, user_id=user.id, resolver=resolver)
    assert strength[("food", food.id)] == (3, False)


def test_archived_filter_bites_per_raw_row_under_aliasing(session: Session, user: User) -> None:
    """Required test 4, under aliasing specifically: one raw merchant aliased
    to a canonical points at an archived category; a second raw merchant
    under the SAME canonical points at a live one. Only the live row's
    hit_count survives the sum — the archived one is dropped entirely, not
    merged in."""
    live = _make_category(session, user.id, "Food")
    archived = _make_category(session, user.id, "OldFood")
    archived.archived_at = datetime(2026, 1, 1)
    resolver = AliasResolver(((("swiggy",), "food"),))
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id,
                merchant_normalized="swiggy old",
                category_id=archived.id,
                hit_count=9,
            ),
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy new", category_id=live.id, hit_count=1
            ),
        ]
    )
    session.flush()

    assert prefetch_tag_map(session, user_id=user.id, resolver=resolver) == {"food": live.id}
    strength = prefetch_tag_strength(session, user_id=user.id, resolver=resolver)
    assert strength[("food", live.id)] == (1, False)
    assert ("food", archived.id) not in strength


def test_prefetch_tag_map_user_b_alias_does_not_leak_into_user_a(
    session: Session, user: User
) -> None:
    """Tenant isolation (required test 6): user B's alias folding multiple raw
    merchants together must never influence user A's prefill, even when A has
    no alias of their own for the same raw string."""
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()
    a_food = _make_category(session, user.id, "Food")
    b_food = _make_category(session, other.id, "Food")
    session.add_all(
        [
            MerchantTagMap(
                user_id=user.id, merchant_normalized="swiggy", category_id=a_food.id, hit_count=1
            ),
            MerchantTagMap(
                user_id=other.id,
                merchant_normalized="swiggy blr 1",
                category_id=b_food.id,
                hit_count=1,
            ),
            MerchantTagMap(
                user_id=other.id,
                merchant_normalized="swiggy blr 2",
                category_id=b_food.id,
                hit_count=1,
            ),
        ]
    )
    session.flush()
    b_resolver = AliasResolver(((("swiggy",), "food"),))

    # User A has no alias — resolver is EMPTY_RESOLVER regardless of what B's
    # alias table looks like; A's own raw key is untouched.
    result_a = prefetch_tag_map(session, user_id=user.id, resolver=EMPTY_RESOLVER)
    assert result_a == {"swiggy": a_food.id}
    strength_b = prefetch_tag_strength(session, user_id=other.id, resolver=b_resolver)
    assert strength_b[("food", b_food.id)] == (2, False)


def test_set_tag_pinned_cross_user_returns_none(session: Session, user: User) -> None:
    other = User(id=uuid.uuid4())
    session.add(other)
    session.flush()
    other_cat = _make_category(session, other.id, "Food")
    row = MerchantTagMap(user_id=other.id, merchant_normalized="swiggy", category_id=other_cat.id)
    session.add(row)
    session.flush()

    assert set_tag_pinned(session, user_id=user.id, map_id=row.id, pinned=True) is None
    session.refresh(row)
    assert row.pinned is False  # untouched


def test_record_tag_bump_preserves_pinned(session: Session, user: User) -> None:
    """Learning bumps a pinned row's hit_count but never clears the pin."""
    food = _make_category(session, user.id, "Food")
    pin_tag(session, user_id=user.id, merchant_normalized="swiggy", category_id=food.id)
    session.flush()

    record_tag(session, user_id=user.id, merchant_normalized="swiggy", category_id=food.id)
    session.flush()

    row = session.scalar(
        select(MerchantTagMap).where(MerchantTagMap.merchant_normalized == "swiggy")
    )
    assert row is not None
    assert row.pinned is True
    assert row.hit_count == 2  # 1 (authored floor) + 1 (learned)


# ---------- A36: learning writes the canonical key (ADR-0004 rule 1) -------


def test_learn_writes_the_canonical_key(session: Session, user: User) -> None:
    """A teach on a raw descriptor lands on the alias canonical, never the raw string."""
    from app.models import Label, MerchantLabelMap
    from app.services.merchant_alias import build_resolver
    from app.services.merchant_labels import learn_merchant_memory

    resolver = build_resolver([("swiggy", "swiggy")])
    food = _make_category(session, user.id, "Food")
    lbl = Label(user_id=user.id, name="online")
    session.add(lbl)
    session.flush()

    learn_merchant_memory(
        session,
        user_id=user.id,
        resolver=resolver,
        merchant_normalized="upi swiggy 12345",
        transaction_type="spend",
        category_id=food.id,
        label_ids=[lbl.id],
    )
    session.flush()

    tags = session.scalars(select(MerchantTagMap)).all()
    assert [(t.merchant_normalized, t.hit_count) for t in tags] == [("swiggy", 1)]
    labels = session.scalars(select(MerchantLabelMap)).all()
    assert [(m.merchant_normalized, m.hit_count) for m in labels] == [("swiggy", 1)]


# ---------- unknown-via canonicals (ADR-0011 rule 12) ------------------------


def test_unknown_via_canonical_is_never_taught(session: Session, user: User) -> None:
    from app.models import Label, MerchantLabelMap
    from app.services.merchant_alias import build_resolver
    from app.services.merchant_labels import learn_merchant_memory

    food = _make_category(session, user.id, "Food")
    lbl = Label(user_id=user.id, name="online")
    session.add(lbl)
    session.flush()
    resolver = build_resolver([])

    taught = learn_merchant_memory(
        session,
        user_id=user.id,
        resolver=resolver,
        merchant_normalized="upi/9876543210@ybl",
        transaction_type="spend",
        category_id=food.id,
        label_ids=[lbl.id],
    )
    session.flush()
    assert taught is False
    assert session.scalars(select(MerchantTagMap)).all() == []
    assert session.scalars(select(MerchantLabelMap)).all() == []

    # Counter-check: a VPA that names someone still teaches.
    assert (
        learn_merchant_memory(
            session,
            user_id=user.id,
            resolver=resolver,
            merchant_normalized="upi/zomatoonline@paytm",
            transaction_type="spend",
            category_id=food.id,
        )
        is True
    )
    session.flush()
    assert len(session.scalars(select(MerchantTagMap)).all()) == 1


def test_prefetch_skips_unknown_via_groups(session: Session, user: User) -> None:
    from app.services.merchant_alias import build_resolver

    food = _make_category(session, user.id, "Food")
    session.add(
        MerchantTagMap(
            user_id=user.id,
            merchant_normalized="upi/9876543210@ybl",
            category_id=food.id,
            hit_count=5,
        )
    )
    session.flush()
    resolver = build_resolver([])
    assert prefetch_tag_map(session, user_id=user.id, resolver=resolver) == {}
    assert prefetch_tag_strength(session, user_id=user.id, resolver=resolver) == {}
