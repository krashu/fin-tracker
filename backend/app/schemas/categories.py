"""Category request/response schemas (PRD §F5).

``CategoryCreate`` / ``CategoryUpdate`` use ``extra="forbid"`` so typos
surface as 422 instead of silent no-ops. ``name`` is stripped and bounded
to match ``Category.name`` (``String(64)``); SQLite does not enforce
VARCHAR length, so the Pydantic gate is the only one until v2 Postgres.

``CategoryRead`` exposes ``is_seeded`` (for telemetry/tests), ``kind`` so
pickers can show only spend or only income categories, ``archived_at`` so
clients can filter without re-querying, and optional roll-up statistics when
``include_stats=true``. ``user_id`` is intentionally omitted to keep the wire
shape narrow (and to keep the single-user → multi-user v2 boundary clean).

``role`` is the one fact about a category the backend owns and the frontend must
not re-derive by matching names: the kind's fallback "Other", the spend-kind
Cashback (and its children), or Investments & Savings (and its children). It is
**required** on both read schemas, so an ORM row cannot be validated into one
directly; every route builds them through ``app.api.v1.categories``'s ``_reads``
(computed by :func:`app.services.category_service.category_roles`).

``display_color`` (the category's own colour, else its parent's; ADR-0012 rule 7),
``effective_nature`` (inherited 1-hop when ``nature`` is ``None``), and
``display_icon`` (own icon, else parent's, else ``"tag"``) are also computed
server-side and never re-derived on the client; all three are required on both
read schemas and built in ``_reads``.

``kind`` (spend|income) is set at create and **immutable** thereafter —
see ``CategoryUpdate``.
"""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import CategoryKindStr, CategoryNatureStr
from app.schemas._common import reject_null_name
from app.services.category_icons import CATEGORY_ICON_SET
from app.services.category_service import CategoryRoleStr

# A category's color is an arbitrary ``#rrggbb`` hex (the frontend offers a
# curated palette plus a custom picker). Stored lowercase in the ``String(16)``
# column; NULL is legal only on a subcategory (it inherits its parent's hue); a root
# always carries one (ADR-0012 rule 7). The 3-digit (#rgb) and
# 8-digit (#rrggbbaa) forms are intentionally rejected — one canonical shape.
_HEX_COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")


def _normalize_color(value: str | None) -> str | None:
    """Lower-case + validate a ``#rrggbb`` hex.

    Pass ``None`` (inherit, or let the server assign on a root) through.
    """
    if value is None:
        return None
    normalized = value.strip().lower()
    if not _HEX_COLOR_RE.match(normalized):
        raise ValueError("color must be a hex string like #4f46e5")
    return normalized


