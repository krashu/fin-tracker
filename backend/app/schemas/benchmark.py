"""Benchmark request/response schemas (PRD §F8 view 5).

``BenchmarkRead`` is the picker list for ``GET /benchmarks`` (the frontend renders
whatever this returns — no scheme codes hardcoded client-side).
"""

from __future__ import annotations

from datetime import date as date_t

from pydantic import BaseModel, ConfigDict

from app.models.account import CurrencyStr
from app.models.benchmark import BenchmarkKindStr


class BenchmarkRead(BaseModel):
    """One curated index fund the user can compare against."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    kind: BenchmarkKindStr
    amfi_code: str
    currency: CurrencyStr
    inception_date: date_t | None
