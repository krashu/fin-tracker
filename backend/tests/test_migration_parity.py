"""Schema parity: ``alembic upgrade head`` must match ``Base.metadata.create_all``.

Runs on every pytest invocation, the fast loop included; the tests below that
run upgrade/downgrade steps of their own are marked ``slow`` and run only in
the full suite. Catches the bug where a model
file is edited but the migration is not. Compares table set, column
name/type/**default**, unique constraints, foreign keys, indexes, primary
keys, and each CHECK constraint's **name + clause text** — plus an assertion
that CHECK names are unique per table.

This is the repo's ONLY structural defence against model/migration drift:
every other test builds its schema with ``create_all``, so app code is never
otherwise exercised against the migrated schema. It was previously blind in
three ways, all of which shipped a real defect:

* no default comparison — five columns carried a ``server_default`` in the
  migration and not in the model, so a raw ``INSERT`` succeeded on one DB and
  raised NOT NULL on the other;
* CHECKs counted, not compared (``.upper().count("CHECK")``) — blind to
  vocabulary drift (add ``"reit"`` to a Literal + its Enum but not the Alembic
  CHECK: the column stays ``VARCHAR(13)`` on both sides, the count is
  unchanged, CI is green, and the user's migrated DB raises ``CHECK constraint
  failed``) AND blind to duplicate names, since two constraints sharing one
  name still count as two;
* the mitigation the old docstring named — autogenerate's
  ``compare_server_default=True`` — is wired in :mod:`alembic.env` but never
  runs: ``alembic revision --autogenerate`` appears nowhere in the Makefile,
  CI, scripts or docs (``make migrate`` is ``alembic upgrade head``).

SQLite CHECK introspection is reliable enough for this: SQLAlchemy 2.0's
``get_check_constraints`` returns both name and ``sqltext`` on SQLite, which
the three deliberate-break tests below prove by going red.

A second test asserts the v1 ``users`` row is seeded by the migration with
``created_at`` populated (locks in the ``op.bulk_insert`` + ``server_default``
behavior so a Postgres swap doesn't silently drop the default).
"""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from functools import cache
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, event, inspect, select, text
from sqlalchemy.dialects import postgresql as postgresql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex

from alembic import command
from app.core.config import get_settings
from app.core.db import make_engine
from app.models import (
    Base,
    Benchmark,
    Category,
    Instrument,
    MerchantAlias,
    MerchantTagMap,
    Transaction,
    User,
)
from app.services.provisioning import (
    _DEFAULT_INCOME_TAXONOMY,
    _DEFAULT_SPEND_TAXONOMY,
    _MERCHANT_DICTIONARY,
    provision_default_categories,
)

BACKEND_ROOT = Path(__file__).parent.parent


def _alembic_cfg(connection: object) -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    cfg.attributes["connection"] = connection
    return cfg


def _migration_engine(
    url: str = "sqlite:///:memory:", *, poolclass: type[object] | None = StaticPool
) -> Engine:
    """A throwaway SQLite engine for driving ``command.upgrade`` / ``downgrade``
    through this file's injected-connection path, with SQLite FK enforcement OFF
    from DBAPI connect time — the opposite of ``make_engine``.

    The baseline seeds real ``merchant_tag_map`` rows against the v1 user's
    categories, so a freshly migrated test DB always has live rows referencing
    ``categories``. A later migration that rebuilds a referenced table (on SQLite,
    any FK'd column addition is a full DROP-and-recreate via ``batch_alter_table``)
    would trip real FK enforcement on the implicit row-delete inside ``DROP TABLE``
    (see ``env.py``'s module docstring). ``PRAGMA foreign_keys`` can only be set
    reliably at connect time (it no-ops once a transaction is open — see the same
    docstring), so toggling it mid-run is not an option; building the engine FK-off
    from the start is.

    None of this file's assertions exercise runtime FK/CASCADE enforcement — they
    read schema shape, DDL text, and row survival — so this is safe for every
    test that only needs to get *through* the migration chain. A test that needs
    genuine FK enforcement (e.g. proving a downgrade leaves no dangling FK) must
    use its own file-backed engine pair instead, matching
    ``test_cli_upgrade_with_referencing_data_succeeds``.

    ``url``/``poolclass`` are overridable so ``test_migrations_stairway`` can point
    this at a real temp file (``poolclass=None``) instead of ``:memory:`` — a
    stairway walk opens many independent connections in sequence and a file
    survives that the same way a populated dev DB would, which is the case this
    helper exists to guard.
    """
    kwargs: dict[str, object] = {"connect_args": {"check_same_thread": False}}
    if poolclass is not None:
        kwargs["poolclass"] = poolclass
    engine = create_engine(url, **kwargs)

    @event.listens_for(engine, "connect")
    def _disable_fk(dbapi_connection, _record) -> None:  # noqa: ANN001 — alembic/SA event sig
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.close()

    return engine