def _strip_name(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("name must not be blank")
    return stripped


def _normalize_icon(value: str | None) -> str | None:
    """Lower-case + validate a curated category icon slug (or pass ``None`` to inherit/fallback)."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        raise ValueError("icon must not be blank")
    if normalized not in CATEGORY_ICON_SET:
        raise ValueError(f"unknown category icon slug: {normalized}")
    return normalized


class CategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    # Defaults to spend so the existing {name}-only POST stays valid until the
    # frontend sends kind. Literal-bound → an invalid kind 422s.
    kind: CategoryKindStr = "spend"
    # Optional hex color. Omitted on a root: the server assigns the least-used palette slot
    # of its kind; null on a root is a 422. Null or omitted on a subcategory inherits.
    color: str | None = None
    # Optional parent category ID (must be a top-level category with parent_id IS NULL).
    parent_id: int | None = None
    # Classification nature: spend roots default to "variable" when omitted
    # (null on spend root -> 422); income allows only null (earned) or "excluded";
    # subcategories with null inherit 1-hop.
    nature: CategoryNatureStr | None = None
    # Curated icon slug from CATEGORY_ICON_SLUGS; null or omitted inherits or falls back to "tag".
    icon: str | None = None

    @field_validator("name", mode="after")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _strip_name(v)

    @field_validator("color", mode="after")
    @classmethod
    def _color(cls, v: str | None) -> str | None:
        return _normalize_color(v)

    @field_validator("icon", mode="after")
    @classmethod
    def _icon(cls, v: str | None) -> str | None:
        return _normalize_icon(v)


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    kind: CategoryKindStr
    is_seeded: bool
    archived_at: datetime | None
    color: str | None
    display_color: str
    parent_id: int | None = None
    role: CategoryRoleStr | None
    nature: CategoryNatureStr | None
    effective_nature: CategoryNatureStr | None
    icon: str | None
    display_icon: str
    txn_count: int | None = None
    direct_txn_count: int | None = None
    trailing_12m_avg_paise: int | None = None
    trailing_3m_avg_paise: int | None = None
    rule_count: int | None = None
    direct_rule_count: int | None = None


class CategoryTreeRead(BaseModel):
    """Hierarchical category schema for nested UI dropdowns and tree views."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    kind: CategoryKindStr
    is_seeded: bool
    archived_at: datetime | None
    color: str | None
    display_color: str
    parent_id: int | None = None
    role: CategoryRoleStr | None
    nature: CategoryNatureStr | None
    effective_nature: CategoryNatureStr | None
    icon: str | None
    display_icon: str
    txn_count: int | None = None
    direct_txn_count: int | None = None
    trailing_12m_avg_paise: int | None = None
    trailing_3m_avg_paise: int | None = None
    rule_count: int | None = None
    direct_rule_count: int | None = None
    subcategories: list[CategoryRead] = Field(default_factory=list)


class CategoryUpdate(BaseModel):
    """Partial-update body for ``PATCH /categories/{id}``.

    ``name`` is *omittable* (empty-body PATCH is a no-op, mirroring
    ``TransactionUpdate``) but **not nullable**: the underlying
    ``Category.name`` column is NOT NULL, so an explicit ``null`` is
    rejected with 422 ``"name cannot be cleared"``. The validator
    distinguishes "omitted" (field not in ``model_fields_set``) from
    "explicit null" — Pydantic's ``min_length=1`` does NOT reject
    ``None`` because the type is ``str | None``. Without this guard the
    route would setattr ``name=None`` and crash with a 500 on the NOT
    NULL constraint.

    Seeded categories ARE renameable; ``is_seeded`` records origin, not
    the current name. The one exception is each kind's fallback "Other",
    which the router refuses to rename or reparent (ADR-0012 rule 8).

    ``kind`` is deliberately **not** a field here — it is immutable after
    create. Flipping a category's scope would orphan every transaction
    already tagged under the old scope (a spend row left pointing at an
    income category, breaking the spend/income invariant and the
    dashboard signed-sums). ``extra="forbid"`` already 422s an attempt to
    PATCH ``kind``.

    ``parent_id`` IS mutable — a reparent (present, non-null value) or a
    promotion to root (explicit ``null``), both validated in
    ``app/api/v1/categories.py`` against the depth-2 cap and the
    kind-match rule (:doc:`/docs/adr/0012-category-hierarchy`). Rename is
    not the only mutation this schema allows.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=64)
    # Unlike ``name``, ``color`` IS nullable: an explicit ``null`` reverts a subcategory
    # to inheriting its parent's hue; on a root, or with a promotion, it is a 422.
    # Omitted (not in model_fields_set) is a no-op via exclude_unset in the route.
    color: str | None = None
    # Optional parent category ID (can be set to null to promote to root).
    parent_id: int | None = None
    nature: CategoryNatureStr | None = None
    icon: str | None = None

    @field_validator("name", mode="after")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return _strip_name(reject_null_name(v))

    @field_validator("color", mode="after")
    @classmethod
    def _color(cls, v: str | None) -> str | None:
        # Explicit null is allowed here (a subcategory inherits again), unlike name.
        return _normalize_color(v)

    @field_validator("icon", mode="after")
    @classmethod
    def _icon(cls, v: str | None) -> str | None:
        return _normalize_icon(v)


class CategoryPaletteRead(BaseModel):
    """``GET /categories/palette``: the colours the app hands out, in slot order."""

    colors: list[str]


class CategoryMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_category_id: int = Field(gt=0)
    merge_children: bool = False


class CategoryMergeRead(BaseModel):
    source_category_id: int
    target_category_id: int
    archived_category_ids: list[int]
    reparented_child_ids: list[int]
    moved_transaction_count: int
    moved_pre_link_count: int
    merged_rule_count: int
