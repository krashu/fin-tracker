"""Curated stroke icon slugs for categories (plan §3, UI-only in Phase A)."""

from __future__ import annotations

DEFAULT_CATEGORY_ICON = "tag"

CATEGORY_ICON_SLUGS: tuple[str, ...] = (
    "utensils",
    "coffee",
    "shopping-bag",
    "home",
    "zap",
    "car",
    "plane",
    "heart-pulse",
    "dumbbell",
    "play",
    "sparkles",
    "gift",
    "book-open",
    "shield",
    "landmark",
    "trending-up",
    "percent",
    "briefcase",
    "laptop",
    "receipt",
    "banknote",
    "coins",
    "wallet",
    "credit-card",
    "smartphone",
    "repeat",
    "users",
    "tag",
)

CATEGORY_ICON_SET: frozenset[str] = frozenset(CATEGORY_ICON_SLUGS)


def is_valid_category_icon(icon: str) -> bool:
    """Return True if *icon* is one of the curated category icon slugs."""
    return icon in CATEGORY_ICON_SET