def _sqlite_conn(raw: object) -> sqlite3.Connection:
    """The real ``sqlite3.Connection`` behind a pool checkout.

    SQLAlchemy types ``driver_connection`` as ``Any | None`` since it is
    dialect-dependent; every engine in this file is SQLite.
    """
    conn = getattr(raw, "driver_connection", None)
    assert isinstance(conn, sqlite3.Connection)
    return conn


@cache
def _head_template_engine() -> Engine:
    """One in-memory DB migrated to head, built once per process as a copy source.

    ``command.upgrade(..., "head")`` builds every table and seeds the v1 user, and most
    tests below would each pay for it to reach a byte-identical state. Cached, so the
    upgrade runs once; ``_head_engine`` then page-copies it in ~1ms.

    Held open for the life of the process on purpose: with ``StaticPool`` this engine's
    single DBAPI connection *is* the template database, so disposing it would destroy
    what every later clone reads from. Process exit reclaims it.

    Not used by ``test_migration_matches_models``, which is deliberately left running a
    real upgrade from scratch so that something independent of this template still
    proves a from-base upgrade matches the ORM.
    """
    eng = _migration_engine()
    with eng.begin() as conn:
        command.upgrade(_alembic_cfg(conn), "head")
    return eng


def _head_engine() -> Engine:
    """A private in-memory engine already at head. Caller disposes, as with
    ``_migration_engine``.

    The copy carries ``alembic_version`` at head along with the schema and seed rows.
    (``tests/conftest.py::clone_schema`` does the same trick for the ORM-built schema
    used by the api/services suites.)
    """
    eng = _migration_engine()
    target = eng.raw_connection()
    _sqlite_conn(_head_template_engine().raw_connection()).backup(_sqlite_conn(target))
    target.close()  # returns to the pool; StaticPool keeps it open
    return eng


@pytest.fixture()
def alembic_config() -> Config:
    """A bare ``Config`` (``script_location`` only) for ``test_migrations_stairway``.

    Modeled on ``common.alembic.testing.make_alembic_config``, a shared Alembic
    test helper used elsewhere at this org, which builds its ``Config`` straight
    from a session-scoped Postgres-testcontainer URL and hands the whole
    ``command.upgrade``/``downgrade`` sequence that single ``Config``. This
    project's ``env.py`` instead resolves its URL from ``get_settings()`` and
    branches on whether an existing connection was injected (see its module
    docstring) — there is no single ``Config`` that can drive the walk below, so
    this fixture supplies only the ``ScriptDirectory``-facing half (revision
    walking) and the test itself opens one connection per step, matching every
    other test in this file. Function-scoped rather than session-scoped: unlike a
    Postgres testcontainer, a throwaway SQLite file has no startup cost worth
    amortizing.
    """
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


@pytest.mark.slow
def test_migrations_stairway(alembic_config: Config, tmp_path: Path) -> None:
    """Walk every migration base -> head: upgrade to it, downgrade to its parent,
    upgrade to it again. Proves every ``downgrade()`` in the chain actually runs
    and is reversible, one revision at a time — modeled on
    ``common.alembic.testing.run_stairway_test``.

    Structural only, on a DB holding just the seed rows: it cannot see a downgrade
    orphan user data (``test_cli_upgrade_with_referencing_data_succeeds`` covers a
    batch rebuild over real rows). A real temp file, never ``:memory:``: each step
    below opens its own connection, and only a file — not an in-process ``:memory:``
    DB without a shared pool — survives that the way a populated dev DB would.
    """
    revisions = list(ScriptDirectory.from_config(alembic_config).walk_revisions("base", "heads"))
    revisions.reverse()  # base -> head

    engine = _migration_engine(f"sqlite:///{(tmp_path / 'stairway.db').as_posix()}", poolclass=None)
    try:
        for rev in revisions:
            with engine.begin() as conn:
                command.upgrade(_alembic_cfg(conn), rev.revision)
            with engine.begin() as conn:
                command.downgrade(_alembic_cfg(conn), str(rev.down_revision or "base"))
            with engine.begin() as conn:
                command.upgrade(_alembic_cfg(conn), rev.revision)
    finally:
        engine.dispose()


