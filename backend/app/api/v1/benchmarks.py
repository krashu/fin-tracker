"""Benchmark routes (PRD §F8 view 5).

* ``GET /api/v1/benchmarks`` — list active (non-archived) benchmarks; the picker's
  only source (the frontend renders whatever this returns, no codes hardcoded client-side).

Benchmarks are global reference data (not per-user), so the read is public. The catalog is
migration-seeded and read-only in v1 (no CRUD), so this is the whole surface. Their closing
prices live in the shared price store under ``AMFI:<scheme code>`` (ADR-0022).
"""

from __future__ import annotations

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import SessionDep
from app.models import Benchmark
from app.schemas import BenchmarkRead

router = APIRouter(prefix="/benchmarks", tags=["benchmarks"])


@router.get("", response_model=list[BenchmarkRead])
def list_benchmarks(session: SessionDep) -> list[Benchmark]:
    stmt = select(Benchmark).where(Benchmark.archived_at.is_(None)).order_by(Benchmark.id.asc())
    return list(session.scalars(stmt))
