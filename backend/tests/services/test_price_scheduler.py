"""The price scheduler (ADR-0022 rules 13 and 14): slot arithmetic and the lifespan loop.

``run`` is a fake and every delay is a few milliseconds, so nothing here touches the network.
``NOW`` is Wed 2026-06-24 06:00 UTC (11:30 IST), an hour after that day's 10:30 IST slot.
"""

from __future__ import annotations

import asyncio
import threading
import time as wall
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from typing import Literal

import pytest
import structlog
from sqlalchemy.orm import Session, sessionmaker

from app.models import PriceSyncRun
from app.models.market_pricing import PriceSyncOutcomeStr, PriceSyncTriggerStr
from app.services.market_pricing.scheduler import PriceScheduler, latest_slot, next_slot
from app.services.market_pricing.sync import SyncResult

AT = time(10, 30)  # IST, which is 05:00 UTC
NOW = datetime(2026, 6, 24, 6, 0, tzinfo=UTC)
SLOT_TODAY = datetime(2026, 6, 24, 5, 0)  # naive UTC
SLOT_YESTERDAY = datetime(2026, 6, 23, 5, 0)
SLOT_TOMORROW = datetime(2026, 6, 25, 5, 0)


@pytest.mark.parametrize(
    ("now", "latest", "following"),
    [
        (datetime(2026, 6, 24, 4, 59, tzinfo=UTC), SLOT_YESTERDAY, SLOT_TODAY),  # 10:29 IST
        (datetime(2026, 6, 24, 5, 1, tzinfo=UTC), SLOT_TODAY, SLOT_TOMORROW),  # 10:31 IST
        (datetime(2026, 6, 24, 5, 0, tzinfo=UTC), SLOT_TODAY, SLOT_TOMORROW),  # exactly 10:30
        # 20:00 UTC is already 01:30 IST on the 25th: the IST date, not the UTC date, decides.
        (datetime(2026, 6, 24, 20, 0, tzinfo=UTC), SLOT_TODAY, SLOT_TOMORROW),
        (datetime(2026, 6, 24, 5, 1), SLOT_TODAY, SLOT_TOMORROW),  # naive counts as UTC
    ],
)
def test_latest_and_next_slot(now: datetime, latest: datetime, following: datetime) -> None:
    assert latest_slot(now, AT) == latest
    assert next_slot(now, AT) == following


# ---------------------------------------------------------------------------
# the loop
# ---------------------------------------------------------------------------


class FakeRun:
    """Stands in for ``sync_prices``: records each call, and can block until released."""

    def __init__(self, results: list[SyncResult] | None = None) -> None:
        self.calls: list[PriceSyncTriggerStr] = []
        self.stop_seen: list[threading.Event | None] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.results = results or []

    def __call__(
        self, *, trigger: PriceSyncTriggerStr, stop: threading.Event | None = None
    ) -> SyncResult:
        self.calls.append(trigger)
        self.stop_seen.append(stop)
        self.entered.set()
        self.release.wait(5)
        return self.results.pop(0) if self.results else SyncResult(run_id=1, outcome="ok")


def add_run(
    factory: sessionmaker[Session],
    started_at: datetime,
    outcome: PriceSyncOutcomeStr,
    trigger: PriceSyncTriggerStr = "slot",
) -> None:
    with factory() as session:
        session.add(
            PriceSyncRun(
                trigger=trigger, started_at=started_at, finished_at=started_at, outcome=outcome
            )
        )
        session.commit()