def _snapshot(engine: Engine) -> dict[str, dict]:
    """Introspect an engine into a comparable dict.

    FKs and UQs carry their names, not just their columns: ADR-0001 rule 3 requires every
    constraint name to match between ``create_all`` and ``alembic upgrade head``, and a
    migration that names one by hand (or leaves it to the engine default) is otherwise
    invisible here until the first Postgres ``drop_constraint`` misses it. FKs also carry
    their ``ON DELETE``, which ADR-0012 rule 1 pins for ``categories.parent_id``.

    Indexes come from the DDL in ``sqlite_master``, not ``get_indexes()``: SQLite reflection
    drops expression indexes (``uq_peer_contacts_active_user_name``) and keeps no partial
    ``WHERE``, so neither would be compared. The DDL carries columns, expressions, uniqueness
    and the predicate (ADR-0001 rule 7) in one string. ``WITHOUT ROWID`` is read from the
    table DDL for the same reason.

    Skips the ``alembic_version`` bookkeeping table — present only on the
    migration side, would always cause a spurious diff.
    """
    insp = inspect(engine)
    with engine.connect() as conn:
        index_ddl = conn.execute(
            text(
                "SELECT tbl_name, name, sql FROM sqlite_master"
                " WHERE type = 'index' AND sql IS NOT NULL"
            )
        ).all()
        table_ddl = dict(
            conn.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'table'")).all()
        )
    out: dict[str, dict] = {}
    for t in sorted(insp.get_table_names()):
        if t == "alembic_version":
            continue
        out[t] = {
            # ``default`` is the DB-side DEFAULT clause as introspected (a SQL string, e.g.
            # ``"'INR'"`` or ``CURRENT_TIMESTAMP``), not the Python-side ORM default — which is
            # invisible to the DB and therefore not a parity concern. Included because five
            # columns drifted here: the migration declared a server_default the model did not.
            "cols": {
                c["name"]: (str(c["type"]), bool(c["nullable"]), c.get("default"))
                for c in insp.get_columns(t)
            },
            "uqs": sorted(
                (u["name"] or "", tuple(u["column_names"])) for u in insp.get_unique_constraints(t)
            ),
            "ixs": sorted(
                (name, _normalized_ddl(sql)) for table, name, sql in index_ddl if table == t
            ),
            "without_rowid": "WITHOUT ROWID" in table_ddl[t].upper(),
            "fks": sorted(
                (
                    f["name"] or "",  # unnamed reflects as None, unsortable beside a str
                    tuple(f["constrained_columns"]),
                    f["referred_table"],
                    tuple(f["referred_columns"]),
                    # ADR-0012 rule 1: CASCADE vs NO ACTION is schema, so it must match too.
                    f.get("options", {}).get("ondelete") or "",
                )
                for f in insp.get_foreign_keys(t)
            ),
            "pks": tuple(insp.get_pk_constraint(t)["constrained_columns"]),
        }
    return out


def _normalized_ddl(sql: str) -> str:
    """DDL with quoting, case and whitespace evened out, so a batch-rebuilt table's quoted
    identifiers don't read as drift against a freshly created one."""
    return " ".join(sql.replace('"', "").lower().split())


def _check_constraints(engine: object) -> dict[str, list[tuple[str | None, str]]]:
    """Introspect each table's CHECK constraints as sorted ``(name, clause text)`` pairs.

    Whitespace in the clause is collapsed so a reformatted-but-equivalent constraint doesn't
    read as drift; everything else — the name, the column, the vocabulary — must match
    verbatim. Sorted because declaration order is not a portability guarantee.
    """
    insp = inspect(engine)  # type: ignore[arg-type]
    out: dict[str, list[tuple[str | None, str]]] = {}
    for t in sorted(insp.get_table_names()):
        if t == "alembic_version":
            continue
        out[t] = sorted(
            (c.get("name"), " ".join(str(c.get("sqltext")).split()))
            for c in insp.get_check_constraints(t)
        )
    return out


