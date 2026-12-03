"""Category routes (PRD §F5).

Two-level hierarchy per :doc:`/docs/adr/0012-category-hierarchy`: ``parent_id``
is a nullable self-FK, depth capped at 2 and enforced here (the schema layer
carries no parent validation).

* ``GET /api/v1/categories`` — list active (non-archived) categories
  scoped to the current user, ordered by name ASC. ``?kind=`` filters to
  spend or income. ``?tree=true`` nests subcategories under their parent
  (:class:`app.schemas.CategoryTreeRead`); a child whose parent is absent
  from the result set (archived, or filtered out by ``kind``) is promoted
  to root rather than dropped.
* ``GET /api/v1/categories/palette`` — the palette colours in slot order
  (:class:`app.schemas.CategoryPaletteRead`); the frontend offers exactly these.
* ``POST /api/v1/categories`` — create user category, optionally under
  ``parent_id``. 409 on duplicate active name (the partial unique index
  ``uq_categories_active_user_name`` carves out archived rows so
  soft-delete + recreate is fine). A parent must exist, be a root itself
  (depth cap), and share ``kind`` — else 422.
* ``PATCH /api/v1/categories/{id}`` — rename, recolor, and/or reparent.
  Seeded rows ARE renameable; ``is_seeded`` records origin, not identity.
  ``parent_id`` may be set (with the same root/depth/kind checks as
  create), or set to ``null`` to promote a subcategory to root — that
  promotion is a plain PATCH, never a delete (see
  :attr:`app.models.Category.subcategories`). A category with active
  children cannot itself be given a parent. Empty body is a no-op (mirrors
  ``PATCH /transactions``). 409 on rename collision. Each kind's fallback
  "Other" can be recoloured but never renamed or given a parent — 422
  (ADR-0012 rule 8). A root always has a color: omit it on create and the server
  assigns the least-used palette slot of its kind; null on a root (create, PATCH,
  promotion) is a 422; a promotion of a colourless subcategory assigns one
  (ADR-0012 rule 7).
* ``DELETE /api/v1/categories/{id}`` — soft-delete (sets ``archived_at``).
  422 on a kind's fallback "Other", which always stays active (ADR-0012
  rule 8). Archiving a parent cascades to **all** its active children in the
  same request with one shared stamp (one hop, forward only — archiving a
  child never touches the parent). ``?reassign_to=<id>`` also moves every
  **board** row on the archived categories (parent and cascaded children) to a
  live, same-kind target outside that set, in the same commit, teaching once
  per canonical merchant (ADR-0012 rule 10 / ADR-0004 rule 4); an invalid
  target is a 422 before anything is written. Pending (staged) rows are left
  alone — the import commit defaults them to "Other". Archive is one-way: no endpoint clears
  ``archived_at``. ``merchant_tag_map`` rows are **kept**: F3 auto-tag never
  resurrects an archived bucket because both ``prefetch_tag_map`` and
  ``GET /rules`` filter ``Category.archived_at IS NULL`` (that filter is the
  load-bearing guard, not defence-in-depth). Idempotent: re-DELETE returns
  404 because the archived row is filtered out of the loader query.

Cross-dialect 409 detection mirrors :mod:`app.api.v1.accounts`.

``kind`` (spend|income) is set on create and immutable (``CategoryUpdate``
has no ``kind`` field). Kind-matching between a transaction's
``category_id`` and its ``transaction_type`` IS enforced at the API for
every category-assignment path — POST/PATCH ``/transactions`` and
``POST /rules/categories`` all pass a ``kind`` to
:func:`app.services.category_service.validate_category_ids` (spend/
transfer → ``spend``, income → ``income``, via ``kind_for_type``). The
durable ``merchant_tag_map`` rule made UI-only enforcement insufficient (a
pinned income category would re-pollute every future spend import), so the
invariant is now DB-query enforced, not just UI-enforced.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import and_, case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import CurrentUserId, SessionDep
from app.core import clock
from app.core.db_errors import is_unique_violation
from app.core.fiscal_year import trailing_month_window
from app.models import Category, CategoryKindStr, CategoryNatureStr, MerchantTagMap, Transaction
from app.schemas import (
    CategoryCreate,
    CategoryMergeRead,
    CategoryMergeRequest,
    CategoryPaletteRead,
    CategoryRead,
    CategoryTreeRead,
    CategoryUpdate,
)
from app.services.bulk_categorise import bulk_categorise
from app.services.category_colors import (
    CATEGORY_PALETTE,
    active_root_colors,
    category_colors_for_rows,
    next_root_color,
)
from app.services.category_service import (
    category_icons,
    category_natures,
    category_role,
    category_roles,
    is_fallback_category,
    is_system_category,
    load_user_categories,
    round_paise_div,
    validate_category_ids,
)
from app.services.merchant_alias import load_alias_resolver
from app.services.transaction_queries import confirmed_only

router = APIRouter(prefix="/categories", tags=["categories"])


def _is_name_dup(e: IntegrityError) -> bool:
    """Delegates the dialect-aware matching to
    :func:`app.core.db_errors.is_unique_violation`."""
    return is_unique_violation(
        e.orig,
        index_name="uq_categories_active_user_name",
        columns=["categories.user_id", "categories.name"],
    )


@dataclass(frozen=True, slots=True)
class _CategoryStats:
    txn_count: int
    direct_txn_count: int
    trailing_12m_avg_paise: int
    trailing_3m_avg_paise: int
    rule_count: int
    direct_rule_count: int


def _compute_category_stats(
    session: Session,
    *,
    user_id: UUID,
    user_rows: Sequence[Category] | None = None,
) -> dict[int, _CategoryStats]:
    """Single-pass GROUP BY stats rolled up 1-hop into parents (archived children included)."""
    start_12m, end_window = trailing_month_window(clock.today(), 12)
    start_3m, _ = trailing_month_window(clock.today(), 3)

    txn_rows = session.execute(
        confirmed_only(
            select(
                Transaction.category_id,
                func.count(Transaction.id),
                func.sum(
                    case(
                        (
                            and_(Transaction.date >= start_12m, Transaction.date <= end_window),
                            Transaction.amount_paise,
                        ),
                        else_=0,
                    )
                ),
                func.sum(
                    case(
                        (
                            and_(Transaction.date >= start_3m, Transaction.date <= end_window),
                            Transaction.amount_paise,
                        ),
                        else_=0,
                    )
                ),
            ).where(
                Transaction.user_id == user_id,
                Transaction.category_id.is_not(None),
                Transaction.transaction_type.in_(("spend", "income")),
            )
        ).group_by(Transaction.category_id)
    ).all()

    direct_txn: dict[int, int] = {}
    direct_12m: dict[int, int] = {}
    direct_3m: dict[int, int] = {}
    for cid, cnt, sum_12m, sum_3m in txn_rows:
        if cid is not None:
            direct_txn[int(cid)] = int(cnt)
            direct_12m[int(cid)] = int(sum_12m or 0)
            direct_3m[int(cid)] = int(sum_3m or 0)

    rule_rows = session.execute(
        select(MerchantTagMap.category_id, func.count(MerchantTagMap.id))
        .where(MerchantTagMap.user_id == user_id)
        .group_by(MerchantTagMap.category_id)
    ).all()
    direct_rules: dict[int, int] = {int(cid): int(cnt) for cid, cnt in rule_rows}

    cat_rows = (
        list(user_rows) if user_rows is not None else load_user_categories(session, user_id=user_id)
    )
    children_by_parent: dict[int, list[int]] = defaultdict(list)
    for r in cat_rows:
        if r.parent_id is not None:
            children_by_parent[int(r.parent_id)].append(int(r.id))

    stats: dict[int, _CategoryStats] = {}
    for r in cat_rows:
        cid = int(r.id)
        c_txn = direct_txn.get(cid, 0)
        c_12m = direct_12m.get(cid, 0)
        c_3m = direct_3m.get(cid, 0)
        c_rules = direct_rules.get(cid, 0)
        descendants = children_by_parent.get(cid, []) if r.parent_id is None else []
        total_txn = c_txn + sum(direct_txn.get(ch, 0) for ch in descendants)
        total_12m = c_12m + sum(direct_12m.get(ch, 0) for ch in descendants)
        total_3m = c_3m + sum(direct_3m.get(ch, 0) for ch in descendants)
        total_rules = c_rules + sum(direct_rules.get(ch, 0) for ch in descendants)
        # Positive spend avg represents outflow paise/month (-sum); income keeps +sum.
        signed_12m = -total_12m if r.kind == "spend" else total_12m
        signed_3m = -total_3m if r.kind == "spend" else total_3m
        stats[cid] = _CategoryStats(
            txn_count=total_txn,
            direct_txn_count=c_txn,
            trailing_12m_avg_paise=round_paise_div(signed_12m, 12),
            trailing_3m_avg_paise=round_paise_div(signed_3m, 3),
            rule_count=total_rules,
            direct_rule_count=c_rules,
        )
    return stats


def _reads(
    session: Session,
    categories: Sequence[Category],
    user_id: UUID,
    *,
    include_stats: bool = False,
) -> list[CategoryRead]:
    """Build the read schema for ``categories`` with server-resolved metadata.

    ``role``, ``display_color``, ``effective_nature``, and ``display_icon`` are
    all required on ``CategoryRead``, so this is the only way a response gets built.
    """
    if not categories:
        return []
    user_rows = load_user_categories(session, user_id=user_id)
    roles = category_roles(session, categories=categories, user_id=user_id, rows=user_rows)
    colors = category_colors_for_rows(user_rows)
    natures = category_natures(session, user_id=user_id, rows=user_rows)
    icons = category_icons(session, user_id=user_id, rows=user_rows)
    stats = (
        _compute_category_stats(session, user_id=user_id, user_rows=user_rows)
        if include_stats
        else None
    )
    out: list[CategoryRead] = []
    for c in categories:
        st = stats.get(c.id) if stats is not None else None
        out.append(
            CategoryRead(
                id=c.id,
                name=c.name,
                kind=c.kind,
                is_seeded=c.is_seeded,
                archived_at=c.archived_at,
                color=c.color,
                display_color=colors[c.id].display,
                parent_id=c.parent_id,
                role=roles[c.id],
                nature=c.nature,
                effective_nature=natures[c.id],
                icon=c.icon,
                display_icon=icons[c.id],
                txn_count=st.txn_count if st is not None else None,
                direct_txn_count=st.direct_txn_count if st is not None else None,
                trailing_12m_avg_paise=st.trailing_12m_avg_paise if st is not None else None,
                trailing_3m_avg_paise=st.trailing_3m_avg_paise if st is not None else None,
                rule_count=st.rule_count if st is not None else None,
                direct_rule_count=st.direct_rule_count if st is not None else None,
            )
        )
    return out


@router.get("", response_model=None)
def list_categories(
    session: SessionDep,
    user_id: CurrentUserId,
    kind: CategoryKindStr | None = None,
    tree: bool = False,
    include_stats: bool = False,
) -> list[CategoryTreeRead] | list[CategoryRead]:
    stmt = select(Category).where(Category.user_id == user_id, Category.archived_at.is_(None))
    if kind is not None:
        stmt = stmt.where(Category.kind == kind)
    stmt = stmt.order_by(Category.name.asc())
    categories = list(session.scalars(stmt))

    reads = {r.id: r for r in _reads(session, categories, user_id, include_stats=include_stats)}
    if not tree:
        return [reads[c.id] for c in categories]

    # Tree view: nest subcategories under parents. A child whose parent is
    # missing from THIS result set (the parent is archived, or was filtered
    # out by `kind` — both parent and child always share kind, so in
    # practice this is "parent archived", e.g. via backup restore) is
    # promoted to root rather than dropped — ADR-0012 forbids a tree
    # endpoint from silently losing a row. The frontend tree builder
    # (`lib/categories.ts` `buildCategoryTree`) does the same; the two must
    # agree.
    all_ids = {c.id for c in categories}
    parents: list[CategoryTreeRead] = []
    children_by_parent: dict[int, list[CategoryRead]] = {}
    for c in categories:
        if c.parent_id is not None and c.parent_id in all_ids:
            children_by_parent.setdefault(c.parent_id, []).append(reads[c.id])
        else:
            parents.append(CategoryTreeRead(**reads[c.id].model_dump(), subcategories=[]))

    for p in parents:
        p.subcategories = children_by_parent.get(p.id, [])

    return parents


@router.get("/palette", response_model=CategoryPaletteRead)
def get_category_palette(_user_id: CurrentUserId) -> CategoryPaletteRead:
    return CategoryPaletteRead(colors=list(CATEGORY_PALETTE))


@router.post("", response_model=CategoryRead, status_code=status.HTTP_201_CREATED)
def create_category(
    payload: CategoryCreate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> CategoryRead:
    parent: Category | None = None
    if payload.parent_id is not None:
        parent = session.scalar(
            select(Category).where(
                Category.id == payload.parent_id,
                Category.user_id == user_id,
                Category.archived_at.is_(None),
            )
        )
        if parent is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="parent category not found",
            )
        if parent.parent_id is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="cannot nest category more than 2 levels deep",
            )
        if parent.kind != payload.kind:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="category kind must match parent category kind",
            )

    if payload.name.startswith("system:"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="system category names are reserved",
        )

    color = payload.color
    if payload.parent_id is None:
        if "color" in payload.model_fields_set and payload.color is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="a root category must have a color",
            )
        color = payload.color or next_root_color(
            active_root_colors(session, user_id=user_id, kind=payload.kind)
        )

    nature: CategoryNatureStr | None
    if payload.kind == "spend":
        if payload.parent_id is None:
            if "nature" in payload.model_fields_set and payload.nature is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="a spend root category must have a nature",
                )
            nature = payload.nature or "variable"
        else:
            nature = payload.nature
    else:
        if payload.nature is not None and payload.nature != "excluded":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="income categories may only be earned (null) or excluded",
            )
        nature = payload.nature

    role = category_role(
        name=payload.name,
        kind=payload.kind,
        parent_name=parent.name if parent is not None else None,
    )
    effective_nature = (
        nature if nature is not None else (parent.nature if parent is not None else None)
    )
    if role == "cashback" and effective_nature == "excluded":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cashback categories cannot be excluded",
        )

    category = Category(
        user_id=user_id,
        name=payload.name,
        kind=payload.kind,
        color=color,
        nature=nature,
        icon=payload.icon,
        parent_id=payload.parent_id,
        is_seeded=False,
    )
    session.add(category)
    try:
        session.commit()
    except IntegrityError as e:
        session.rollback()
        if _is_name_dup(e):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="category name already exists",
            ) from e
        raise
    session.refresh(category)
    return _reads(session, [category], user_id)[0]


@router.patch("/{category_id}", response_model=CategoryRead)
def update_category(
    category_id: int,
    payload: CategoryUpdate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> CategoryRead:
    category = session.scalar(
        select(Category).where(
            Category.id == category_id,
            Category.user_id == user_id,
            Category.archived_at.is_(None),
        )
    )
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="category not found",
        ) from None
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        # Empty body — no DB round-trip, no spurious updated_at bump.
        return _reads(session, [category], user_id)[0]

    # The fallback "Other" is found by name + kind and must stay a root (ADR-0012
    # rule 8), so it keeps both and its locked nature.
    if is_fallback_category(category):
        if updates.get("parent_id") is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="the fallback category cannot have a parent",
            )
        if "name" in updates and updates["name"] != category.name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="the fallback category cannot be renamed",
            )
        if "nature" in updates:
            expected_fb_nature = "variable" if category.kind == "spend" else None
            if updates["nature"] != expected_fb_nature:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="the fallback category nature cannot be changed",
                )

    if is_system_category(category):
        if updates.get("parent_id") is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="system categories cannot have a parent",
            )
        if "name" in updates and updates["name"] != category.name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="system categories cannot be renamed",
            )

    if "name" in updates and updates["name"].startswith("system:"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="system category names are reserved",
        )

    ends_as_root = (
        updates["parent_id"] is None if "parent_id" in updates else category.parent_id is None
    )
    promotes = (
        "parent_id" in updates and updates["parent_id"] is None and category.parent_id is not None
    )
    if "color" in updates and updates["color"] is None and ends_as_root:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="a root category must have a color",
        )
    if (
        category.kind == "income"
        and "nature" in updates
        and updates["nature"]
        not in (
            None,
            "excluded",
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="income categories may only be earned (null) or excluded",
        )
    if (
        category.kind == "spend"
        and ends_as_root
        and "nature" in updates
        and updates["nature"] is None
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="a spend root category must have a nature",
        )

    new_parent: Category | None = None
    if "parent_id" in updates:
        target_parent_id = updates["parent_id"]
        if target_parent_id is not None:
            if target_parent_id == category_id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="category cannot be its own parent",
                )
            has_children = session.scalar(
                select(Category.id)
                .where(
                    Category.parent_id == category_id,
                    Category.user_id == user_id,
                    Category.archived_at.is_(None),
                )
                .limit(1)
            )
            if has_children is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="category has subcategories and cannot be assigned a parent",
                )
            new_parent = session.scalar(
                select(Category).where(
                    Category.id == target_parent_id,
                    Category.user_id == user_id,
                    Category.archived_at.is_(None),
                )
            )
            if new_parent is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="parent category not found",
                )
            if new_parent.parent_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="cannot nest category more than 2 levels deep",
                )
            if new_parent.kind != category.kind:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="category kind must match parent category kind",
                )

    prev_rows: list[Category] | None = None
    if promotes:
        prev_rows = load_user_categories(session, user_id=user_id)
        if category.kind == "spend" and category.nature is None and "nature" not in updates:
            prev_natures = category_natures(session, user_id=user_id, rows=prev_rows)
            updates["nature"] = prev_natures.get(category.id) or "variable"

    resulting_parent_id = updates.get("parent_id", category.parent_id)
    parent_row = new_parent
    if parent_row is None and resulting_parent_id is not None:
        parent_row = session.scalar(
            select(Category).where(
                Category.id == resulting_parent_id,
                Category.user_id == user_id,
            )
        )
    resulting_parent_name = parent_row.name if parent_row is not None else None
    resulting_role = category_role(
        name=updates.get("name", category.name),
        kind=category.kind,
        parent_name=resulting_parent_name,
    )
    resulting_nature = updates.get("nature", category.nature)
    if resulting_nature is None and parent_row is not None:
        resulting_nature = parent_row.nature
    if resulting_role == "cashback" and resulting_nature == "excluded":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cashback categories cannot be excluded",
        )
    if (
        resulting_parent_id is None
        and category.kind == "spend"
        and (resulting_nature == "excluded" or resulting_role == "cashback")
    ):
        resulting_name = updates.get("name", category.name)
        children = session.scalars(
            select(Category).where(
                Category.parent_id == category_id,
                Category.user_id == user_id,
            )
        ).all()
        for child in children:
            child_role = category_role(
                name=child.name,
                kind=category.kind,
                parent_name=resulting_name,
            )
            if child_role == "cashback" and (child.nature or resulting_nature) == "excluded":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="cashback categories cannot be excluded",
                )

    if promotes:
        assert prev_rows is not None
        prev_icons = category_icons(session, user_id=user_id, rows=prev_rows)
        if category.color is None and updates.get("color") is None:
            updates["color"] = next_root_color(
                [
                    r.color
                    for r in prev_rows
                    if r.kind == category.kind and r.parent_id is None and r.archived_at is None
                ]
            )
        if category.icon is None and "icon" not in updates:
            updates["icon"] = prev_icons[category.id]

    if "name" in updates and updates["name"] == category.name:
        del updates["name"]

    for field, value in updates.items():
        setattr(category, field, value)
    try:
        session.commit()
    except IntegrityError as e:
        session.rollback()
        if _is_name_dup(e):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="category name already exists",
            ) from e
        raise
    session.refresh(category)
    return _reads(session, [category], user_id)[0]


@router.post("/{category_id}/merge", response_model=CategoryMergeRead)
def merge_category(
    category_id: int,
    payload: CategoryMergeRequest,
    session: SessionDep,
    user_id: CurrentUserId,
) -> CategoryMergeRead:
    source = session.scalar(
        select(Category).where(
            Category.id == category_id,
            Category.user_id == user_id,
            Category.archived_at.is_(None),
        )
    )
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="category not found",
        ) from None
    source_role = (
        category_role(name=source.name, kind=source.kind, parent_name=None)
        if source.parent_id is None
        else category_roles(session, categories=[source], user_id=user_id)[source.id]
    )
    if source_role == "fallback" or is_fallback_category(source):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="the fallback category cannot be merged",
        )
    if source_role == "cashback" or is_system_category(source):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="this category cannot be merged",
        )

    target = session.scalar(
        select(Category).where(
            Category.id == payload.target_category_id,
            Category.user_id == user_id,
            Category.archived_at.is_(None),
        )
    )
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="merge target not found or archived",
        )
    if target.id == source.id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cannot merge category into itself",
        )
    if target.kind != source.kind:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="merge target must have the same kind",
        )

    active_children = list(
        session.scalars(
            select(Category).where(
                Category.parent_id == source.id,
                Category.user_id == user_id,
                Category.archived_at.is_(None),
            )
        )
    )
    active_child_ids = [c.id for c in active_children]
    if target.id in active_child_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cannot merge category into its own subcategory",
        )

    if active_children and not payload.merge_children and target.parent_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "source category has subcategories; choose a root target to reparent them "
                "or set merge_children=true"
            ),
        )
    if active_children:
        child_roles = {
            c.id: category_role(name=c.name, kind=c.kind, parent_name=source.name)
            for c in active_children
        }
        if payload.merge_children:
            if any(child_roles[c.id] == "cashback" for c in active_children):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="cannot merge a cashback subcategory",
                )
        else:
            # Target is a root (guard above), so own nature is effective nature.
            target_effective_nature = target.nature
            for child in active_children:
                post_role = category_role(
                    name=child.name,
                    kind=child.kind,
                    parent_name=target.name,
                )
                if (
                    "cashback" in (child_roles[child.id], post_role)
                    and (child.nature or target_effective_nature) == "excluded"
                ):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="cashback categories cannot be excluded",
                    )

    merge_set = {source.id, *(active_child_ids if payload.merge_children else ())}

    # 1. Reassign confirmed + pending transactions (category_id + pre_link_category_id)
    txn_res = session.execute(
        update(Transaction)
        .where(Transaction.user_id == user_id, Transaction.category_id.in_(merge_set))
        .values(category_id=target.id)
    )
    pre_res = session.execute(
        update(Transaction)
        .where(Transaction.user_id == user_id, Transaction.pre_link_category_id.in_(merge_set))
        .values(pre_link_category_id=target.id)
    )

    # 2. Fold merchant_tag_map rules cleanly (hit_count=sum, pinned=OR, last_used=max)
    target_rules: dict[str, MerchantTagMap] = {
        r.merchant_normalized: r
        for r in session.scalars(
            select(MerchantTagMap).where(
                MerchantTagMap.user_id == user_id,
                MerchantTagMap.category_id == target.id,
            )
        )
    }
    source_rules = list(
        session.scalars(
            select(MerchantTagMap)
            .where(
                MerchantTagMap.user_id == user_id,
                MerchantTagMap.category_id.in_(merge_set),
            )
            .order_by(MerchantTagMap.id.asc())
        )
    )
    merged_rule_count = 0
    for rule in source_rules:
        merged_rule_count += 1
        existing = target_rules.get(rule.merchant_normalized)
        if existing is None:
            rule.category_id = target.id
            target_rules[rule.merchant_normalized] = rule
        else:
            existing.hit_count += rule.hit_count
            existing.pinned = bool(existing.pinned or rule.pinned)
            if rule.last_used is not None and (
                existing.last_used is None or rule.last_used > existing.last_used
            ):
                existing.last_used = rule.last_used
            session.delete(rule)

    # 3. Archive source (+ children if merge_children) or reparent children onto root target
    now = clock.naive_utcnow()
    source.archived_at = now
    archived_ids = [source.id]
    reparented_ids: list[int] = []
    for child in active_children:
        if payload.merge_children:
            child.archived_at = now
            archived_ids.append(child.id)
        else:
            child.parent_id = target.id
            reparented_ids.append(child.id)

    session.commit()
    return CategoryMergeRead(
        source_category_id=source.id,
        target_category_id=target.id,
        archived_category_ids=archived_ids,
        reparented_child_ids=reparented_ids,
        moved_transaction_count=int(getattr(txn_res, "rowcount", 0) or 0),
        moved_pre_link_count=int(getattr(pre_res, "rowcount", 0) or 0),
        merged_rule_count=merged_rule_count,
    )


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(
    category_id: int,
    session: SessionDep,
    user_id: CurrentUserId,
    reassign_to: Annotated[int | None, Query(gt=0)] = None,
) -> None:
    category = session.scalar(
        select(Category).where(
            Category.id == category_id,
            Category.user_id == user_id,
            Category.archived_at.is_(None),
        )
    )
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="category not found",
        ) from None
    if is_fallback_category(category):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="the fallback category cannot be archived",
        )
    if is_system_category(category):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="system categories cannot be archived",
        )
    # The set this request archives, computed before any stamping.
    subcategories = session.scalars(
        select(Category).where(
            Category.parent_id == category_id,
            Category.user_id == user_id,
            Category.archived_at.is_(None),
        )
    ).all()
    archived_ids = {category_id, *(sub.id for sub in subcategories)}
    if reassign_to is not None:
        if reassign_to not in validate_category_ids(
            session, category_ids=[reassign_to], user_id=user_id, kind=category.kind
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="reassign target not found, archived, or a different kind",
            )
        if reassign_to in archived_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="cannot reassign to a category being archived",
            )
    # naive_utcnow, not utcnow — this is written and later read back /
    # compared (see `archived_at IS NULL` filters app-wide); an aware value
    # would assignment-cast through the server's TimeZone on Postgres v2 and
    # come back shifted (ADR-0001 rule 5).
    now = clock.naive_utcnow()
    category.archived_at = now

    # Archiving a parent archives all its active subcategories with the same stamp,
    # no exceptions (ADR-0012 rule 9). The fallback "Other" is a root that can never
    # be given a parent, so it is never caught here.
    for sub in subcategories:
        sub.archived_at = now

    if reassign_to is not None:
        rows = session.scalars(
            confirmed_only(
                select(Transaction).where(
                    Transaction.user_id == user_id,
                    Transaction.category_id.in_(archived_ids),
                )
            )
        ).all()
        bulk_categorise(
            session,
            user_id=user_id,
            rows=rows,
            category_id=reassign_to,
            resolver=load_alias_resolver(session, user_id=user_id),
        )
        # ADR-0012 rule 10: a linked leg's saved pre-link category is rewritten like a live
        # one. category_id stays NULL on those rows, so the CHECK holds; nothing is taught.
        session.execute(
            update(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.pre_link_category_id.in_(archived_ids),
            )
            .values(pre_link_category_id=reassign_to)
        )

    session.commit()
    return None