async def eventually(check: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = wall.monotonic() + timeout
    while not check():
        assert wall.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


def make(
    session_factory: sessionmaker[Session],
    run: FakeRun,
    *,
    mode: Literal["auto", "manual"] = "auto",
    now: Callable[[], datetime] = lambda: NOW,
    follow_up_delay: float = 0.05,
    cooldown: float = 600,
) -> PriceScheduler:
    return PriceScheduler(
        mode=mode,
        refresh_at=AT,
        run=run,
        session_factory=session_factory,
        now=now,
        boot_delay=0.01,
        follow_up_delay=follow_up_delay,
        cooldown=cooldown,
    )


def ticking(start: datetime) -> Callable[[], datetime]:
    """A clock that starts at ``start`` (aware UTC) and then runs in real time."""
    began = wall.monotonic()
    return lambda: start + timedelta(seconds=wall.monotonic() - began)


async def settle() -> None:
    await asyncio.sleep(0.15)


@pytest.fixture
def factory(engine) -> sessionmaker[Session]:  # noqa: ANN001 - the services conftest engine
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


async def test_boot_catch_up_runs_when_no_ok_run_since_the_latest_slot(
    factory: sessionmaker[Session],
) -> None:
    add_run(factory, SLOT_YESTERDAY + timedelta(hours=1), "ok")  # before today's slot
    add_run(factory, SLOT_TODAY + timedelta(minutes=10), "failed")  # after it, but not ok
    run = FakeRun()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())

    await eventually(lambda: run.calls == ["boot"])
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_no_catch_up_when_the_last_ok_run_is_after_the_latest_slot(
    factory: sessionmaker[Session],
) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")
    run = FakeRun()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())

    await settle()
    scheduler.stop()
    await asyncio.wait_for(task, 5)
    assert run.calls == []


async def test_a_nudge_during_a_run_triggers_exactly_one_follow_up_run(
    factory: sessionmaker[Session],
) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")
    run = FakeRun()
    run.release.clear()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())
    await settle()

    scheduler.request("manual")
    await eventually(run.entered.is_set)
    scheduler.request("nudge")
    await asyncio.to_thread(scheduler.request, "nudge")
    scheduler.request("nudge")
    assert scheduler.state().running is True
    run.release.set()

    await eventually(lambda: len(run.calls) == 2)
    await settle()
    assert run.calls == ["manual", "nudge"]
    assert scheduler.state().running is False
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_a_capped_run_schedules_a_follow_up(factory: sessionmaker[Session]) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")
    run = FakeRun([SyncResult(run_id=1, outcome="partial", capped=True)])
    scheduler = make(factory, run, now=ticking(NOW))
    task = asyncio.create_task(scheduler.serve())
    await settle()

    scheduler.request("manual")

    await eventually(lambda: run.calls == ["manual", "follow_up"])
    await settle()
    assert run.calls == ["manual", "follow_up"]  # the second run was not capped
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_manual_mode_ignores_nudges_and_runs_only_on_request(
    factory: sessionmaker[Session],
) -> None:
    run = FakeRun([SyncResult(run_id=1, outcome="partial", capped=True)])
    scheduler = make(factory, run, mode="manual")
    task = asyncio.create_task(scheduler.serve())
    await settle()

    scheduler.request("nudge")
    await settle()
    assert run.calls == []  # no boot, no nudge
    assert scheduler.state().next_slot_at is None

    scheduler.request("manual")
    await eventually(lambda: run.calls == ["manual"])
    await settle()
    assert run.calls == ["manual"]  # a capped manual run schedules no follow-up
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_the_slot_runs_when_its_time_passes(factory: sessionmaker[Session]) -> None:
    # Far enough before the slot that a stall under xdist cannot carry the clock past it
    # before the boot check, which would make the expected slot run a boot run.
    start = SLOT_TODAY - timedelta(seconds=1)
    add_run(factory, start - timedelta(minutes=5), "ok")
    run = FakeRun()
    scheduler = make(factory, run, now=ticking(start.replace(tzinfo=UTC)))
    task = asyncio.create_task(scheduler.serve())

    await eventually(lambda: run.calls == ["slot"])
    await settle()
    assert run.calls == ["slot"]
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_a_run_that_raises_does_not_end_the_loop(factory: sessionmaker[Session]) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")

    class Boom(FakeRun):
        def __call__(self, *, trigger, stop=None):  # noqa: ANN001, ANN204
            if not self.calls:
                self.calls.append(trigger)
                raise RuntimeError("boom")
            return super().__call__(trigger=trigger, stop=stop)

    run = Boom()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())
    await settle()

    scheduler.request("manual")
    await eventually(lambda: run.calls == ["manual"])
    scheduler.request("manual")
    await eventually(lambda: run.calls == ["manual", "manual"])
    await eventually(lambda: not scheduler.state().running)
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_stop_ends_serve_and_sets_the_run_stop_event(factory: sessionmaker[Session]) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")

    class UntilStopped(FakeRun):
        def __call__(self, *, trigger, stop=None):  # noqa: ANN001, ANN204
            self.calls.append(trigger)
            self.stop_seen.append(stop)
            self.entered.set()
            assert stop is not None
            assert stop.wait(5), "stop() never set the event"
            return SyncResult(run_id=1, outcome="stopped")

    run = UntilStopped()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())
    await settle()
    scheduler.request("manual")
    await eventually(run.entered.is_set)

    scheduler.stop()

    await asyncio.wait_for(task, 5)
    assert run.stop_seen[0] is not None and run.stop_seen[0].is_set()
    assert run.calls == ["manual"]


