"""Baseline: build the whole schema and its seed rows in one step.

Replaces the old 0001-0060 chain, squashed in December 2026 with no upgrade path from it (see
the ADR-0001 History). Generated from ``app.models``, then checked by hand for ADR-0001:

- money and scaled-decimal columns are ``BigInteger``; enums are ``native_enum=False`` with a
  CHECK, named by the convention because ``env.py`` hands ``Base.metadata`` to the context;
- every partial index carries both ``sqlite_where`` and ``postgresql_where``;
- boolean server defaults are ``sa.false()`` / ``sa.true()``, never ``'0'`` / ``'1'``, which
  Postgres rejects for a BOOLEAN column;
- ``market_price_history.nav_date`` is an integer day number on SQLite and a DATE elsewhere
  (``CompactDate``), and the table is WITHOUT ROWID on SQLite.

Not yet run on a real Postgres. The five same-user self-referencing FKs (``accounts``,
``categories``, ``transactions`` twice, ``investment_transactions``) target a ``uq_*_id_user``
index built after their table. Postgres checks that target when the FK is created, so there they
are added after the index (``_SAME_USER_SELF_FKS``); SQLite doesn't, and keeps them inline so its
DDL is unchanged. ``tests/test_baseline_postgres_ddl.py`` replays the Postgres DDL and fails if
any FK comes before the table or unique key it targets.

Seed rows: the v1 user (which is also the demo account), its default categories and merchant
dictionary, and the benchmark catalog. The categories and dictionary are frozen copies of
``app/services/provisioning.py``. ``tests/test_migration_parity.py`` fails if the two drift, and
the fix is a new migration that brings existing users along, not an edit here.

Migrations import nothing from ``app`` (ruff TID251 in ``ruff.toml``).
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001_baseline"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The v1 user. It must equal ``Settings.v1_user_id``: app/main.py refuses to boot without it.
_V1_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
# The v1 user is also the demo account. The hash is argon2id of ``app.core.demo.DEMO_PASSWORD``;
# the encoded hash carries its own parameters, so it verifies under any hasher configuration.
# tests/test_startup_migrations.py::test_migrated_demo_user_can_authenticate checks it.
_DEMO_EMAIL = "demo@fin-tracker.local"
_DEMO_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$YNWYruipcEYfcD4yhnAZTQ$"
    "VOQqaRjd/CXDE5kIN0FnvnGHB0P0rbKlPKZyaHazAVQ"
)

# Curated INR index funds, keyed by AMFI direct-growth scheme code. Shared by every user.
_BENCHMARKS: list[dict[str, str]] = [
    {"name": "Nifty 50", "kind": "index_fund", "amfi_code": "120716", "currency": "INR"},
    {"name": "Nifty Next 50", "kind": "index_fund", "amfi_code": "143341", "currency": "INR"},
    {"name": "Nifty Midcap 150", "kind": "index_fund", "amfi_code": "147622", "currency": "INR"},
    {"name": "Nifty 500", "kind": "index_fund", "amfi_code": "147625", "currency": "INR"},
    {"name": "Nifty Bank", "kind": "index_fund", "amfi_code": "147620", "currency": "INR"},
    {"name": "Nasdaq 100", "kind": "index_fund", "amfi_code": "145552", "currency": "INR"},
    {"name": "S&P 500", "kind": "index_fund", "amfi_code": "148381", "currency": "INR"},
]

# (kind, name, color, nature, icon) for each root category, in provisioning order.
_ROOT_CATEGORIES: tuple[tuple[str, str, str, str | None, str], ...] = (
    ("spend", "Food & Dining", "#d95926", "variable", "utensils"),
    ("spend", "Housing & Utilities", "#6c5cd6", "fixed", "home"),
    ("spend", "Transport & Vehicle", "#2a78d6", "variable", "car"),
    ("spend", "Shopping & Personal Care", "#d55181", "variable", "shopping-bag"),
    ("spend", "Health & Wellness", "#e34948", "variable", "heart-pulse"),
    ("spend", "Entertainment & Subscriptions", "#b246c0", "variable", "play"),
    ("spend", "Travel", "#0e97c4", "variable", "plane"),
    ("spend", "Family & Education", "#a9682f", "variable", "gift"),
    ("spend", "EMIs, Insurance & Fees", "#c23b6b", "fixed", "shield"),
    ("spend", "Investments & Savings", "#008300", "excluded", "trending-up"),
    ("spend", "Taxes & Prepayments", "#0e9488", "excluded", "landmark"),
    ("spend", "Cashback", "#c98500", "variable", "percent"),
    ("spend", "Other", "#94a3b8", "variable", "tag"),
    ("income", "Salary & Bonus", "#008300", None, "briefcase"),
    ("income", "Freelance & Consulting", "#2a78d6", None, "laptop"),
    ("income", "Dividends & Interest", "#1baf7a", None, "trending-up"),
    ("income", "Rental Income", "#6c5cd6", None, "home"),
    ("income", "Tax Refunds", "#0e97c4", None, "receipt"),
    ("income", "Gifts & Windfalls", "#c98500", None, "gift"),
    ("income", "Redemptions & Maturities", "#0e9488", "excluded", "banknote"),
    ("income", "Other", "#94a3b8", None, "tag"),
)

# (kind, parent name, name, nature) for each subcategory. Subcategories carry no color or icon.
_CHILD_CATEGORIES: tuple[tuple[str, str, str, str | None], ...] = (
    ("spend", "Food & Dining", "Groceries", None),
    ("spend", "Food & Dining", "Dining Out & Delivery", None),
    ("spend", "Housing & Utilities", "Rent & Society", None),
    ("spend", "Housing & Utilities", "Bills & Utilities", None),
    ("spend", "Housing & Utilities", "Domestic Help & Services", None),
    ("spend", "Transport & Vehicle", "Daily Commute", None),
    ("spend", "Transport & Vehicle", "Fuel & Vehicle Care", None),
    ("spend", "Shopping & Personal Care", "Clothing & Accessories", None),
    ("spend", "Shopping & Personal Care", "Electronics & Home", None),
    ("spend", "Shopping & Personal Care", "Salon & Grooming", None),
    ("spend", "Health & Wellness", "Pharmacy & Medicines", None),
    ("spend", "Health & Wellness", "Doctor & Diagnostics", None),
    ("spend", "Health & Wellness", "Gym & Fitness", None),
    ("spend", "Entertainment & Subscriptions", "Streaming & Apps", None),
    ("spend", "Entertainment & Subscriptions", "Events & Outings", None),
    ("spend", "Travel", "Flights & Trains", None),
    ("spend", "Travel", "Hotels & Stays", None),
    ("spend", "Family & Education", "Parents & Family", "fixed"),
    ("spend", "Family & Education", "Education & Courses", None),
    ("spend", "Family & Education", "Gifts & Festivals", None),
    ("spend", "EMIs, Insurance & Fees", "Loan EMIs", None),
    ("spend", "EMIs, Insurance & Fees", "Health & Term Life", None),
    ("spend", "EMIs, Insurance & Fees", "Motor & Asset Insurance", None),
    ("spend", "EMIs, Insurance & Fees", "Bank & Card Fees", None),
    ("spend", "Investments & Savings", "Mutual Funds & SIPs", None),
    ("spend", "Investments & Savings", "Stocks & ETFs", None),
    ("spend", "Investments & Savings", "FD, PPF & Debt", None),
    ("spend", "Taxes & Prepayments", "Income & Advance Tax", None),
    ("spend", "Taxes & Prepayments", "Loan Prepayments", None),
)

# (pattern, canonical, spend category name). Each entry is one merchant_alias row; each distinct
# (canonical, category) is one merchant_tag_map row at hit_count 0, the seeded marker.
_MERCHANT_DICTIONARY: tuple[tuple[str, str, str], ...] = (
    ("swiggy", "swiggy", "Dining Out & Delivery"),
    ("zomato", "zomato", "Dining Out & Delivery"),
    ("eatsure", "eatsure", "Dining Out & Delivery"),
    ("box8", "box8", "Dining Out & Delivery"),
    ("faasos", "faasos", "Dining Out & Delivery"),
    ("dominos", "dominos", "Dining Out & Delivery"),
    ("pizza hut", "pizza hut", "Dining Out & Delivery"),
    ("mcdonalds", "mcdonalds", "Dining Out & Delivery"),
    ("kfc", "kfc", "Dining Out & Delivery"),
    ("burger king", "burger king", "Dining Out & Delivery"),
    ("subway", "subway", "Dining Out & Delivery"),
    ("starbucks", "starbucks", "Dining Out & Delivery"),
    ("barista", "barista", "Dining Out & Delivery"),
    ("chaayos", "chaayos", "Dining Out & Delivery"),
    ("bigbasket", "big basket", "Groceries"),
    ("big basket", "big basket", "Groceries"),
    ("swiggy instamart", "swiggy instamart", "Groceries"),
    ("blinkit", "blinkit", "Groceries"),
    ("zepto", "zepto", "Groceries"),
    ("dmart", "dmart", "Groceries"),
    ("jiomart", "jiomart", "Groceries"),
    ("natures basket", "natures basket", "Groceries"),
    ("reliance fresh", "reliance fresh", "Groceries"),
    ("milkbasket", "milkbasket", "Groceries"),
    ("licious", "licious", "Groceries"),
    ("country delight", "country delight", "Groceries"),
    ("uber", "uber", "Daily Commute"),
    ("uber eats", "uber eats", "Dining Out & Delivery"),
    ("ola", "ola", "Daily Commute"),
    ("rapido", "rapido", "Daily Commute"),
    ("namma yatri", "namma yatri", "Daily Commute"),
    ("yulu", "yulu", "Daily Commute"),
    ("hpcl", "hpcl", "Fuel & Vehicle Care"),
    ("iocl", "iocl", "Fuel & Vehicle Care"),
    ("bpcl", "bpcl", "Fuel & Vehicle Care"),
    ("netflix", "netflix", "Streaming & Apps"),
    ("spotify", "spotify", "Streaming & Apps"),
    ("hotstar", "hotstar", "Streaming & Apps"),
    ("disney hotstar", "hotstar", "Streaming & Apps"),
    ("sonyliv", "sonyliv", "Streaming & Apps"),
    ("zee5", "zee5", "Streaming & Apps"),
    ("jiocinema", "jiocinema", "Streaming & Apps"),
    ("youtube premium", "youtube premium", "Streaming & Apps"),
    ("amazon prime", "amazon prime", "Streaming & Apps"),
    ("amazon prime video", "amazon prime video", "Streaming & Apps"),
    ("wynk music", "wynk music", "Streaming & Apps"),
    ("audible", "audible", "Streaming & Apps"),
    ("kindle unlimited", "kindle unlimited", "Streaming & Apps"),
    ("icloud", "icloud", "Streaming & Apps"),
    ("office 365", "office 365", "Streaming & Apps"),
    ("google one", "google one", "Streaming & Apps"),
    ("linkedin premium", "linkedin premium", "Streaming & Apps"),
    ("makemytrip", "makemytrip", "Flights & Trains"),
    ("irctc", "irctc", "Flights & Trains"),
    ("goibibo", "goibibo", "Flights & Trains"),
    ("cleartrip", "cleartrip", "Flights & Trains"),
    ("redbus", "redbus", "Flights & Trains"),
    ("air india", "air india", "Flights & Trains"),
    ("spicejet", "spicejet", "Flights & Trains"),
    ("oyo", "oyo", "Hotels & Stays"),
    ("airbnb", "airbnb", "Hotels & Stays"),
    ("trivago", "trivago", "Hotels & Stays"),
    ("agoda", "agoda", "Hotels & Stays"),
    ("ixigo", "ixigo", "Flights & Trains"),
    ("abhibus", "abhibus", "Flights & Trains"),
    ("apollo pharmacy", "apollo pharmacy", "Pharmacy & Medicines"),
    ("pharmeasy", "pharmeasy", "Pharmacy & Medicines"),
    ("1mg", "1mg", "Pharmacy & Medicines"),
    ("netmeds", "netmeds", "Pharmacy & Medicines"),
    ("practo", "practo", "Doctor & Diagnostics"),
    ("cult fit", "cult fit", "Gym & Fitness"),
    ("healthkart", "healthkart", "Pharmacy & Medicines"),
    ("lal pathlabs", "lal pathlabs", "Doctor & Diagnostics"),
    ("metropolis healthcare", "metropolis healthcare", "Doctor & Diagnostics"),
    ("thyrocare", "thyrocare", "Doctor & Diagnostics"),
    ("fortis healthcare", "fortis healthcare", "Doctor & Diagnostics"),
    ("max healthcare", "max healthcare", "Doctor & Diagnostics"),
    ("manipal hospitals", "manipal hospitals", "Doctor & Diagnostics"),
    ("apollo hospitals", "apollo hospitals", "Doctor & Diagnostics"),
    ("medlife", "medlife", "Pharmacy & Medicines"),
    ("flipkart", "flipkart", "Shopping & Personal Care"),
    ("myntra", "myntra", "Clothing & Accessories"),
    ("ajio", "ajio", "Clothing & Accessories"),
    ("nykaa", "nykaa", "Salon & Grooming"),
    ("croma", "croma", "Electronics & Home"),
    ("tata cliq", "tata cliq", "Shopping & Personal Care"),
    ("meesho", "meesho", "Shopping & Personal Care"),
    ("lenskart", "lenskart", "Clothing & Accessories"),
    ("decathlon", "decathlon", "Gym & Fitness"),
    ("ikea", "ikea", "Electronics & Home"),
    ("pepperfry", "pepperfry", "Electronics & Home"),
    ("urban company", "urban company", "Domestic Help & Services"),
    ("airtel", "airtel", "Bills & Utilities"),
    ("bsnl", "bsnl", "Bills & Utilities"),
    ("tata play", "tata play", "Bills & Utilities"),
    ("act fibernet", "act fibernet", "Bills & Utilities"),
    ("jiofiber", "jiofiber", "Bills & Utilities"),
    ("vodafone idea", "vodafone idea", "Bills & Utilities"),
    ("bescom", "bescom", "Bills & Utilities"),
    ("zerodha", "zerodha", "Stocks & ETFs"),
    ("groww", "groww", "Mutual Funds & SIPs"),
    ("kuvera", "kuvera", "Mutual Funds & SIPs"),
    ("upstox", "upstox", "Stocks & ETFs"),
    ("angel one", "angel one", "Stocks & ETFs"),
    ("angel broking", "angel one", "Stocks & ETFs"),
    ("iccl", "iccl", "Mutual Funds & SIPs"),
    ("indian clearing", "iccl", "Mutual Funds & SIPs"),
    ("mutual fund", "mutual fund", "Mutual Funds & SIPs"),
    ("hdfc ergo", "hdfc ergo", "Health & Term Life"),
    ("lic", "lic", "Health & Term Life"),
    ("acko", "acko", "Motor & Asset Insurance"),
    ("bookmyshow", "bookmyshow", "Events & Outings"),
    ("inox", "inox", "Events & Outings"),
    ("cinepolis", "cinepolis", "Events & Outings"),
    ("pvr", "pvr", "Events & Outings"),
)


# Same-user self-references: (FK name, local columns), each targeting (id, user_id) on its own
# table. Postgres checks an FK's target key when the FK is created, and that key is the
# uq_*_id_user index built after the table, so on Postgres these FKs come after it. SQLite keeps
# them inline, where they always were: its DDL must not change (ADR-0001 rule 8).
_SAME_USER_SELF_FKS: dict[str, tuple[tuple[str, list[str]], ...]] = {
    "accounts": (("fk_accounts_parent_account_id_accounts", ["parent_account_id", "user_id"]),),
    "categories": (("fk_categories_parent_id_categories", ["parent_id", "user_id"]),),
    "transactions": (
        ("fk_transactions_refund_of_id_transactions", ["refund_of_id", "user_id"]),
        ("fk_transactions_transfer_pair_same_user", ["transfer_pair_id", "user_id"]),
    ),
    "investment_transactions": (
        ("fk_investment_transactions_switch_pair_same_user", ["pair_id", "user_id"]),
    ),
}


def _same_user_self_fks(table: str, is_sqlite: bool) -> list[sa.ForeignKeyConstraint]:
    """The inline FKs for ``create_table``: all of them on SQLite, none elsewhere."""
    if not is_sqlite:
        return []
    return [
        sa.ForeignKeyConstraint(cols, [f"{table}.id", f"{table}.user_id"], name=name)
        for name, cols in _SAME_USER_SELF_FKS[table]
    ]


def _add_same_user_self_fks(table: str, is_sqlite: bool) -> None:
    """Off SQLite, add the FKs once ``uq_<table>_id_user`` exists."""
    if is_sqlite:
        return
    for name, cols in _SAME_USER_SELF_FKS[table]:
        op.create_foreign_key(name, table, table, cols, ["id", "user_id"])


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"
    nav_date_type = sa.Integer() if is_sqlite else sa.Date()

    op.create_table(
        "benchmarks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "kind",
            sa.Enum("index_fund", name="benchmark_kind", native_enum=False, create_constraint=True),
            server_default="index_fund",
            nullable=False,
        ),
        sa.Column("amfi_code", sa.String(length=16), nullable=False),
        sa.Column(
            "currency",
            sa.Enum("INR", "USD", name="currency", native_enum=False, create_constraint=True),
            server_default="INR",
            nullable=False,
        ),
        sa.Column("inception_date", sa.Date(), nullable=True),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_benchmarks")),
    )
    op.create_table(
        "fx_rates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column(
            "from_currency",
            sa.Enum("INR", "USD", name="from_currency", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        sa.Column(
            "to_currency",
            sa.Enum("INR", "USD", name="to_currency", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        sa.Column("rate", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("rate > 0", name=op.f("ck_fx_rates_rate_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fx_rates")),
    )
    op.create_index(
        "uq_fx_rates_from_currency_to_currency_date",
        "fx_rates",
        ["from_currency", "to_currency", "date"],
        unique=True,
    )
    op.create_table(
        "market_instruments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("price_key", sa.String(length=64), nullable=False),
        sa.Column("asset_class", sa.String(length=12), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("source", sa.String(length=24), nullable=False),
        sa.Column("provider_symbol", sa.String(length=64), nullable=True),
        sa.Column("upstream_dead", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("not_found_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_attempt_for", sa.Date(), nullable=True),
        sa.Column(
            "last_error_category",
            sa.Enum(
                "not_found",
                "rate_limited",
                "network",
                "tls",
                "upstream",
                name="price_error_category",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=True,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_instruments")),
        sa.UniqueConstraint("price_key", name=op.f("uq_market_instruments_price_key")),
    )
    op.create_table(
        "price_sync_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "trigger",
            sa.Enum(
                "boot",
                "slot",
                "manual",
                "nudge",
                "follow_up",
                name="price_sync_trigger",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column(
            "outcome",
            sa.Enum(
                "ok",
                "partial",
                "stopped",
                "failed",
                name="price_sync_outcome",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=True,
        ),
        sa.Column("keys_due", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("keys_fetched", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("rows_written", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_categories", sa.String(length=64), server_default="", nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_price_sync_runs")),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column("display_name", sa.String(length=128), nullable=True),
        sa.Column("is_guest", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("guest_expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
    )
    op.create_index("ix_users_guest_expires_at", "users", ["guest_expires_at"], unique=False)
    op.create_index(
        "uq_users_email",
        "users",
        ["email"],
        unique=True,
        sqlite_where=sa.text("email IS NOT NULL"),
        postgresql_where=sa.text("email IS NOT NULL"),
    )
    op.create_table(
        "accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "type",
            sa.Enum(
                "credit_card",
                "bank",
                "cash",
                "investment",
                name="account_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("issuer", sa.String(length=64), nullable=True),
        sa.Column("last4", sa.String(length=4), nullable=True),
        sa.Column(
            "opening_balance_paise", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "currency",
            sa.Enum("INR", "USD", name="currency", native_enum=False, create_constraint=True),
            server_default="INR",
            nullable=False,
        ),
        sa.Column("parent_account_id", sa.Integer(), nullable=True),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        *_same_user_self_fks("accounts", is_sqlite),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_accounts_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_accounts")),
    )
    op.create_index(
        "uq_accounts_active_user_name",
        "accounts",
        ["user_id", "name"],
        unique=True,
        sqlite_where=sa.text("archived_at IS NULL"),
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_index("uq_accounts_id_user", "accounts", ["id", "user_id"], unique=True)
    _add_same_user_self_fks("accounts", is_sqlite)
    op.create_table(
        "categories",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "spend", "income", name="category_kind", native_enum=False, create_constraint=True
            ),
            server_default="spend",
            nullable=False,
        ),
        sa.Column("is_seeded", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("color", sa.String(length=16), nullable=True),
        sa.Column(
            "nature",
            sa.Enum(
                "fixed",
                "variable",
                "excluded",
                name="category_nature",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=True,
        ),
        sa.Column("icon", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "(kind != 'income') OR (nature IS NULL) OR (nature = 'excluded')",
            name=op.f("ck_categories_income_nature"),
        ),
        sa.CheckConstraint(
            "(kind != 'spend') OR (parent_id IS NOT NULL) OR (nature IS NOT NULL)",
            name=op.f("ck_categories_spend_root_nature"),
        ),
        sa.CheckConstraint(
            "parent_id IS NOT NULL OR color IS NOT NULL", name=op.f("ck_categories_root_has_color")
        ),
        *_same_user_self_fks("categories", is_sqlite),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_categories_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_categories")),
    )
    op.create_index(
        "ix_categories_user_parent_id", "categories", ["user_id", "parent_id"], unique=False
    )
    op.create_index(
        "uq_categories_active_user_name",
        "categories",
        ["user_id", "name", "kind"],
        unique=True,
        sqlite_where=sa.text("archived_at IS NULL"),
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_index("uq_categories_id_user", "categories", ["id", "user_id"], unique=True)
    _add_same_user_self_fks("categories", is_sqlite)
    op.create_table(
        "instruments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column(
            "asset_class",
            sa.Enum(
                "indian_equity",
                "indian_mf",
                "us_equity",
                "us_etf",
                "fd",
                "bond",
                "nps",
                "gold",
                "other",
                name="asset_class",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "currency",
            sa.Enum("INR", "USD", name="currency", native_enum=False, create_constraint=True),
            server_default="INR",
            nullable=False,
        ),
        sa.Column(
            "exchange",
            sa.Enum(
                "NSE",
                "BSE",
                "MFCentral",
                "NASDAQ",
                "NYSE",
                "OTHER",
                name="exchange",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "pricing_mode",
            sa.Enum(
                "market", "manual", name="pricing_mode", native_enum=False, create_constraint=True
            ),
            server_default="manual",
            nullable=False,
        ),
        sa.Column("current_nav", sa.BigInteger(), nullable=True),
        sa.Column("nav_updated_at", sa.DateTime(), nullable=True),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("isin", sa.String(length=12), nullable=True),
        sa.Column("amfi_code", sa.String(length=16), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "asset_class NOT IN ('indian_equity', 'indian_mf', 'nps') OR currency = 'INR'",
            name=op.f("ck_instruments_inr_only_asset_class"),
        ),
        sa.CheckConstraint(
            "asset_class NOT IN ('us_equity', 'us_etf') OR currency = 'USD'",
            name=op.f("ck_instruments_usd_only_asset_class"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_instruments_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instruments")),
    )
    op.create_index(
        "uq_instruments_active_user_symbol_currency",
        "instruments",
        ["user_id", "symbol", "currency"],
        unique=True,
        sqlite_where=sa.text("archived_at IS NULL"),
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_index("uq_instruments_id_user", "instruments", ["id", "user_id"], unique=True)
    op.create_table(
        "investment_accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "account_type",
            sa.Enum(
                "demat",
                "mf_folio",
                "us_broker",
                "bank_fd",
                "nps",
                "manual",
                name="investment_account_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("external_account_ref", sa.String(length=128), nullable=False),
        sa.Column(
            "currency",
            sa.Enum(
                "INR",
                "USD",
                name="investment_account_currency",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="INR",
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_investment_accounts_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_investment_accounts")),
        sa.UniqueConstraint(
            "user_id",
            "provider",
            "external_account_ref",
            name="uq_investment_accounts_user_provider_ref",
        ),
    )
    op.create_index(
        "ix_investment_accounts_user_id", "investment_accounts", ["user_id"], unique=False
    )
    op.create_index(
        "uq_investment_accounts_id_user", "investment_accounts", ["id", "user_id"], unique=True
    )
    op.create_table(
        "labels",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_labels_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_labels")),
        sa.UniqueConstraint("user_id", "name", name="uq_labels_user_name"),
    )
    op.create_index("uq_labels_id_user", "labels", ["id", "user_id"], unique=True)
    op.create_table(
        "market_corporate_actions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("action_date", sa.Date(), nullable=False),
        sa.Column("kind", sa.String(length=12), server_default="split", nullable=False),
        sa.Column("numerator", sa.Float(), nullable=False),
        sa.Column("denominator", sa.Float(), nullable=False),
        sa.Column("source", sa.String(length=24), nullable=False),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_market_corporate_actions_instrument_id_market_instruments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_corporate_actions")),
        sa.UniqueConstraint("instrument_id", "action_date", "kind", name="uq_market_corp_action"),
    )
    history_kwargs: dict[str, object] = {}
    if is_sqlite:
        history_kwargs["sqlite_with_rowid"] = False
    op.create_table(
        "market_price_history",
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("nav_date", nav_date_type, nullable=False),
        sa.Column("nav_micros", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_market_price_history_instrument_id_market_instruments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("instrument_id", "nav_date", name="pk_market_price_history"),
        **history_kwargs,
    )
    op.create_table(
        "merchant_alias",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("pattern", sa.String(length=512), nullable=False),
        sa.Column("canonical", sa.String(length=512), nullable=False),
        sa.Column("is_seeded", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_merchant_alias_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_merchant_alias")),
        sa.UniqueConstraint("user_id", "pattern", name="uq_merchant_alias_user_pattern"),
    )
    op.create_index("ix_merchant_alias_user_id", "merchant_alias", ["user_id"], unique=False)
    op.create_table(
        "peer_contacts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=True),
        sa.Column("upi_id", sa.String(length=100), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_peer_contacts_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_peer_contacts")),
        sa.UniqueConstraint("id", "user_id", name="uq_peer_contacts_user_id_id"),
    )
    # Autogenerate can't render an expression index; this mirrors the model by hand.
    op.create_index(
        "uq_peer_contacts_active_user_name",
        "peer_contacts",
        ["user_id", sa.text("LOWER(TRIM(name))")],
        unique=True,
        sqlite_where=sa.text("archived_at IS NULL"),
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_table(
        "sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_sessions_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
    )
    op.create_index("ix_sessions_family_id", "sessions", ["family_id"], unique=False)
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"], unique=False)
    op.create_index("uq_sessions_token_hash", "sessions", ["token_hash"], unique=True)
    op.create_table(
        "allocation_targets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "scope_type",
            sa.Enum(
                "all",
                "account",
                name="allocation_scope_type",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="all",
            nullable=False,
        ),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column(
            "target_type",
            sa.Enum(
                "asset_class",
                "instrument",
                "tag",
                name="allocation_target_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("target_key", sa.String(length=64), nullable=False),
        sa.Column("target_bps", sa.Integer(), nullable=False),
        sa.Column(
            "rebalance_threshold_bps", sa.Integer(), server_default=sa.text("500"), nullable=False
        ),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "(scope_type = 'all' AND account_id IS NULL) OR "
            "(scope_type = 'account' AND account_id IS NOT NULL)",
            name=op.f("ck_allocation_targets_scope_account_consistency"),
        ),
        sa.CheckConstraint(
            "rebalance_threshold_bps >= 0 AND rebalance_threshold_bps <= 10000",
            name=op.f("ck_allocation_targets_rebalance_threshold_bps_range"),
        ),
        sa.CheckConstraint(
            "target_bps >= 0 AND target_bps <= 10000",
            name=op.f("ck_allocation_targets_target_bps_range"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["investment_accounts.id", "investment_accounts.user_id"],
            name="fk_allocation_targets_account_id_investment_accounts",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_allocation_targets_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_allocation_targets")),
        sa.UniqueConstraint(
            "user_id",
            "scope_type",
            "account_id",
            "target_type",
            "target_key",
            name="uq_allocation_targets_scope_target",
        ),
    )
    op.create_index(
        "ix_allocation_targets_user_id", "allocation_targets", ["user_id"], unique=False
    )
    op.create_index(
        "ix_allocation_targets_user_scope",
        "allocation_targets",
        ["user_id", "scope_type", "account_id"],
        unique=False,
    )
    op.create_index(
        "uq_allocation_targets_all_scope",
        "allocation_targets",
        ["user_id", "scope_type", "target_type", "target_key"],
        unique=True,
        sqlite_where=sa.text("account_id IS NULL"),
        postgresql_where=sa.text("account_id IS NULL"),
    )
    op.create_index(
        "uq_allocation_targets_id_user", "allocation_targets", ["id", "user_id"], unique=True
    )
    op.create_table(
        "import_batches",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("source_file_hash", sa.String(length=64), nullable=False),
        sa.Column("parser_name", sa.String(length=64), nullable=False),
        sa.Column("imported_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("skipped_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "completed",
                "failed",
                name="import_status",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("statement_opening_balance_paise", sa.BigInteger(), nullable=True),
        sa.Column("statement_closing_balance_paise", sa.BigInteger(), nullable=True),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("reconciliation_delta_paise", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["accounts.id", "accounts.user_id"],
            name="fk_import_batches_account_id_accounts",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_import_batches_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_batches")),
    )
    op.create_index(
        op.f("ix_import_batches_source_file_hash"),
        "import_batches",
        ["source_file_hash"],
        unique=False,
    )
    op.create_index("uq_import_batches_id_user", "import_batches", ["id", "user_id"], unique=True)
    op.create_table(
        "merchant_label_map",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("merchant_normalized", sa.String(length=512), nullable=False),
        sa.Column("label_id", sa.Integer(), nullable=False),
        sa.Column("hit_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("last_used", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("pinned", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["label_id", "user_id"],
            ["labels.id", "labels.user_id"],
            name="fk_merchant_label_map_label_id_labels",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_merchant_label_map")),
        sa.UniqueConstraint(
            "user_id",
            "merchant_normalized",
            "label_id",
            name="uq_merchant_label_map_user_merchant_label",
        ),
    )
    op.create_index(
        "ix_merchant_label_map_user_merchant",
        "merchant_label_map",
        ["user_id", "merchant_normalized"],
        unique=False,
    )
    op.create_table(
        "merchant_tag_map",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("merchant_normalized", sa.String(length=512), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("hit_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("last_used", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("pinned", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["category_id", "user_id"],
            ["categories.id", "categories.user_id"],
            name="fk_merchant_tag_map_category_id_categories",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_merchant_tag_map_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_merchant_tag_map")),
        sa.UniqueConstraint(
            "user_id",
            "merchant_normalized",
            "category_id",
            name="uq_merchant_tag_map_user_merchant_category",
        ),
    )
    op.create_index(
        "ix_merchant_tag_map_user_merchant",
        "merchant_tag_map",
        ["user_id", "merchant_normalized"],
        unique=False,
    )
    op.create_table(
        "transactions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column(
            "transaction_type",
            sa.Enum(
                "spend",
                "income",
                "transfer",
                name="transaction_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("merchant_raw", sa.String(length=512), nullable=True),
        sa.Column("merchant_normalized", sa.String(length=512), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("auto_category_id", sa.Integer(), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("origin_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("origin_date", sa.Date(), nullable=True),
        sa.Column("origin_amount_paise", sa.BigInteger(), nullable=True),
        sa.Column("origin_merchant_normalized", sa.String(length=512), nullable=True),
        sa.Column("origin_account_id", sa.Integer(), nullable=True),
        sa.Column("occurrence", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "source",
            sa.Enum(
                "import",
                "manual",
                name="transaction_source",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("import_batch_id", sa.Integer(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("transfer_pair_id", sa.Integer(), nullable=True),
        sa.Column(
            "pre_link_type",
            sa.Enum(
                "spend",
                "income",
                "transfer",
                name="pre_link_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=True,
        ),
        sa.Column("pre_link_category_id", sa.Integer(), nullable=True),
        sa.Column("refund_of_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "transfer_pair_id IS NULL OR transaction_type = 'transfer'",
            name=op.f("ck_transactions_paired_is_transfer"),
        ),
        sa.CheckConstraint(
            "(origin_date IS NULL AND origin_amount_paise IS NULL AND "
            "origin_merchant_normalized IS NULL AND origin_account_id IS NULL) OR "
            "(origin_date IS NOT NULL AND origin_amount_paise IS NOT NULL AND "
            "origin_merchant_normalized IS NOT NULL AND origin_account_id IS NOT NULL AND "
            "origin_fingerprint IS NOT NULL)",
            name=op.f("ck_transactions_origin_inputs_all_or_none"),
        ),
        sa.CheckConstraint(
            "pre_link_category_id IS NULL OR "
            "(transfer_pair_id IS NOT NULL AND category_id IS NULL)",
            name=op.f("ck_transactions_pre_link_category_while_linked"),
        ),
        sa.CheckConstraint(
            "transfer_pair_id IS NULL OR transfer_pair_id != id",
            name=op.f("ck_transactions_no_self_pair"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["accounts.id", "accounts.user_id"],
            name="fk_transactions_account_id_accounts",
        ),
        sa.ForeignKeyConstraint(
            ["auto_category_id", "user_id"],
            ["categories.id", "categories.user_id"],
            name="fk_transactions_auto_category_id_categories",
        ),
        sa.ForeignKeyConstraint(
            ["category_id", "user_id"],
            ["categories.id", "categories.user_id"],
            name="fk_transactions_category_id_categories",
        ),
        sa.ForeignKeyConstraint(
            ["import_batch_id", "user_id"],
            ["import_batches.id", "import_batches.user_id"],
            name="fk_transactions_import_batch_id_import_batches",
        ),
        sa.ForeignKeyConstraint(
            ["origin_account_id", "user_id"],
            ["accounts.id", "accounts.user_id"],
            name="fk_transactions_origin_account_id_accounts",
        ),
        sa.ForeignKeyConstraint(
            ["pre_link_category_id", "user_id"],
            ["categories.id", "categories.user_id"],
            name="fk_transactions_pre_link_category_id_categories",
        ),
        *_same_user_self_fks("transactions", is_sqlite),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_transactions_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transactions")),
        sa.UniqueConstraint(
            "user_id",
            "account_id",
            "fingerprint",
            "occurrence",
            name="uq_transactions_user_account_fingerprint",
        ),
    )
    op.create_index(
        "ix_transactions_user_account_date",
        "transactions",
        ["user_id", "account_id", "date"],
        unique=False,
    )
    op.create_index(
        "ix_transactions_user_category_date",
        "transactions",
        ["user_id", "category_id", "date"],
        unique=False,
    )
    op.create_index(
        "ix_transactions_user_confirmed_date",
        "transactions",
        ["user_id", "date", "id"],
        unique=False,
        sqlite_where=sa.text("confirmed_at IS NOT NULL"),
        postgresql_where=sa.text("confirmed_at IS NOT NULL"),
    )
    op.create_index(
        "ix_transactions_user_merchant_normalized",
        "transactions",
        ["user_id", "merchant_normalized"],
        unique=False,
    )
    op.create_index("uq_transactions_id_user", "transactions", ["id", "user_id"], unique=True)
    _add_same_user_self_fks("transactions", is_sqlite)
    op.create_table(
        "investment_transactions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column(
            "transaction_type",
            sa.Enum(
                "buy",
                "sell",
                "sip",
                "dividend",
                "bonus",
                "split",
                "switch_in",
                "switch_out",
                name="investment_transaction_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("units", sa.BigInteger(), nullable=False),
        sa.Column("price_per_unit_native", sa.BigInteger(), nullable=True),
        sa.Column("amount_native_paise", sa.BigInteger(), nullable=False),
        sa.Column(
            "fees_native_paise", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("fx_rate_to_inr", sa.BigInteger(), nullable=False),
        sa.Column("note", sa.String(length=1024), nullable=True),
        sa.Column("linked_spend_txn_id", sa.Integer(), nullable=True),
        sa.Column("pair_id", sa.Integer(), nullable=True),
        sa.Column("import_batch_id", sa.Integer(), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=True),
        sa.Column("occurrence", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "pair_id IS NULL OR pair_id != id", name=op.f("ck_investment_transactions_no_self_pair")
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["investment_accounts.id", "investment_accounts.user_id"],
            name="fk_investment_transactions_account_id_investment_accounts",
        ),
        sa.ForeignKeyConstraint(
            ["import_batch_id", "user_id"],
            ["import_batches.id", "import_batches.user_id"],
            name="fk_investment_transactions_import_batch_id_import_batches",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id", "user_id"],
            ["instruments.id", "instruments.user_id"],
            name="fk_investment_transactions_instrument_id_instruments",
        ),
        sa.ForeignKeyConstraint(
            ["linked_spend_txn_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_investment_transactions_linked_spend_txn_id_transactions",
            ondelete="SET NULL",
        ),
        *_same_user_self_fks("investment_transactions", is_sqlite),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_investment_transactions_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_investment_transactions")),
    )
    op.create_index(
        "ix_investment_transactions_user_account_instrument_date",
        "investment_transactions",
        ["user_id", "account_id", "instrument_id", "date", "id"],
        unique=False,
    )
    op.create_index(
        "ix_investment_transactions_user_instrument_date",
        "investment_transactions",
        ["user_id", "instrument_id", "date", "id"],
        unique=False,
    )
    op.create_index(
        "ix_investment_transactions_user_linked_spend",
        "investment_transactions",
        ["user_id", "linked_spend_txn_id"],
        unique=False,
    )
    op.create_index(
        "uq_investment_transactions_id_user",
        "investment_transactions",
        ["id", "user_id"],
        unique=True,
    )
    _add_same_user_self_fks("investment_transactions", is_sqlite)
    op.create_index(
        "uq_investment_transactions_user_instrument_fingerprint",
        "investment_transactions",
        ["user_id", "instrument_id", "fingerprint", "occurrence"],
        unique=True,
    )
    op.create_table(
        "peer_entries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("contact_id", sa.Integer(), nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=True),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column(
            "direction",
            sa.Enum(
                "you_gave",
                "you_got",
                name="peer_direction",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("is_settlement", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_peer_entries_amount_positive")),
        sa.ForeignKeyConstraint(
            ["contact_id", "user_id"],
            ["peer_contacts.id", "peer_contacts.user_id"],
            name="fk_peer_entries_contact_id_peer_contacts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_peer_entries_transaction_id_transactions",
            ondelete="NO ACTION",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_peer_entries")),
    )
    op.create_index(
        "ix_peer_entries_user_contact", "peer_entries", ["user_id", "contact_id"], unique=False
    )
    op.create_index("ix_peer_entries_user_date", "peer_entries", ["user_id", "date"], unique=False)
    op.create_index(
        "ix_peer_entries_user_txn", "peer_entries", ["user_id", "transaction_id"], unique=False
    )
    op.create_table(
        "transaction_labels",
        sa.Column("transaction_id", sa.Integer(), nullable=False),
        sa.Column("label_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["label_id", "user_id"],
            ["labels.id", "labels.user_id"],
            name="fk_transaction_labels_label_id_labels",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id", "user_id"],
            ["transactions.id", "transactions.user_id"],
            name="fk_transaction_labels_transaction_id_transactions",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("transaction_id", "label_id", name=op.f("pk_transaction_labels")),
    )
    op.create_index(
        "ix_transaction_labels_user_label",
        "transaction_labels",
        ["user_id", "label_id"],
        unique=False,
    )
    op.create_table(
        "realised_lots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("sell_txn_id", sa.Integer(), nullable=False),
        sa.Column("buy_txn_id", sa.Integer(), nullable=False),
        sa.Column("units", sa.BigInteger(), nullable=False),
        sa.Column("cost_native_paise", sa.BigInteger(), nullable=False),
        sa.Column("proceeds_native_paise", sa.BigInteger(), nullable=False),
        sa.Column("sell_fees_native_paise", sa.BigInteger(), nullable=False),
        sa.Column("buy_date", sa.Date(), nullable=False),
        sa.Column("sell_date", sa.Date(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "fifo",
                "intraday",
                name="realised_lot_kind",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "kind = 'fifo' OR buy_date = sell_date", name=op.f("ck_realised_lots_intraday_same_day")
        ),
        sa.CheckConstraint(
            "buy_date <= sell_date", name=op.f("ck_realised_lots_buy_not_after_sell")
        ),
        sa.CheckConstraint(
            "cost_native_paise >= 0", name=op.f("ck_realised_lots_non_negative_cost")
        ),
        sa.CheckConstraint(
            "proceeds_native_paise >= 0", name=op.f("ck_realised_lots_non_negative_proceeds")
        ),
        sa.CheckConstraint(
            "sell_fees_native_paise >= 0", name=op.f("ck_realised_lots_non_negative_sell_fees")
        ),
        sa.CheckConstraint("units > 0", name=op.f("ck_realised_lots_positive_units")),
        sa.ForeignKeyConstraint(
            ["account_id", "user_id"],
            ["investment_accounts.id", "investment_accounts.user_id"],
            name="fk_realised_lots_account_id_investment_accounts",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["buy_txn_id", "user_id"],
            ["investment_transactions.id", "investment_transactions.user_id"],
            name="fk_realised_lots_buy_txn_id_investment_transactions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sell_txn_id", "user_id"],
            ["investment_transactions.id", "investment_transactions.user_id"],
            name="fk_realised_lots_sell_txn_id_investment_transactions",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_realised_lots")),
        sa.UniqueConstraint(
            "user_id", "sell_txn_id", "buy_txn_id", name="uq_realised_lots_user_sell_buy"
        ),
    )
    op.create_index(
        "ix_realised_lots_user_buy", "realised_lots", ["user_id", "buy_txn_id"], unique=False
    )

    _seed(bind)


def _seed(bind: sa.engine.Connection) -> None:
    users = sa.table(
        "users",
        sa.column("id", sa.Uuid()),
        sa.column("email", sa.String()),
        sa.column("password_hash", sa.String()),
    )
    op.bulk_insert(
        users, [{"id": _V1_USER_ID, "email": _DEMO_EMAIL, "password_hash": _DEMO_PASSWORD_HASH}]
    )

    benchmarks = sa.table(
        "benchmarks",
        sa.column("name", sa.String()),
        sa.column("kind", sa.String()),
        sa.column("amfi_code", sa.String()),
        sa.column("currency", sa.String()),
    )
    op.bulk_insert(benchmarks, _BENCHMARKS)

    categories = sa.table(
        "categories",
        sa.column("id", sa.Integer()),
        sa.column("user_id", sa.Uuid()),
        sa.column("parent_id", sa.Integer()),
        sa.column("name", sa.String()),
        sa.column("kind", sa.String()),
        sa.column("is_seeded", sa.Boolean()),
        sa.column("color", sa.String()),
        sa.column("nature", sa.String()),
        sa.column("icon", sa.String()),
    )

    def category_ids() -> dict[tuple[str, str], int]:
        rows = bind.execute(
            sa.select(categories.c.kind, categories.c.name, categories.c.id).where(
                categories.c.user_id == _V1_USER_ID
            )
        )
        return {(kind, name): category_id for kind, name, category_id in rows}

    op.bulk_insert(
        categories,
        [
            {
                "user_id": _V1_USER_ID,
                "parent_id": None,
                "name": name,
                "kind": kind,
                "is_seeded": True,
                "color": color,
                "nature": nature,
                "icon": icon,
            }
            for kind, name, color, nature, icon in _ROOT_CATEGORIES
        ],
    )
    roots = category_ids()
    op.bulk_insert(
        categories,
        [
            {
                "user_id": _V1_USER_ID,
                "parent_id": roots[(kind, parent)],
                "name": name,
                "kind": kind,
                "is_seeded": True,
                "color": None,
                "nature": nature,
                "icon": None,
            }
            for kind, parent, name, nature in _CHILD_CATEGORIES
        ],
    )
    spend_ids = {name: cid for (kind, name), cid in category_ids().items() if kind == "spend"}

    merchant_alias = sa.table(
        "merchant_alias",
        sa.column("user_id", sa.Uuid()),
        sa.column("pattern", sa.String()),
        sa.column("canonical", sa.String()),
        sa.column("is_seeded", sa.Boolean()),
    )
    op.bulk_insert(
        merchant_alias,
        [
            {"user_id": _V1_USER_ID, "pattern": pattern, "canonical": canonical, "is_seeded": True}
            for pattern, canonical, _ in _MERCHANT_DICTIONARY
        ],
    )

    merchant_tag_map = sa.table(
        "merchant_tag_map",
        sa.column("user_id", sa.Uuid()),
        sa.column("merchant_normalized", sa.String()),
        sa.column("category_id", sa.Integer()),
        sa.column("hit_count", sa.Integer()),
    )
    map_keys = dict.fromkeys(
        (canonical, spend_ids[name]) for _, canonical, name in _MERCHANT_DICTIONARY
    )
    op.bulk_insert(
        merchant_tag_map,
        [
            {
                "user_id": _V1_USER_ID,
                "merchant_normalized": canonical,
                "category_id": category_id,
                "hit_count": 0,
            }
            for canonical, category_id in map_keys
        ],
    )


def downgrade() -> None:
    # Children before parents. Dropping a table drops its indexes and constraints with it.
    op.drop_table("realised_lots")
    op.drop_table("transaction_labels")
    op.drop_table("peer_entries")
    op.drop_table("investment_transactions")
    op.drop_table("transactions")
    op.drop_table("merchant_tag_map")
    op.drop_table("merchant_label_map")
    op.drop_table("import_batches")
    op.drop_table("allocation_targets")
    op.drop_table("sessions")
    op.drop_table("peer_contacts")
    op.drop_table("merchant_alias")
    op.drop_table("market_price_history")
    op.drop_table("market_corporate_actions")
    op.drop_table("labels")
    op.drop_table("investment_accounts")
    op.drop_table("instruments")
    op.drop_table("categories")
    op.drop_table("accounts")
    op.drop_table("users")
    op.drop_table("price_sync_runs")
    op.drop_table("market_instruments")
    op.drop_table("fx_rates")
    op.drop_table("benchmarks")