def test_migration_matches_models() -> None:
    eng_migrate = _migration_engine()
    eng_orm = make_engine("sqlite:///:memory:", poolclass=StaticPool)
    try:
        with eng_migrate.begin() as conn:
            command.upgrade(_alembic_cfg(conn), "head")
        Base.metadata.create_all(eng_orm)

        snap_m = _snapshot(eng_migrate)
        snap_o = _snapshot(eng_orm)

        assert set(snap_m) == set(snap_o), f"tables differ: {set(snap_m) ^ set(snap_o)}"
        for t in sorted(snap_m):
            assert snap_m[t] == snap_o[t], (
                f"table {t} differs:\n  migrate: {snap_m[t]}\n  orm:     {snap_o[t]}"
            )

        checks_m = _check_constraints(eng_migrate)
        checks_o = _check_constraints(eng_orm)
        for t in sorted(checks_m):
            assert checks_m[t] == checks_o.get(t), (
                f"table {t} CHECK constraints differ:\n"
                f"  migrate: {checks_m[t]}\n  orm:     {checks_o.get(t)}"
            )

        # A per-table duplicate CHECK name is valid SQLite and invalid Postgres (42710), so
        # SQLite alone cannot catch it — and a count-based comparison never could, since two
        # constraints sharing one name still count as two. fx_rates shipped exactly this.
        for side, checks in (("migrate", checks_m), ("orm", checks_o)):
            for t, constraints in checks.items():
                names = [n for n, _ in constraints]
                assert len(names) == len(set(names)), (
                    f"{side}: table {t} has duplicate CHECK constraint names: {names}"
                )
                # ADR-0001 rule 3: a CHECK carries just its suffix; the naming convention adds
                # the ``ck_<table>_`` prefix, so a hand-written full name renders it twice.
                doubled = [n for n in names if n and n.startswith(f"ck_{t}_ck_")]
                assert doubled == [], f"{side}: table {t} has double-prefixed CHECKs: {doubled}"
    finally:
        eng_migrate.dispose()
        eng_orm.dispose()


def test_revision_ids_fit_alembic_version(alembic_config: Config) -> None:
    """Every revision id fits ``alembic_version.version_num``, a ``VARCHAR(32)``.

    SQLite ignores the width, so only Postgres refuses a longer id, at the
    ``UPDATE alembic_version`` that closes the migration (ADR-0001 keeps Postgres possible).
    """
    script = ScriptDirectory.from_config(alembic_config)
    too_long = [r.revision for r in script.walk_revisions() if len(r.revision) > 32]
    assert too_long == []


def test_v1_user_seeded() -> None:
    eng = _head_engine()
    try:
        session_factory = sessionmaker(bind=eng)
        with session_factory() as s:
            users = list(s.scalars(select(User)))
            assert len(users) == 1
            assert users[0].id == get_settings().v1_user_id
            assert users[0].created_at is not None  # server_default fired on bulk_insert
    finally:
        eng.dispose()


def test_default_categories_seeded() -> None:
    """After ``alembic upgrade head`` the v1 user has the 2-level category taxonomy seeded."""
    eng = _head_engine()
    try:
        session_factory = sessionmaker(bind=eng)
        with session_factory() as s:
            cats = list(
                s.scalars(select(Category).where(Category.user_id == get_settings().v1_user_id))
            )
            active = [c for c in cats if c.archived_at is None]
            parents = [c for c in active if c.parent_id is None]
            children = [c for c in active if c.parent_id is not None]
            assert all(c.is_seeded is True for c in cats)
            assert all(c.created_at is not None for c in cats)

            # The expected shape is read from provisioning.py's taxonomy constants, the one
            # source of truth (ADR-0012 rule 14), never restated here as counts or names.
            taxonomy = [("spend", entry) for entry in _DEFAULT_SPEND_TAXONOMY] + [
                ("income", entry) for entry in _DEFAULT_INCOME_TAXONOMY
            ]
            expected_parents = {(name, kind) for kind, (name, _, _) in taxonomy}
            assert {(c.name, c.kind) for c in parents} == expected_parents
            assert all(c.nature is not None for c in parents if c.kind == "spend")
            assert all(c.nature in (None, "excluded") for c in parents if c.kind == "income")
            assert all(c.icon is not None for c in parents)

            # A per-parent child-NAME set, not just a count — a same-count swap between two
            # siblings (e.g. a typo trading "Coffee & Tea" for something else) would still
            # pass a count.
            parent_ids = {(c.name, c.kind): c.id for c in parents}
            for kind, (name, _, subcategories) in taxonomy:
                pid = parent_ids[(name, kind)]
                assert {c.name for c in children if c.parent_id == pid} == set(subcategories), name
            assert len(children) == sum(len(subs) for _, (_, _, subs) in taxonomy)

            assert [c.name for c in cats if c.archived_at is not None] == []
    finally:
        eng.dispose()