async def test_stop_during_the_boot_delay_returns_without_a_run(
    factory: sessionmaker[Session],
) -> None:
    run = FakeRun()
    scheduler = PriceScheduler(
        mode="auto",
        refresh_at=AT,
        run=run,
        session_factory=factory,
        now=lambda: NOW,
        boot_delay=60,
    )
    task = asyncio.create_task(scheduler.serve())
    await asyncio.sleep(0.02)

    scheduler.stop()

    await asyncio.wait_for(task, 5)
    assert run.calls == []


def test_manual_refresh_cooldown(factory: sessionmaker[Session]) -> None:
    clock = [NOW]
    scheduler = make(factory, FakeRun(), now=lambda: clock[0], cooldown=600)
    assert scheduler.state().refresh_available_at is None

    assert scheduler.try_manual() is None  # accepted: the cooldown starts
    clock[0] = NOW + timedelta(seconds=100)
    assert scheduler.try_manual() == pytest.approx(500)
    assert scheduler.state().refresh_available_at == (NOW + timedelta(seconds=600)).replace(
        tzinfo=None
    )

    clock[0] = NOW + timedelta(seconds=600)
    assert scheduler.state().refresh_available_at is None
    assert scheduler.try_manual() is None


def test_state_reports_the_next_slot_in_auto_only(factory: sessionmaker[Session]) -> None:
    assert make(factory, FakeRun()).state().next_slot_at == SLOT_TOMORROW
    assert make(factory, FakeRun(), mode="manual").state().next_slot_at is None


async def test_a_nudge_run_does_not_count_as_catch_up(factory: sessionmaker[Session]) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=10), "partial", trigger="boot")
    # A no-op nudge after the partial boot run ends ``ok`` without fetching anything.
    add_run(factory, SLOT_TODAY + timedelta(minutes=20), "ok", trigger="nudge")
    run = FakeRun()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())

    await eventually(lambda: run.calls == ["boot"])
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_boot_logs_when_it_skips_because_it_is_caught_up(
    factory: sessionmaker[Session],
) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")
    scheduler = make(factory, FakeRun())

    with structlog.testing.capture_logs() as logs:
        task = asyncio.create_task(scheduler.serve())
        await settle()
        scheduler.stop()
        await asyncio.wait_for(task, 5)

    skipped = [e for e in logs if e["event"] == "price_boot_skipped_caught_up"]
    assert len(skipped) == 1


