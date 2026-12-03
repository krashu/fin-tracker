"""category nature, icon, CHECKs, taxonomy upgrade, and retire system:investment_transfer

Revision ID: 0055_category_nature_icon_and_taxonomy
Revises: 0054_allocation_targets
Create Date: 2026-12-01

Implements the schema and data deltas in plans/category-schema-and-taxonomy-plan.md:
1. Adds nullable ``nature`` (Enum fixed|variable|excluded) and ``icon`` (String(32))
   columns plus ``ck_categories_category_nature`` CHECK on ``categories``.
2. Retires ``system:investment_transfer`` into ``Investments & Savings`` (reassigning
   all transaction/pre_link/rule references cleanly and archiving the system row).
3. Upgrades the default spend taxonomy (13 roots + 29 subcategories, including
   ``Family & Education`` with ``Parents & Family`` nature='fixed', ``Taxes & Prepayments``,
   renamed roots/children) and flattens ``Income ->`` into 8 flat income roots (adding
   ``Tax Refunds``, ``Gifts & Windfalls``, ``Redemptions & Maturities``).
4. Backfills ``nature`` & ``icon`` safely for all existing rows (defaulting legacy
   ``spend`` roots to ``variable`` before enforcing CHECK constraints) and syncs
   the upgraded seed merchant dictionary.
5. Enforces ``ck_categories_spend_root_nature`` and ``ck_categories_income_nature``
   using SQLite batch table rebuild with partial-index drop/recreate (ADR-0001).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision: str = "0055_category_nature_icon_and_taxonomy"
down_revision: str | Sequence[str] | None = "0054_allocation_targets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTIVE = "archived_at IS NULL"
_NATURE_ENUM = "nature IN ('fixed', 'variable', 'excluded')"
_SPEND_ROOT_NATURE = "(kind != 'spend') OR (parent_id IS NOT NULL) OR (nature IS NOT NULL)"
_INCOME_NATURE = "(kind != 'income') OR (nature IS NULL) OR (nature = 'excluded')"

_NATURE_TYPE = sa.Enum(
    "fixed",
    "variable",
    "excluded",
    name="category_nature",
    native_enum=False,
    create_constraint=False,
)

_PALETTE: tuple[str, ...] = (
    "#2a78d6",
    "#008300",
    "#d55181",
    "#c98500",
    "#1baf7a",
    "#d95926",
    "#6c5cd6",
    "#e34948",
    "#0e97c4",
    "#c23b6b",
    "#6f9e15",
    "#b246c0",
    "#a9682f",
    "#0e9488",
)

# Frozen spend root renames: (old_name, new_name)
_SPEND_ROOT_RENAMES: tuple[tuple[str, str], ...] = (
    ("Transport & Commute", "Transport & Vehicle"),
    ("Shopping", "Shopping & Personal Care"),
    ("Healthcare", "Health & Wellness"),
    ("Travel & Vacations", "Travel"),
    ("Loans & EMIs", "EMIs, Insurance & Fees"),
)

# Frozen spend subcategory renames: (old_name, new_name)
_SPEND_SUB_RENAMES: tuple[tuple[str, str], ...] = (
    ("Rent & Maintenance", "Rent & Society"),
    ("Vehicle Service & Fuel", "Fuel & Vehicle Care"),
    ("Clothing & Personal", "Clothing & Accessories"),
    ("Streaming & Subscriptions", "Streaming & Apps"),
    ("Stocks & Securities", "Stocks & ETFs"),
)

# Frozen spend taxonomy & metadata
_SPEND_ROOTS: tuple[tuple[str, str, str, str], ...] = (
    ("Food & Dining", "#d95926", "variable", "utensils"),
    ("Housing & Utilities", "#6c5cd6", "fixed", "home"),
    ("Transport & Vehicle", "#2a78d6", "variable", "car"),
    ("Shopping & Personal Care", "#d55181", "variable", "shopping-bag"),
    ("Health & Wellness", "#e34948", "variable", "heart-pulse"),
    ("Entertainment & Subscriptions", "#b246c0", "variable", "play"),
    ("Travel", "#0e97c4", "variable", "plane"),
    ("Family & Education", "#a9682f", "variable", "gift"),
    ("EMIs, Insurance & Fees", "#c23b6b", "fixed", "shield"),
    ("Investments & Savings", "#008300", "excluded", "trending-up"),
    ("Taxes & Prepayments", "#0e9488", "excluded", "landmark"),
    ("Cashback", "#c98500", "variable", "percent"),
    ("Other", "#94a3b8", "variable", "tag"),
)

_SPEND_NEW_SUBS: tuple[tuple[str, str, str | None], ...] = (
    ("Housing & Utilities", "Domestic Help & Services", None),
    ("Shopping & Personal Care", "Salon & Grooming", None),
    ("Health & Wellness", "Gym & Fitness", None),
    ("Family & Education", "Parents & Family", "fixed"),
    ("Family & Education", "Education & Courses", None),
    ("Family & Education", "Gifts & Festivals", None),
    ("EMIs, Insurance & Fees", "Health & Term Life", None),
    ("EMIs, Insurance & Fees", "Motor & Asset Insurance", None),
    ("EMIs, Insurance & Fees", "Bank & Card Fees", None),
    ("Investments & Savings", "FD, PPF & Debt", None),
    ("Taxes & Prepayments", "Income & Advance Tax", None),
    ("Taxes & Prepayments", "Loan Prepayments", None),
)

_NEW_SPEND_ROOT_NAMES = ("Family & Education", "Taxes & Prepayments")

# Promoted income children under legacy "Income" -> flat roots: (old_name, new_name, color, icon)
_INCOME_PROMOTIONS: tuple[tuple[str, str, str, str], ...] = (
    ("Salary", "Salary & Bonus", "#008300", "briefcase"),
    ("Freelancing", "Freelance & Consulting", "#2a78d6", "laptop"),
    ("Investment Returns", "Dividends & Interest", "#1baf7a", "trending-up"),
    ("Rental Income", "Rental Income", "#6c5cd6", "home"),
)

_INCOME_ROOTS: tuple[tuple[str, str, str | None, str], ...] = (
    ("Salary & Bonus", "#008300", None, "briefcase"),
    ("Freelance & Consulting", "#2a78d6", None, "laptop"),
    ("Dividends & Interest", "#1baf7a", None, "trending-up"),
    ("Rental Income", "#6c5cd6", None, "home"),
    ("Tax Refunds", "#0e97c4", None, "receipt"),
    ("Gifts & Windfalls", "#c98500", None, "gift"),
    ("Redemptions & Maturities", "#0e9488", "excluded", "banknote"),
    ("Other", "#94a3b8", None, "tag"),
)

_NEW_INCOME_ROOT_NAMES = ("Tax Refunds", "Gifts & Windfalls", "Redemptions & Maturities")

# Existing canonical merchants whose seeded category changed:
# (canonical, old_category_name_after_renames, new_category_name)
_REMAPPED_SEED_MERCHANTS: tuple[tuple[str, str, str], ...] = (
    ("cult fit", "Doctor & Diagnostics", "Gym & Fitness"),
    ("nykaa", "Clothing & Accessories", "Salon & Grooming"),
    ("decathlon", "Clothing & Accessories", "Gym & Fitness"),
    ("urban company", "Rent & Society", "Domestic Help & Services"),
)

# New seeded merchants added in 0055: (pattern, canonical, category_name)
_NEW_SEED_MERCHANTS: tuple[tuple[str, str, str], ...] = (
    ("blinkit", "blinkit", "Groceries"),
    ("zepto", "zepto", "Groceries"),
    ("zerodha", "zerodha", "Stocks & ETFs"),
    ("groww", "groww", "Mutual Funds & SIPs"),
    ("kuvera", "kuvera", "Mutual Funds & SIPs"),
    ("hdfc ergo", "hdfc ergo", "Health & Term Life"),
    ("lic", "lic", "Health & Term Life"),
    ("acko", "acko", "Motor & Asset Insurance"),
    ("hpcl", "hpcl", "Fuel & Vehicle Care"),
    ("iocl", "iocl", "Fuel & Vehicle Care"),
    ("bpcl", "bpcl", "Fuel & Vehicle Care"),
    ("bescom", "bescom", "Bills & Utilities"),
)

_users = sa.table("users", sa.column("id", sa.Uuid()))

_categories = sa.table(
    "categories",
    sa.column("id", sa.Integer()),
    sa.column("user_id", sa.Uuid()),
    sa.column("parent_id", sa.Integer()),
    sa.column("name", sa.String()),
    sa.column("kind", sa.String()),
    sa.column("is_seeded", sa.Boolean()),
    sa.column("archived_at", sa.DateTime()),
    sa.column("color", sa.String()),
    sa.column("nature", sa.String()),
    sa.column("icon", sa.String()),
)

_transactions = sa.table(
    "transactions",
    sa.column("id", sa.Integer()),
    sa.column("user_id", sa.Uuid()),
    sa.column("category_id", sa.Integer()),
    sa.column("pre_link_category_id", sa.Integer()),
    sa.column("auto_category_id", sa.Integer()),
)

_merchant_alias = sa.table(
    "merchant_alias",
    sa.column("id", sa.Integer()),
    sa.column("user_id", sa.Uuid()),
    sa.column("pattern", sa.String()),
    sa.column("canonical", sa.String()),
    sa.column("is_seeded", sa.Boolean()),
)

_merchant_tag_map = sa.table(
    "merchant_tag_map",
    sa.column("id", sa.Integer()),
    sa.column("user_id", sa.Uuid()),
    sa.column("merchant_normalized", sa.String()),
    sa.column("category_id", sa.Integer()),
    sa.column("hit_count", sa.Integer()),
    sa.column("last_used", sa.DateTime()),
    sa.column("pinned", sa.Boolean()),
)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _drop_partial_index() -> None:
    op.drop_index("uq_categories_active_user_name", table_name="categories")


def _create_partial_index() -> None:
    op.create_index(
        "uq_categories_active_user_name",
        "categories",
        ["user_id", "name", "kind"],
        unique=True,
        sqlite_where=sa.text(_ACTIVE),
        postgresql_where=sa.text(_ACTIVE),
    )


def _fold_merchant_tag_map(
    bind: sa.Connection, *, user_id: object, old_cat_id: int, new_cat_id: int
) -> None:
    """Move all merchant_tag_map rows from old_cat_id to new_cat_id, folding duplicates."""
    rows = bind.execute(
        sa.select(
            _merchant_tag_map.c.id,
            _merchant_tag_map.c.merchant_normalized,
            _merchant_tag_map.c.hit_count,
            _merchant_tag_map.c.last_used,
            _merchant_tag_map.c.pinned,
        ).where(
            _merchant_tag_map.c.user_id == user_id,
            _merchant_tag_map.c.category_id == old_cat_id,
        )
    ).all()
    for row in rows:
        target = bind.execute(
            sa.select(
                _merchant_tag_map.c.id,
                _merchant_tag_map.c.hit_count,
                _merchant_tag_map.c.last_used,
                _merchant_tag_map.c.pinned,
            ).where(
                _merchant_tag_map.c.user_id == user_id,
                _merchant_tag_map.c.merchant_normalized == row.merchant_normalized,
                _merchant_tag_map.c.category_id == new_cat_id,
            )
        ).first()
        if target is None:
            bind.execute(
                _merchant_tag_map.update()
                .where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == row.id,
                )
                .values(category_id=new_cat_id)
            )
        else:
            max_last = row.last_used
            if target.last_used is not None and (max_last is None or target.last_used > max_last):
                max_last = target.last_used
            bind.execute(
                _merchant_tag_map.delete().where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == row.id,
                )
            )
            bind.execute(
                _merchant_tag_map.update()
                .where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == target.id,
                )
                .values(
                    hit_count=target.hit_count + row.hit_count,
                    pinned=bool(target.pinned or row.pinned),
                    last_used=max_last,
                )
            )


def _reassign_category_refs(
    bind: sa.Connection, *, user_id: object, old_cat_id: int, new_cat_id: int
) -> None:
    bind.execute(
        _transactions.update()
        .where(
            _transactions.c.user_id == user_id,
            _transactions.c.category_id == old_cat_id,
        )
        .values(category_id=new_cat_id)
    )
    bind.execute(
        _transactions.update()
        .where(
            _transactions.c.user_id == user_id,
            _transactions.c.pre_link_category_id == old_cat_id,
        )
        .values(pre_link_category_id=new_cat_id)
    )
    _fold_merchant_tag_map(bind, user_id=user_id, old_cat_id=old_cat_id, new_cat_id=new_cat_id)


def _active_cat_id(
    bind: sa.Connection, *, user_id: object, name: str, kind: str, root_only: bool = False
) -> int | None:
    conds = [
        _categories.c.user_id == user_id,
        _categories.c.name == name,
        _categories.c.kind == kind,
        _categories.c.archived_at.is_(None),
    ]
    if root_only:
        conds.append(_categories.c.parent_id.is_(None))
    return bind.scalar(sa.select(_categories.c.id).where(*conds))


def _is_category_referenced(bind: sa.Connection, user_id: object, category_id: int) -> bool:
    if (
        bind.scalar(
            sa.select(_transactions.c.id)
            .where(
                _transactions.c.user_id == user_id,
                sa.or_(
                    _transactions.c.category_id == category_id,
                    _transactions.c.pre_link_category_id == category_id,
                    _transactions.c.auto_category_id == category_id,
                ),
            )
            .limit(1)
        )
        is not None
    ):
        return True
    if (
        bind.scalar(
            sa.select(_categories.c.id)
            .where(_categories.c.user_id == user_id, _categories.c.parent_id == category_id)
            .limit(1)
        )
        is not None
    ):
        return True
    return (
        bind.scalar(
            sa.select(_merchant_tag_map.c.id)
            .where(
                _merchant_tag_map.c.user_id == user_id,
                _merchant_tag_map.c.category_id == category_id,
            )
            .limit(1)
        )
        is not None
    )


def _retire_system_investment_transfer(
    bind: sa.Connection, *, user_id: object, now: datetime
) -> None:
    sys_rows = bind.execute(
        sa.select(
            _categories.c.id,
            _categories.c.archived_at,
        ).where(
            _categories.c.user_id == user_id,
            _categories.c.name == "system:investment_transfer",
            _categories.c.kind == "spend",
        )
    ).all()
    existing_inv = bind.execute(
        sa.select(_categories.c.id, _categories.c.parent_id).where(
            _categories.c.user_id == user_id,
            _categories.c.name == "Investments & Savings",
            _categories.c.kind == "spend",
            _categories.c.archived_at.is_(None),
        )
    ).first()

    if existing_inv is None:
        bind.execute(
            _categories.insert().values(
                user_id=user_id,
                name="Investments & Savings",
                kind="spend",
                is_seeded=True,
                color="#008300",
                nature="excluded",
                icon="trending-up",
                parent_id=None,
            )
        )
        inv_id = _active_cat_id(bind, user_id=user_id, name="Investments & Savings", kind="spend")
        assert inv_id is not None
    else:
        inv_id = existing_inv.id
        if existing_inv.parent_id is not None:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == inv_id)
                .values(nature="excluded")
            )

    for sys_row in sys_rows:
        _reassign_category_refs(bind, user_id=user_id, old_cat_id=sys_row.id, new_cat_id=inv_id)
        if sys_row.archived_at is None:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == sys_row.id)
                .values(archived_at=now, nature="excluded", icon="trending-up")
            )


def _upgrade_spend_taxonomy(bind: sa.Connection, *, user_id: object) -> None:
    # 1. Rename existing active spend roots where non-conflicting
    for old_name, new_name in _SPEND_ROOT_RENAMES:
        if _active_cat_id(bind, user_id=user_id, name=new_name, kind="spend") is not None:
            continue
        old_id = bind.scalar(
            sa.select(_categories.c.id).where(
                _categories.c.user_id == user_id,
                _categories.c.name == old_name,
                _categories.c.kind == "spend",
                _categories.c.parent_id.is_(None),
                _categories.c.archived_at.is_(None),
            )
        )
        if old_id is not None:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == old_id)
                .values(name=new_name)
            )

    # 2. Rename existing active spend subcategories where non-conflicting
    for old_name, new_name in _SPEND_SUB_RENAMES:
        if _active_cat_id(bind, user_id=user_id, name=new_name, kind="spend") is not None:
            continue
        old_id = bind.scalar(
            sa.select(_categories.c.id).where(
                _categories.c.user_id == user_id,
                _categories.c.name == old_name,
                _categories.c.kind == "spend",
                _categories.c.parent_id.is_not(None),
                _categories.c.archived_at.is_(None),
            )
        )
        if old_id is not None:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == old_id)
                .values(name=new_name)
            )

    # 3. Insert new spend roots if user has no active row of that name
    for name, color, nature, icon in _SPEND_ROOTS:
        if name not in _NEW_SPEND_ROOT_NAMES:
            continue
        if _active_cat_id(bind, user_id=user_id, name=name, kind="spend") is None:
            bind.execute(
                _categories.insert().values(
                    user_id=user_id,
                    name=name,
                    kind="spend",
                    is_seeded=True,
                    color=color,
                    nature=nature,
                    icon=icon,
                    parent_id=None,
                )
            )

    # 4. Insert new spend subcategories under their active roots (never nest depth >= 3)
    for parent_name, sub_name, sub_nature in _SPEND_NEW_SUBS:
        parent_id = _active_cat_id(
            bind, user_id=user_id, name=parent_name, kind="spend", root_only=True
        )
        if parent_id is None:
            continue
        if _active_cat_id(bind, user_id=user_id, name=sub_name, kind="spend") is None:
            bind.execute(
                _categories.insert().values(
                    user_id=user_id,
                    name=sub_name,
                    kind="spend",
                    is_seeded=True,
                    color=None,
                    nature=sub_nature,
                    icon=None,
                    parent_id=parent_id,
                )
            )

    # 5. Backfill nature & icon on matching seeded spend roots (and Parents & Family override)
    for name, color, nature, icon in _SPEND_ROOTS:
        bind.execute(
            _categories.update()
            .where(
                _categories.c.user_id == user_id,
                _categories.c.name == name,
                _categories.c.kind == "spend",
                _categories.c.parent_id.is_(None),
                _categories.c.archived_at.is_(None),
            )
            .values(
                color=sa.func.coalesce(_categories.c.color, color),
                nature=nature,
                icon=icon,
            )
        )
    bind.execute(
        _categories.update()
        .where(
            _categories.c.user_id == user_id,
            _categories.c.name == "Parents & Family",
            _categories.c.kind == "spend",
            _categories.c.parent_id.is_not(None),
            _categories.c.archived_at.is_(None),
        )
        .values(nature="fixed")
    )

    # 6. Safe fallback for ALL remaining spend roots (including archived & user-created)
    bind.execute(
        _categories.update()
        .where(
            _categories.c.user_id == user_id,
            _categories.c.kind == "spend",
            _categories.c.parent_id.is_(None),
            _categories.c.nature.is_(None),
        )
        .values(nature="variable")
    )


def _upgrade_income_taxonomy(bind: sa.Connection, *, user_id: object, now: datetime) -> None:
    income_wrapper = bind.execute(
        sa.select(_categories.c.id).where(
            _categories.c.user_id == user_id,
            _categories.c.name == "Income",
            _categories.c.kind == "income",
            _categories.c.parent_id.is_(None),
            _categories.c.archived_at.is_(None),
        )
    ).first()

    if income_wrapper is not None:
        wrapper_id = income_wrapper.id
        promo_by_old = {old: (new, col, icn) for old, new, col, icn in _INCOME_PROMOTIONS}
        children = bind.execute(
            sa.select(
                _categories.c.id,
                _categories.c.name,
                _categories.c.color,
                _categories.c.archived_at,
            ).where(
                _categories.c.user_id == user_id,
                _categories.c.kind == "income",
                _categories.c.parent_id == wrapper_id,
            )
        ).all()

        used_idx = 0
        for child in children:
            promo = promo_by_old.get(child.name)
            if promo is not None and child.archived_at is None:
                new_name, color, icon = promo
                conflict = (
                    new_name != child.name
                    and _active_cat_id(bind, user_id=user_id, name=new_name, kind="income")
                    is not None
                )
                target_name = child.name if conflict else new_name
                bind.execute(
                    _categories.update()
                    .where(_categories.c.user_id == user_id, _categories.c.id == child.id)
                    .values(
                        parent_id=None,
                        name=target_name,
                        color=child.color or color,
                        icon=icon,
                    )
                )
            else:
                next_color = child.color or _PALETTE[used_idx % len(_PALETTE)]
                used_idx += 1
                bind.execute(
                    _categories.update()
                    .where(_categories.c.user_id == user_id, _categories.c.id == child.id)
                    .values(parent_id=None, color=next_color)
                )

        # Archive the legacy "Income ->" wrapper root
        bind.execute(
            _categories.update()
            .where(_categories.c.user_id == user_id, _categories.c.id == wrapper_id)
            .values(archived_at=now, icon="tag")
        )

    # Ensure flat income roots exist and carry palette/icon/nature metadata
    for name, color, nature, icon in _INCOME_ROOTS:
        existing_id = _active_cat_id(bind, user_id=user_id, name=name, kind="income")
        if existing_id is None:
            if name in _NEW_INCOME_ROOT_NAMES or name in {
                new for _, new, _, _ in _INCOME_PROMOTIONS
            }:
                bind.execute(
                    _categories.insert().values(
                        user_id=user_id,
                        name=name,
                        kind="income",
                        is_seeded=True,
                        color=color,
                        nature=nature,
                        icon=icon,
                        parent_id=None,
                    )
                )
        else:
            bind.execute(
                _categories.update()
                .where(
                    _categories.c.user_id == user_id,
                    _categories.c.id == existing_id,
                    _categories.c.parent_id.is_(None),
                )
                .values(
                    color=sa.func.coalesce(_categories.c.color, color),
                    nature=nature,
                    icon=icon,
                )
            )


def _upgrade_merchant_seeds(bind: sa.Connection, *, user_id: object) -> None:
    # 1. Move remapped unpinned seed rows to their new category
    for canonical, old_cat_name, new_cat_name in _REMAPPED_SEED_MERCHANTS:
        old_id = _active_cat_id(bind, user_id=user_id, name=old_cat_name, kind="spend")
        new_id = _active_cat_id(bind, user_id=user_id, name=new_cat_name, kind="spend")
        if old_id is None or new_id is None:
            continue
        seed_row = bind.execute(
            sa.select(_merchant_tag_map.c.id).where(
                _merchant_tag_map.c.user_id == user_id,
                _merchant_tag_map.c.merchant_normalized == canonical,
                _merchant_tag_map.c.category_id == old_id,
                _merchant_tag_map.c.hit_count == 0,
                _merchant_tag_map.c.pinned.is_(False),
            )
        ).first()
        if seed_row is None:
            continue
        already_new = bind.scalar(
            sa.select(_merchant_tag_map.c.id).where(
                _merchant_tag_map.c.user_id == user_id,
                _merchant_tag_map.c.merchant_normalized == canonical,
                _merchant_tag_map.c.category_id == new_id,
            )
        )
        if already_new is not None:
            bind.execute(
                _merchant_tag_map.delete().where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == seed_row.id,
                )
            )
        else:
            bind.execute(
                _merchant_tag_map.update()
                .where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == seed_row.id,
                )
                .values(category_id=new_id)
            )

    # 2. Insert the 12 new Indian merchant seeds cleanly if non-conflicting
    needed_names = {cat_name for _, _, cat_name in _NEW_SEED_MERCHANTS}
    cat_ids = {
        row.name: row.id
        for row in bind.execute(
            sa.select(_categories.c.name, _categories.c.id).where(
                _categories.c.user_id == user_id,
                _categories.c.kind == "spend",
                _categories.c.archived_at.is_(None),
                _categories.c.name.in_(needed_names),
            )
        ).all()
    }
    existing_patterns = set(
        bind.execute(
            sa.select(_merchant_alias.c.pattern).where(_merchant_alias.c.user_id == user_id)
        )
        .scalars()
        .all()
    )
    existing_map_keys = {
        (r.merchant_normalized, r.category_id)
        for r in bind.execute(
            sa.select(
                _merchant_tag_map.c.merchant_normalized, _merchant_tag_map.c.category_id
            ).where(_merchant_tag_map.c.user_id == user_id)
        ).all()
    }
    for pattern, canonical, cat_name in _NEW_SEED_MERCHANTS:
        cid = cat_ids.get(cat_name)
        if cid is None:
            continue
        if pattern not in existing_patterns:
            bind.execute(
                _merchant_alias.insert().values(
                    user_id=user_id,
                    pattern=pattern,
                    canonical=canonical,
                    is_seeded=True,
                )
            )
            existing_patterns.add(pattern)
        map_key = (canonical, cid)
        if map_key not in existing_map_keys:
            bind.execute(
                _merchant_tag_map.insert().values(
                    user_id=user_id,
                    merchant_normalized=canonical,
                    category_id=cid,
                    hit_count=0,
                    pinned=False,
                )
            )
            existing_map_keys.add(map_key)


def upgrade() -> None:
    _drop_partial_index()
    with op.batch_alter_table("categories") as batch_op:
        batch_op.add_column(sa.Column("nature", _NATURE_TYPE, nullable=True))
        batch_op.create_check_constraint("category_nature", _NATURE_ENUM)
        batch_op.add_column(sa.Column("icon", sa.String(length=32), nullable=True))
    _create_partial_index()

    bind = op.get_bind()
    now = _now()
    for user_id in bind.execute(sa.select(_users.c.id)).scalars().all():
        _retire_system_investment_transfer(bind, user_id=user_id, now=now)
        _upgrade_spend_taxonomy(bind, user_id=user_id)
        _upgrade_income_taxonomy(bind, user_id=user_id, now=now)
        _upgrade_merchant_seeds(bind, user_id=user_id)

    _drop_partial_index()
    with op.batch_alter_table("categories") as batch_op:
        batch_op.create_check_constraint("spend_root_nature", _SPEND_ROOT_NATURE)
        batch_op.create_check_constraint("income_nature", _INCOME_NATURE)
    _create_partial_index()


def _downgrade_user(bind: sa.Connection, *, user_id: object, now: datetime) -> None:
    # 1. Remove 0055 newly seeded merchant rows
    new_patterns = [p for p, _, _ in _NEW_SEED_MERCHANTS]
    bind.execute(
        _merchant_alias.delete().where(
            _merchant_alias.c.user_id == user_id,
            _merchant_alias.c.pattern.in_(new_patterns),
            _merchant_alias.c.is_seeded.is_(True),
        )
    )
    for _, canonical, cat_name in _NEW_SEED_MERCHANTS:
        cid = _active_cat_id(bind, user_id=user_id, name=cat_name, kind="spend")
        if cid is not None:
            bind.execute(
                _merchant_tag_map.delete().where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.merchant_normalized == canonical,
                    _merchant_tag_map.c.category_id == cid,
                    _merchant_tag_map.c.hit_count == 0,
                    _merchant_tag_map.c.pinned.is_(False),
                )
            )

    # 2. Reverse remapped seed merchants back to their old 0049 categories
    for canonical, old_cat_name, new_cat_name in _REMAPPED_SEED_MERCHANTS:
        old_id = _active_cat_id(bind, user_id=user_id, name=old_cat_name, kind="spend")
        new_id = _active_cat_id(bind, user_id=user_id, name=new_cat_name, kind="spend")
        if old_id is None or new_id is None:
            continue
        seed_row = bind.execute(
            sa.select(_merchant_tag_map.c.id).where(
                _merchant_tag_map.c.user_id == user_id,
                _merchant_tag_map.c.merchant_normalized == canonical,
                _merchant_tag_map.c.category_id == new_id,
                _merchant_tag_map.c.hit_count == 0,
                _merchant_tag_map.c.pinned.is_(False),
            )
        ).first()
        if seed_row is None:
            continue
        already_old = bind.scalar(
            sa.select(_merchant_tag_map.c.id).where(
                _merchant_tag_map.c.user_id == user_id,
                _merchant_tag_map.c.merchant_normalized == canonical,
                _merchant_tag_map.c.category_id == old_id,
            )
        )
        if already_old is not None:
            bind.execute(
                _merchant_tag_map.delete().where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == seed_row.id,
                )
            )
        else:
            bind.execute(
                _merchant_tag_map.update()
                .where(
                    _merchant_tag_map.c.user_id == user_id,
                    _merchant_tag_map.c.id == seed_row.id,
                )
                .values(category_id=old_id)
            )

    # 3. Remove new seeded subcategories then new seeded roots (delete unreferenced, archive else)
    new_sub_names = [sub for _, sub, _ in _SPEND_NEW_SUBS]
    for row in bind.execute(
        sa.select(_categories.c.id).where(
            _categories.c.user_id == user_id,
            _categories.c.kind == "spend",
            _categories.c.parent_id.is_not(None),
            _categories.c.name.in_(new_sub_names),
            _categories.c.is_seeded.is_(True),
        )
    ).all():
        if not _is_category_referenced(bind, user_id, row.id):
            bind.execute(
                _categories.delete().where(
                    _categories.c.user_id == user_id, _categories.c.id == row.id
                )
            )
        else:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == row.id)
                .values(archived_at=now)
            )

    for kind, names in (
        ("spend", _NEW_SPEND_ROOT_NAMES),
        ("income", _NEW_INCOME_ROOT_NAMES),
    ):
        for row in bind.execute(
            sa.select(_categories.c.id).where(
                _categories.c.user_id == user_id,
                _categories.c.kind == kind,
                _categories.c.parent_id.is_(None),
                _categories.c.name.in_(names),
                _categories.c.is_seeded.is_(True),
            )
        ).all():
            if not _is_category_referenced(bind, user_id, row.id):
                bind.execute(
                    _categories.delete().where(
                        _categories.c.user_id == user_id, _categories.c.id == row.id
                    )
                )
            else:
                bind.execute(
                    _categories.update()
                    .where(_categories.c.user_id == user_id, _categories.c.id == row.id)
                    .values(archived_at=now)
                )

    # 4. Restore Income wrapper and nest promoted seeded income categories back under it
    if _active_cat_id(bind, user_id=user_id, name="Income", kind="income") is None:
        archived_income = bind.execute(
            sa.select(_categories.c.id)
            .where(
                _categories.c.user_id == user_id,
                _categories.c.name == "Income",
                _categories.c.kind == "income",
                _categories.c.parent_id.is_(None),
                _categories.c.is_seeded.is_(True),
                _categories.c.archived_at.is_not(None),
            )
            .order_by(_categories.c.archived_at.desc(), _categories.c.id.desc())
        ).first()
        if archived_income is not None:
            bind.execute(
                _categories.update()
                .where(
                    _categories.c.user_id == user_id,
                    _categories.c.id == archived_income.id,
                )
                .values(archived_at=None)
            )
            wrapper_id = archived_income.id
            for old_name, new_name, promo_color, _ in _INCOME_PROMOTIONS:
                cid = _active_cat_id(
                    bind, user_id=user_id, name=new_name, kind="income", root_only=True
                )
                if cid is None:
                    continue
                if old_name != new_name and _active_cat_id(
                    bind, user_id=user_id, name=old_name, kind="income"
                ):
                    continue
                has_children = (
                    bind.scalar(
                        sa.select(_categories.c.id)
                        .where(_categories.c.user_id == user_id, _categories.c.parent_id == cid)
                        .limit(1)
                    )
                    is not None
                )
                if has_children:
                    continue
                bind.execute(
                    _categories.update()
                    .where(_categories.c.user_id == user_id, _categories.c.id == cid)
                    .values(
                        parent_id=wrapper_id,
                        name=old_name,
                        color=sa.case(
                            (_categories.c.color == promo_color, None),
                            else_=_categories.c.color,
                        ),
                    )
                )

    # 5. Reverse spend subcategory and root renames
    for old_name, new_name in _SPEND_SUB_RENAMES:
        if _active_cat_id(bind, user_id=user_id, name=old_name, kind="spend") is not None:
            continue
        cid = _active_cat_id(bind, user_id=user_id, name=new_name, kind="spend")
        if cid is not None:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == cid)
                .values(name=old_name)
            )
    for old_name, new_name in _SPEND_ROOT_RENAMES:
        if _active_cat_id(bind, user_id=user_id, name=old_name, kind="spend") is not None:
            continue
        cid = _active_cat_id(bind, user_id=user_id, name=new_name, kind="spend")
        if cid is not None:
            bind.execute(
                _categories.update()
                .where(_categories.c.user_id == user_id, _categories.c.id == cid)
                .values(name=old_name)
            )

    # 6. Restore system:investment_transfer if it was archived in 0055
    if (
        _active_cat_id(bind, user_id=user_id, name="system:investment_transfer", kind="spend")
        is None
    ):
        archived_sys = bind.execute(
            sa.select(_categories.c.id)
            .where(
                _categories.c.user_id == user_id,
                _categories.c.name == "system:investment_transfer",
                _categories.c.kind == "spend",
                _categories.c.is_seeded.is_(True),
                _categories.c.archived_at.is_not(None),
            )
            .order_by(_categories.c.archived_at.desc(), _categories.c.id.desc())
        ).first()
        if archived_sys is not None:
            bind.execute(
                _categories.update()
                .where(
                    _categories.c.user_id == user_id,
                    _categories.c.id == archived_sys.id,
                )
                .values(archived_at=None, color="#64748b")
            )


def downgrade() -> None:
    _drop_partial_index()
    with op.batch_alter_table("categories") as batch_op:
        batch_op.drop_constraint("income_nature", type_="check")
        batch_op.drop_constraint("spend_root_nature", type_="check")
    _create_partial_index()

    bind = op.get_bind()
    now = _now()
    for user_id in bind.execute(sa.select(_users.c.id)).scalars().all():
        _downgrade_user(bind, user_id=user_id, now=now)

    _drop_partial_index()
    with op.batch_alter_table("categories") as batch_op:
        batch_op.drop_constraint("category_nature", type_="check")
        batch_op.drop_column("nature")
        batch_op.drop_column("icon")
    _create_partial_index()