def test_provisioning_matches_migration_seed() -> None:
    """The migration-seeded demo user's ACTIVE categories must equal what
    ``provision_default_categories`` gives a fresh registrant."""
    eng = _head_engine()
    try:
        session_factory = sessionmaker(bind=eng)
        with session_factory() as s:
            migrated_cats = list(
                s.scalars(
                    select(Category).where(
                        Category.user_id == get_settings().v1_user_id,
                        Category.archived_at.is_(None),
                    )
                )
            )
            fresh_user_id = uuid.uuid4()
            provision_default_categories(s, fresh_user_id)
            fresh_cats = list(
                s.scalars(
                    select(Category).where(
                        Category.user_id == fresh_user_id,
                        Category.archived_at.is_(None),
                    )
                )
            )

            migrated_set = {
                (c.name, c.kind, c.parent_id is not None, c.color, c.nature, c.icon)
                for c in migrated_cats
            }
            fresh_set = {
                (c.name, c.kind, c.parent_id is not None, c.color, c.nature, c.icon)
                for c in fresh_cats
            }
            assert migrated_set == fresh_set
    finally:
        eng.dispose()


def test_seed_categories_have_default_color() -> None:
    """Every root parent category carries a default hex color, and every seeded child is
    ``NULL`` (decision #5, ADR-0012 / PRD §F5: a subcategory inherits its parent's hue;
    a seeded subcategory carrying its own hex is drift)."""
    eng = _head_engine()
    try:
        session_factory = sessionmaker(bind=eng)
        with session_factory() as s:
            active = list(
                s.scalars(
                    select(Category).where(
                        Category.user_id == get_settings().v1_user_id,
                        Category.archived_at.is_(None),
                    )
                )
            )
            parents = [c for c in active if c.parent_id is None]
            children = [c for c in active if c.parent_id is not None]

            uncolored = [c.name for c in parents if c.color is None]
            assert not uncolored, f"seeded categories missing a default color: {uncolored}"
            assert all(re.fullmatch(r"#[0-9a-f]{6}", c.color or "") for c in parents)

            colored_children = [c.name for c in children if c.color is not None]
            assert not colored_children, (
                f"seeded subcategories must be color=NULL to inherit the parent's hue, "
                f"but these carry their own: {colored_children}"
            )
    finally:
        eng.dispose()


# The 7 curated index funds the baseline seeds (PRD §F8 view 5), by AMFI scheme code.
_EXPECTED_BENCHMARK_CODES = frozenset(
    {"120716", "143341", "147622", "147625", "147620", "145552", "148381"}
)


def test_benchmarks_seeded() -> None:
    """After ``alembic upgrade head`` the 7-row benchmark catalog exists (global
    reference data, no user_id), with valid numeric scheme codes — a typo'd code
    in the migration fails here, not in prod."""
    eng = _head_engine()
    try:
        session_factory = sessionmaker(bind=eng)
        with session_factory() as s:
            benchmarks = list(s.scalars(select(Benchmark)))
            assert len(benchmarks) == 7
            assert {b.amfi_code for b in benchmarks} == _EXPECTED_BENCHMARK_CODES
            # mfapi/AMFI scheme codes are numeric — guards a fat-fingered seed.
            assert all(b.amfi_code.isdigit() for b in benchmarks)
            assert all(b.kind == "index_fund" for b in benchmarks)
            assert all(b.currency == "INR" for b in benchmarks)
            assert all(b.archived_at is None for b in benchmarks)
            # server_default=now() must have fired during bulk_insert.
            assert all(b.created_at is not None for b in benchmarks)
    finally:
        eng.dispose()


