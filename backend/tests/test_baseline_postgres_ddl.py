"""The baseline's Postgres DDL has every model FK, none before the table and unique key it targets.

SQLite doesn't check an FK's target at DDL time; Postgres does, and rejects an FK whose referenced
columns carry no unique key yet. The baseline adds some FKs on Postgres only, so the SQLite parity
test can't see one go missing there. No Postgres runs in this suite, so this renders the baseline's
``upgrade()`` as Postgres SQL offline and replays it in order. Seed rows are DML and are skipped.
"""

from __future__ import annotations

import importlib.util
import io
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations

# app.models, not app.models.base: importing the package registers every table on the metadata.
from app.models import Base

BASELINE = Path(__file__).parent.parent / "alembic" / "versions" / "0001_baseline.py"

_CREATE_TABLE = re.compile(r"^CREATE TABLE (\w+) \(", re.S)
_ALTER_TABLE = re.compile(r"^ALTER TABLE (\w+) ADD ", re.S)
_UNIQUE_INDEX = re.compile(r"^CREATE UNIQUE INDEX \w+ ON (\w+) \(([^)]*)\)(.*)$", re.S)
_KEY = re.compile(r"\b(?:PRIMARY KEY|UNIQUE) \(([^)]*)\)")
_FK = re.compile(r"CONSTRAINT (\w+) FOREIGN KEY\s*\([^)]*\) REFERENCES (\w+) \(([^)]*)\)")


def _cols(text: str) -> frozenset[str]:
    return frozenset(c.strip().strip('"') for c in text.split(","))


def _render_postgres_ddl(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    spec = importlib.util.spec_from_file_location("baseline_0001", BASELINE)
    assert spec and spec.loader
    baseline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(baseline)

    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buf, "target_metadata": Base.metadata},
    )
    # Offline mode has no connection: the baseline only reads the dialect off it, and the seed
    # (the one thing that executes) is DML that FK ordering doesn't depend on.
    monkeypatch.setattr(Operations, "get_bind", lambda self: SimpleNamespace(dialect=ctx.dialect))
    monkeypatch.setattr(baseline, "_seed", lambda bind: None)
    with Operations.context(ctx):
        baseline.upgrade()
    return [s.strip() for s in buf.getvalue().split(";") if s.strip()]


def test_every_fk_targets_an_existing_table_and_unique_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tables: set[str] = set()
    keys: dict[str, set[frozenset[str]]] = {}
    problems: list[str] = []

    for stmt in _render_postgres_ddl(monkeypatch):
        if m := _UNIQUE_INDEX.match(stmt):
            if "WHERE" not in m.group(3):  # a partial unique index can't back an FK
                keys.setdefault(m.group(1), set()).add(_cols(m.group(2)))
            continue
        table_match = _CREATE_TABLE.match(stmt) or _ALTER_TABLE.match(stmt)
        if not table_match:
            continue
        table = table_match.group(1)
        if stmt.startswith("CREATE TABLE"):
            # Postgres lets an FK in CREATE TABLE target a key declared in the same statement.
            tables.add(table)
            keys.setdefault(table, set()).update(_cols(k) for k in _KEY.findall(stmt))
        for name, target, ref_cols in _FK.findall(stmt):
            if target not in tables:
                problems.append(f"{name}: table {target} not created yet")
            elif _cols(ref_cols) not in keys.get(target, set()):
                problems.append(f"{name}: no unique key on {target} ({ref_cols}) yet")

    assert tables, "rendered no CREATE TABLE; the DDL parsing is broken"
    assert not problems, "\n".join(problems)


def test_postgres_has_every_model_fk(monkeypatch: pytest.MonkeyPatch) -> None:
    rendered = {
        name for stmt in _render_postgres_ddl(monkeypatch) for name, *_ in _FK.findall(stmt)
    }
    declared = {
        str(fk.name)
        for table in Base.metadata.tables.values()
        for fk in table.foreign_key_constraints
    }
    assert rendered == declared, (
        f"missing on Postgres: {sorted(declared - rendered)}; extra: {sorted(rendered - declared)}"
    )