async def test_a_failing_catch_up_check_means_not_caught_up(
    factory: sessionmaker[Session],
) -> None:
    def broken() -> Session:
        raise RuntimeError("database is gone")

    run = FakeRun()
    scheduler = PriceScheduler(
        mode="auto",
        refresh_at=AT,
        run=run,
        session_factory=broken,  # ty: ignore[invalid-argument-type]
        now=lambda: NOW,
        boot_delay=0.01,
    )

    with structlog.testing.capture_logs() as logs:
        task = asyncio.create_task(scheduler.serve())
        await eventually(lambda: run.calls == ["boot"])
        assert not task.done()  # serve() survived the failure and is still looping
        scheduler.stop()
        await asyncio.wait_for(task, 5)

    warned = [e for e in logs if e["event"] == "price_boot_catch_up_check_failed"]
    assert len(warned) == 1
    assert warned[0]["log_level"] == "warning"


# -- state().running covers the boot window and a pending request -------------------


async def test_running_is_true_during_the_boot_window_in_auto_mode(
    factory: sessionmaker[Session],
) -> None:
    run = FakeRun()
    scheduler = PriceScheduler(
        mode="auto",
        refresh_at=AT,
        run=run,
        session_factory=factory,
        now=lambda: NOW,
        boot_delay=60,
    )
    assert scheduler.state().running is True  # built, serve() not started yet
    task = asyncio.create_task(scheduler.serve())
    await asyncio.sleep(0.02)
    assert scheduler.state().running is True  # waiting out the boot delay

    scheduler.stop()
    await asyncio.wait_for(task, 5)
    assert scheduler.state().running is False  # a stopped scheduler is not about to run


async def test_running_goes_false_when_boot_finds_prices_current(
    factory: sessionmaker[Session],
) -> None:
    add_run(factory, SLOT_TODAY + timedelta(minutes=30), "ok")
    scheduler = make(factory, FakeRun())
    task = asyncio.create_task(scheduler.serve())

    await eventually(lambda: not scheduler.state().running)
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_running_stays_true_from_the_boot_window_into_the_boot_run(
    factory: sessionmaker[Session],
) -> None:
    run = FakeRun()
    run.release.clear()
    scheduler = make(factory, run)
    task = asyncio.create_task(scheduler.serve())
    seen: list[bool] = []

    await eventually(lambda: seen.append(scheduler.state().running) or run.entered.is_set())
    assert all(seen)  # never false between the window and the run
    run.release.set()
    await eventually(lambda: not scheduler.state().running)
    scheduler.stop()
    await asyncio.wait_for(task, 5)


def test_running_is_false_when_idle_in_manual_mode(factory: sessionmaker[Session]) -> None:
    scheduler = make(factory, FakeRun(), mode="manual")
    assert scheduler.state().running is False


def test_running_is_true_while_a_request_is_pending(factory: sessionmaker[Session]) -> None:
    scheduler = make(factory, FakeRun(), mode="manual")

    assert scheduler.try_manual() is None  # accepting the click is not yet a request
    assert scheduler.state().running is False
    scheduler.request("manual")

    assert scheduler.state().running is True


async def test_running_covers_a_request_from_pending_to_done(
    factory: sessionmaker[Session],
) -> None:
    run = FakeRun()
    run.release.clear()
    scheduler = make(factory, run, mode="manual")
    task = asyncio.create_task(scheduler.serve())
    await settle()
    assert scheduler.state().running is False

    scheduler.request("manual")
    seen: list[bool] = []
    await eventually(lambda: seen.append(scheduler.state().running) or run.entered.is_set())
    assert all(seen)
    run.release.set()

    await eventually(lambda: not scheduler.state().running)
    assert run.calls == ["manual"]
    scheduler.stop()
    await asyncio.wait_for(task, 5)


async def test_the_manual_cooldown_is_unchanged_by_the_pending_state(
    factory: sessionmaker[Session],
) -> None:
    scheduler = make(factory, FakeRun(), mode="manual", cooldown=600)
    assert scheduler.try_manual() is None
    scheduler.request("manual")

    assert scheduler.state().running is True
    assert scheduler.try_manual() == pytest.approx(600)  # still refused with the cooldown left
    assert scheduler.state().refresh_available_at is not None