def test_instruments_partial_index_where_clause_preserved() -> None:
    """``uq_instruments_active_user_symbol_currency`` keeps ``archived_at IS NULL`` on both
    dialects and on the migration side.

    Mechanical drift catch (mirrors ``test_partial_index_where_clause_preserved``, which only
    covers ``transactions``): ``test_migration_matches_models`` compares the SQLite index DDL,
    WHERE included, but never renders the Postgres side. The predicate is load-bearing — it's
    what lets a soft-deleted ``(symbol, currency)`` be re-created; dropping it on either side
    would make the unique index reject a re-create after archive."""
    idx = next(
        i
        for i in Instrument.__table__.indexes
        if i.name == "uq_instruments_active_user_symbol_currency"
    )
    rendered_sqlite = str(CreateIndex(idx).compile(dialect=sqlite_dialect.dialect()))
    assert "archived_at IS NULL" in rendered_sqlite, (
        f"model-side sqlite WHERE missing: {rendered_sqlite}"
    )
    rendered_pg = str(CreateIndex(idx).compile(dialect=postgresql_dialect.dialect()))
    assert "archived_at IS NULL" in rendered_pg, f"model-side postgres WHERE missing: {rendered_pg}"

    eng = _head_engine()
    try:
        with eng.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type='index' "
                    "AND name='uq_instruments_active_user_symbol_currency'"
                )
            ).first()
        assert row is not None, (
            "uq_instruments_active_user_symbol_currency missing in sqlite_master"
        )
        assert "archived_at IS NULL" in row[0], (
            f"migration-side partial-index WHERE missing: {row[0]}"
        )
    finally:
        eng.dispose()


def test_partial_index_where_clause_preserved() -> None:
    """``ix_transactions_user_confirmed_date`` keeps ``confirmed_at IS NOT NULL`` on both sides.

    Mechanical drift catch: ``test_migration_matches_models`` compares the
    SQLite index DDL, WHERE included, but never renders the Postgres side.
    Without this test, a contributor could silently drop
    ``postgresql_where=`` from the model and the regular parity pass would
    not catch it — the WHERE clause is load-bearing for the
    board's hot-path query (``WHERE confirmed_at IS NOT NULL`` makes the
    index a partial one, dropping it would make every board read full-scan).
    """
    idx = next(
        i for i in Transaction.__table__.indexes if i.name == "ix_transactions_user_confirmed_date"
    )
    # Check both dialects independently. Dropping either ``sqlite_where=`` or
    # ``postgresql_where=`` on the model side would silently disable the
    # partial-index optimisation on the affected DB; this catches that drift.
    rendered_sqlite = str(CreateIndex(idx).compile(dialect=sqlite_dialect.dialect()))
    assert "confirmed_at IS NOT NULL" in rendered_sqlite, (
        f"model-side sqlite WHERE missing: {rendered_sqlite}"
    )
    rendered_pg = str(CreateIndex(idx).compile(dialect=postgresql_dialect.dialect()))
    assert "confirmed_at IS NOT NULL" in rendered_pg, (
        f"model-side postgres WHERE missing: {rendered_pg}"
    )

    eng = _head_engine()
    try:
        with eng.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='index' "
                    "AND name='ix_transactions_user_confirmed_date'"
                )
            ).first()
        assert row is not None, "ix_transactions_user_confirmed_date missing in sqlite_master"
        assert "confirmed_at IS NOT NULL" in row[0], (
            f"migration-side partial-index WHERE missing: {row[0]}"
        )
    finally:
        eng.dispose()


# A revision that only rebuilds tables: every ``batch_alter_table`` migration does this
# copy, drop and rename under the hood, whatever it changes.
_REBUILD_REVISION = """
from alembic import op

revision = "9999_rebuild"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("accounts", "investment_accounts", "investment_transactions"):
        with op.batch_alter_table(table, recreate="always"):
            pass


def downgrade() -> None:
    pass
"""
_REBUILD_CHECKED_TABLES = (
    "accounts",
    "transactions",
    "investment_accounts",
    "investment_transactions",
    "realised_lots",
)


