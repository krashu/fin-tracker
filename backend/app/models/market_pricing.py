"""Market pricing models (ADR-0021, ADR-0022, PRD §F7/§F8/§F9).

Clustered, normalized market pricing store supporting global-by-design caching,
split adjustments, and one row per price sync run.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, get_args

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow_default
from app.models.types import CompactDate

PriceErrorCategoryStr = Literal["not_found", "rate_limited", "network", "tls", "upstream"]
PriceSyncTriggerStr = Literal["boot", "slot", "manual", "nudge", "follow_up"]
PriceSyncOutcomeStr = Literal["ok", "partial", "stopped", "failed"]


class MarketInstrument(Base):
    __tablename__ = "market_instruments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # ISIN or EXCHANGE:SYMBOL, exactly as the rest of fin-tracker refers to it.
    price_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    asset_class: Mapped[str] = mapped_column(String(12), nullable=False)  # mf|equity|fx|index
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False)  # provider / host key
    provider_symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Upstream no longer serves this symbol; cached history is irreplaceable.
    upstream_dead: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow_default)
    # Consecutive not-found answers from the source; the key is dead at 3 (ADR-0022 rule 10).
    not_found_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # The session the sync has settled for this key (ADR-0022 rule 9): written after a
    # successful fetch that got that session's close or a later one, or once its deadline has
    # passed, and when the source answers not-found for it (one count per session). A network,
    # TLS, rate-limit or upstream failure leaves it alone, so it is not "the last session tried".
    last_attempt_for: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_error_category: Mapped[PriceErrorCategoryStr | None] = mapped_column(
        Enum(
            *get_args(PriceErrorCategoryStr),
            name="price_error_category",
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
        ),
        nullable=True,
    )
    # Short message of the key's latest failure, for whoever opens the database; the API never
    # shows it. The sync also logs each failure as `price_fetch_failed`.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class MarketPriceHistory(Base):
    """Raw (as-traded, unadjusted) daily closes / NAVs. Sparse: trading days only."""

    __tablename__ = "market_price_history"
    # The composite PK *is* the table: no rowid, no second copy of the key in an index.
    __table_args__ = (
        PrimaryKeyConstraint("instrument_id", "nav_date", name="pk_market_price_history"),
        {"sqlite_with_rowid": False},
    )

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("market_instruments.id", ondelete="CASCADE"), primary_key=True
    )
    nav_date: Mapped[date] = mapped_column(CompactDate, primary_key=True)
    nav_micros: Mapped[int] = mapped_column(BigInteger, nullable=False)  # 10^-4 currency units


class MarketCorporateAction(Base):
    __tablename__ = "market_corporate_actions"
    __table_args__ = (
        UniqueConstraint("instrument_id", "action_date", "kind", name="uq_market_corp_action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("market_instruments.id", ondelete="CASCADE"), nullable=False
    )
    action_date: Mapped[date] = mapped_column(Date, nullable=False)  # ex-date
    kind: Mapped[str] = mapped_column(
        String(12), nullable=False, default="split", server_default="split"
    )
    # A 10-for-1 split is numerator=10, denominator=1. Yahoo occasionally sends
    # fractional components, hence floats.
    numerator: Mapped[float] = mapped_column(Float, nullable=False)
    denominator: Mapped[float] = mapped_column(Float, nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False)


class PriceSyncRun(Base):
    """One row per price sync run (ADR-0022). Instants are naive UTC at sub-day precision
    (rule 22). ``finished_at`` NULL means the run is still going or was killed."""

    __tablename__ = "price_sync_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trigger: Mapped[PriceSyncTriggerStr] = mapped_column(
        Enum(
            *get_args(PriceSyncTriggerStr),
            name="price_sync_trigger",
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
        ),
        nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[PriceSyncOutcomeStr | None] = mapped_column(
        Enum(
            *get_args(PriceSyncOutcomeStr),
            name="price_sync_outcome",
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
        ),
        nullable=True,
    )
    keys_due: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    keys_fetched: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    rows_written: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Sorted, comma-joined PriceErrorCategoryStr values the run hit; empty means none.
    error_categories: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
