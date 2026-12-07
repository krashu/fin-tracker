"""API tests for the benchmark routes (PRD §F8 view 5).

* ``GET /api/v1/benchmarks`` — active-only, id-ascending, ``BenchmarkRead`` shape.

Benchmarks are global reference data (no user scoping), so there are no ownership tests.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Benchmark, User

_LIST_URL = "/api/v1/benchmarks"


def test_list_benchmarks_active_only_id_ordered(
    client: TestClient, seeded_user: User, session: Session
) -> None:
    # Insert order fixes ids: active1 (1), archived (2), active2 (3).
    session.add_all(
        [
            Benchmark(name="Nifty 50 Index", kind="index_fund", amfi_code="120716", currency="INR"),
            Benchmark(
                name="Retired Index",
                kind="index_fund",
                amfi_code="999999",
                currency="INR",
                archived_at=datetime.now(UTC),
            ),
            Benchmark(name="Sensex Index", kind="index_fund", amfi_code="119063", currency="INR"),
        ]
    )
    session.commit()

    resp = client.get(_LIST_URL)
    assert resp.status_code == 200
    body = resp.json()
    # Archived excluded; remaining are id-ascending.
    assert [b["name"] for b in body] == ["Nifty 50 Index", "Sensex Index"]
    assert set(body[0].keys()) == {
        "id",
        "name",
        "kind",
        "amfi_code",
        "currency",
        "inception_date",
    }


def test_list_benchmarks_empty(client: TestClient, seeded_user: User) -> None:
    resp = client.get(_LIST_URL)
    assert resp.status_code == 200
    assert resp.json() == []