@pytest.mark.slow
def test_cli_upgrade_with_referencing_data_succeeds(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """Regression: a *populated* DB must survive a batch table rebuild (ADR-0001 rule 4b).

    ``batch_alter_table`` rebuilds a table by copy, drop and rename. With
    ``foreign_keys=ON``, SQLite's implicit row delete during the ``DROP TABLE`` trips every
    child FK once real rows exist. The empty in-memory DBs every other test here uses never
    see it, so it once shipped and only bit a populated dev DB. ``env.py``'s CLI path runs
    migrations with FK OFF; this drives that path (no injected connection) against a
    temp-file DB. It builds the baseline, inserts rows that reference ``accounts``,
    ``investment_accounts`` and ``investment_transactions`` (the self-referential switch
    pair included), then applies a throwaway revision that rebuilds all three, and asserts
    every row survives with its id and every reference still resolves.
    """
    import app.core.config as config_mod

    db_url = f"sqlite:///{(tmp_path / 'reg.db').as_posix()}"
    # Point env.py at the temp DB: it reads get_settings().database_url at exec time, so
    # patching the attribute is enough (v1_user_id keeps its fixed default, which the
    # baseline seeds).
    monkeypatch.setattr(
        config_mod, "get_settings", lambda: config_mod.Settings(database_url=db_url)
    )
    rebuild_dir = tmp_path / "rebuild"
    rebuild_dir.mkdir()
    (rebuild_dir / "9999_rebuild.py").write_text(_REBUILD_REVISION)

    def _cli_cfg() -> Config:
        # No attributes["connection"] → env builds its own engine (the CLI path under
        # test, which installs the FK-OFF listener).
        cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
        locations = (BACKEND_ROOT / "alembic" / "versions", rebuild_dir)
        cfg.set_main_option("version_locations", os.pathsep.join(map(str, locations)))
        return cfg

    command.upgrade(_cli_cfg(), "0001_baseline")

    # Raw SQL keeps the rows independent of the ORM. uuid is stored as 32-char hex
    # (SQLAlchemy Uuid on SQLite); units are scaled 1e8 and FX 1e6.
    uid = uuid.UUID("00000000-0000-0000-0000-000000000001").hex
    seed = make_engine(db_url)
    try:
        with seed.begin() as conn:

            def insert(table: str, **values: object) -> int:
                cols = ", ".join(values)
                params = ", ".join(f":{c}" for c in values)
                sql = f"INSERT INTO {table} (user_id, {cols}) VALUES (:user_id, {params})"
                conn.execute(text(sql), {"user_id": uid, **values})
                return conn.execute(text("SELECT last_insert_rowid()")).scalar_one()

            account = insert("accounts", name="Axis CC", type="credit_card")
            insert(
                "transactions",
                account_id=account,
                date="2025-01-10",
                amount_paise=-5000,
                transaction_type="spend",
                merchant_normalized="amazon",
                fingerprint="fp-spend-1",
                source="manual",
            )
            folio = insert(
                "investment_accounts",
                name="Reg Folio",
                account_type="mf_folio",
                provider="cams",
                external_account_ref="REG1",
            )
            fund = insert(
                "instruments",
                symbol="INF209K01YV4",
                name="Reg Fund",
                asset_class="indian_mf",
                currency="INR",
                exchange="MFCentral",
            )

            def trade(day: str, kind: str) -> int:
                return insert(
                    "investment_transactions",
                    account_id=folio,
                    instrument_id=fund,
                    date=day,
                    transaction_type=kind,
                    units=10_000_000_000,
                    amount_native_paise=100_000,
                    fx_rate_to_inr=1_000_000,
                )

            buy = trade("2025-01-15", "buy")
            switch_out = trade("2025-02-01", "switch_out")
            switch_in = trade("2025-02-01", "switch_in")
            for row, pair in ((switch_out, switch_in), (switch_in, switch_out)):
                conn.execute(
                    text("UPDATE investment_transactions SET pair_id = :p WHERE id = :i"),
                    {"p": pair, "i": row},
                )
            insert(
                "realised_lots",
                account_id=folio,
                sell_txn_id=switch_out,
                buy_txn_id=buy,
                units=10_000_000_000,
                cost_native_paise=100_000,
                proceeds_native_paise=100_000,
                sell_fees_native_paise=0,
                buy_date="2025-01-15",
                sell_date="2025-02-01",
                kind="fifo",
            )
            before = {
                t: conn.execute(text(f"SELECT * FROM {t} ORDER BY id")).all()
                for t in _REBUILD_CHECKED_TABLES
            }
    finally:
        seed.dispose()

    # The rebuild this test exists to cover.
    command.upgrade(_cli_cfg(), "9999_rebuild")

    check = make_engine(db_url)
    try:
        with check.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).all() == [
                ("9999_rebuild",)
            ]
            after = {
                t: conn.execute(text(f"SELECT * FROM {t} ORDER BY id")).all()
                for t in _REBUILD_CHECKED_TABLES
            }
            assert after == before
            assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        check.dispose()


def test_transaction_labels_timestamps_have_server_default() -> None:
    """A bare ``INSERT INTO transaction_labels`` (no created_at/updated_at) must
    succeed against the *migrated* schema.

    ``TimestampMixin`` now carries a Python-side default too
    (``base.utcnow_default``), so the ORM path — ``set_labels_on_transaction``'s
    ``session.add(TransactionLabel(...))`` — is covered either way. This test
    deliberately uses raw ``text()`` SQL, which bypasses the ORM entirely, so it
    guards the one thing the Python default cannot: that the migration stamps
    ``server_default=now()`` for inserts that never touch SQLAlchemy's mapper.
    ``_snapshot`` does now compare DB-side defaults, so a dropped default is caught
    twice over — but only this test says *why* it must not be dropped.
    FK ON (make_engine default) → seed real parent rows.
    """
    eng = _head_engine()
    try:
        uid_hex = get_settings().v1_user_id.hex  # the baseline seeds this user
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO accounts (user_id, name, type) VALUES (:u, 'Acc', 'bank')"
                ).bindparams(u=uid_hex)
            )
            acct_id = conn.execute(text("SELECT id FROM accounts WHERE name='Acc'")).scalar()
            conn.execute(
                text(
                    "INSERT INTO transactions "
                    "(user_id, account_id, date, amount_paise, transaction_type, "
                    " merchant_normalized, fingerprint, source) "
                    "VALUES (:u, :a, '2026-01-01', -100, 'spend', 'm', 'fp-tl', 'manual')"
                ).bindparams(u=uid_hex, a=acct_id)
            )
            txn_id = conn.execute(
                text("SELECT id FROM transactions WHERE fingerprint='fp-tl'")
            ).scalar()
            conn.execute(
                text("INSERT INTO labels (user_id, name) VALUES (:u, 'x')").bindparams(u=uid_hex)
            )
            lbl_id = conn.execute(text("SELECT id FROM labels WHERE name='x'")).scalar()

            # The bare insert under test — no timestamps supplied.
            conn.execute(
                text(
                    "INSERT INTO transaction_labels (transaction_id, label_id, user_id) "
                    "VALUES (:t, :l, :u)"
                ).bindparams(t=txn_id, l=lbl_id, u=uid_hex)
            )
            row = conn.execute(
                text("SELECT created_at, updated_at FROM transaction_labels")
            ).first()

        assert row is not None
        assert row[0] is not None and row[1] is not None
    finally:
        eng.dispose()


def test_merchant_dictionary_matches_migration_seed() -> None:
    """Sibling to ``test_provisioning_matches_migration_seed``: the migration-seeded v1 user's
    ``is_seeded`` aliases + ``hit_count=0`` map rows must equal what ``_MERCHANT_DICTIONARY``
    implies, keeping the baseline's frozen literal and ``provisioning.py``'s tuple mutually
    guarding (Phase A5 trap 6) instead of registrants silently diverging from the demo user.
    """
    eng = _head_engine()
    try:
        session_factory = sessionmaker(bind=eng)
        with session_factory() as s:
            v1 = get_settings().v1_user_id
            cats = {
                c.name: c.id
                for c in s.scalars(
                    select(Category).where(Category.user_id == v1, Category.archived_at.is_(None))
                )
            }
            aliases = {
                (a.pattern, a.canonical)
                for a in s.scalars(
                    select(MerchantAlias).where(
                        MerchantAlias.user_id == v1, MerchantAlias.is_seeded.is_(True)
                    )
                )
            }
            zero_hit_rows = {
                (m.merchant_normalized, m.category_id)
                for m in s.scalars(
                    select(MerchantTagMap).where(
                        MerchantTagMap.user_id == v1, MerchantTagMap.hit_count == 0
                    )
                )
            }
        expected_aliases = {(p, c) for p, c, _ in _MERCHANT_DICTIONARY}
        expected_map = {(c, cats[name]) for _, c, name in _MERCHANT_DICTIONARY}
        assert aliases == expected_aliases
        assert zero_hit_rows == expected_map
    finally:
        eng.dispose()
