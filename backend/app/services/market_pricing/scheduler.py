"""When the price sync runs (ADR-0022 rule 14): the daily slot, a boot catch-up, nudges and
manual refreshes, all on one in-process loop.

:func:`latest_slot` and :func:`next_slot` are the slot arithmetic. :class:`PriceScheduler` is
the loop the app lifespan runs as a task. Each run goes to a worker thread through ``run``
(``sync_prices``), whose own lock keeps runs single-flight (rule 13); this loop makes sure a
trigger that arrives during a run causes one more run after it. Route handlers call
:meth:`PriceScheduler.request` from the threadpool, so it only sets a flag under a lock and
wakes the loop.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.db import SessionLocal
from app.core.log_config import get_logger
from app.models.market_pricing import PriceSyncRun, PriceSyncTriggerStr

from .sessions import as_utc
from .sync import SyncResult, sync_prices

logger = get_logger(__name__)

SchedulerMode = Literal["auto", "manual"]
Request = Literal["manual", "nudge"]

# Longest single wait. The loop still wakes on a request or a stop; this only bounds the drift
# of a monotonic timer that does not tick while a laptop sleeps.
_MAX_WAIT_SECS = 300.0


def _naive(instant: datetime) -> datetime:
    return as_utc(instant).replace(tzinfo=None)


def latest_slot(now_utc: datetime, at: time) -> datetime:
    """The newest slot at or before ``now_utc``, as naive UTC. ``at`` is an IST wall-clock time.

    A naive ``now_utc`` counts as UTC.
    """
    local = as_utc(now_utc).astimezone(clock.BUSINESS_TZ)
    today = datetime.combine(local.date(), at, tzinfo=clock.BUSINESS_TZ)
    slot = today if local >= today else today - timedelta(days=1)
    return _naive(slot)


def next_slot(now_utc: datetime, at: time) -> datetime:
    """The first slot after ``now_utc``, as naive UTC: one day after :func:`latest_slot`."""
    return latest_slot(now_utc, at) + timedelta(days=1)


class SyncRunner(Protocol):
    def __call__(
        self, *, trigger: PriceSyncTriggerStr, stop: threading.Event | None = None
    ) -> SyncResult: ...


@dataclass(frozen=True, slots=True)
class SchedulerState:
    running: bool
    next_slot_at: datetime | None  # naive UTC; auto mode only
    refresh_available_at: datetime | None  # naive UTC; end of the manual cooldown


class PriceScheduler:
    """One per process. ``auto`` runs at boot (when a slot was missed), at each slot, after a
    nudge and 15 minutes after a capped run; ``manual`` runs only on ``request("manual")``."""

    def __init__(
        self,
        *,
        mode: SchedulerMode,
        refresh_at: time,
        run: SyncRunner = sync_prices,
        session_factory: Callable[[], AbstractContextManager[Session]] = SessionLocal,
        now: Callable[[], datetime] = clock.utcnow,
        boot_delay: float = 5.0,
        follow_up_delay: float = 900.0,
        cooldown: float = 600.0,
    ) -> None:
        self.mode = mode
        self._refresh_at = refresh_at
        self._run_sync = run
        self._session_factory = session_factory
        self._now = now
        self._boot_delay = boot_delay
        self._follow_up_delay = timedelta(seconds=follow_up_delay)
        self._cooldown = timedelta(seconds=cooldown)

        self._lock = threading.Lock()  # guards the fields below
        self._pending: set[Request] = set()
        self._running = False
        # Auto mode owes a boot decision until serve() makes it: from construction, so a page
        # that reads the status in the boot delay still polls and sees the run end.
        self._boot_pending = mode == "auto"
        self._ended = False  # serve() has returned: nothing will run any more
        self._cooldown_until: datetime | None = None
        self._follow_up_at: datetime | None = None

        self._stop = threading.Event()  # handed to every run
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._served_slot: datetime | None = None

    # -- called from any thread ---------------------------------------------

    def request(self, trigger: Request) -> None:
        """Ask for a run. A nudge is ignored in ``manual`` mode. Never blocks."""
        if trigger == "nudge" and self.mode != "auto":
            return
        with self._lock:
            self._pending.add(trigger)
        self._wake_loop()

    def try_manual(self) -> float | None:
        """Accept a manual refresh and start the cooldown (``None``), or give the seconds left."""
        now = _naive(self._now())
        with self._lock:
            if self._cooldown_until is not None and now < self._cooldown_until:
                return (self._cooldown_until - now).total_seconds()
            self._cooldown_until = now + self._cooldown
        return None

    def state(self) -> SchedulerState:
        """``running`` is true from the moment a run is owed (the boot decision, or a requested
        run not yet started) until it ends, so a client that sees it false knows nothing is
        coming."""
        now = _naive(self._now())
        with self._lock:
            until = self._cooldown_until
            running = not self._ended and (
                self._running or self._boot_pending or bool(self._pending)
            )
        return SchedulerState(
            running=running,
            next_slot_at=next_slot(now, self._refresh_at) if self.mode == "auto" else None,
            refresh_available_at=until if until is not None and until > now else None,
        )

    def stop(self) -> None:
        """Tell the current run to stop between keys, and end :meth:`serve`."""
        self._stop.set()
        self._wake_loop()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def _wake_loop(self) -> None:
        loop, wake = self._loop, self._wake
        if loop is None or wake is None:
            return  # serve() has not started: it reads the flags when it does
        with suppress(RuntimeError):  # the loop is closed: nothing left to wake
            loop.call_soon_threadsafe(wake.set)

    # -- the loop -----------------------------------------------------------

    async def serve(self) -> None:
        """Run until :meth:`stop`. Started as a task by the app lifespan."""
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        logger.info("price_scheduler_started", mode=self.mode)
        try:
            if self.mode == "auto":
                await self._boot()
            while not self._stop.is_set():
                self._wake.clear()  # before the checks, so a request in between is not lost
                trigger = self._take_trigger()
                if trigger is not None:
                    await self._run(trigger)
                    continue
                await self._wait(self._seconds_until_due())
        finally:
            with self._lock:
                self._boot_pending = False
                self._ended = True
            logger.info("price_scheduler_stopped")

    async def _boot(self) -> None:
        await self._wait_for_stop(self._boot_delay)
        if self._stop.is_set():
            return
        latest = latest_slot(self._now(), self._refresh_at)
        self._served_slot = latest
        try:
            caught_up = await asyncio.to_thread(self._caught_up, latest)
        except Exception:
            # Not knowing is not a reason to end the loop: run, as if nothing had been done.
            logger.warning("price_boot_catch_up_check_failed", exc_info=True)
            caught_up = False
        if caught_up:
            with self._lock:
                self._boot_pending = False
            logger.info("price_boot_skipped_caught_up", latest_slot=latest.isoformat())
            return
        await self._run("boot")

    def _caught_up(self, latest: datetime) -> bool:
        """Whether a good run started at or after the latest slot.

        A nudge run does not count: it fetches only keys never fetched and skips FX, so it can
        end ``ok`` having done none of what a boot catch-up is for.
        """
        with self._session_factory() as session:
            found = session.scalar(
                select(PriceSyncRun.id)
                .where(
                    PriceSyncRun.outcome == "ok",
                    PriceSyncRun.trigger != "nudge",
                    PriceSyncRun.started_at >= latest,
                )
                .limit(1)
            )
        return found is not None

    def _take_trigger(self) -> PriceSyncTriggerStr | None:
        """The next run to make, in order: manual, nudge, slot, follow-up."""
        with self._lock:
            for trigger in ("manual", "nudge"):
                if trigger in self._pending:
                    self._pending.discard(trigger)
                    self._running = True  # no gap in state().running between pending and run
                    return trigger
            if self.mode != "auto":
                return None
            now = _naive(self._now())
            latest = latest_slot(now, self._refresh_at)
            if self._served_slot is None or latest > self._served_slot:
                self._served_slot = latest
                return "slot"
            if self._follow_up_at is not None and now >= self._follow_up_at:
                self._follow_up_at = None
                return "follow_up"
        return None

    def _seconds_until_due(self) -> float | None:
        now = _naive(self._now())
        due: list[datetime] = []
        if self.mode == "auto":
            due.append(next_slot(now, self._refresh_at))
        with self._lock:
            if self._follow_up_at is not None:
                due.append(self._follow_up_at)
        if not due:
            return None
        return max(0.0, (min(due) - now).total_seconds())

    async def _run(self, trigger: PriceSyncTriggerStr) -> None:
        with self._lock:
            self._running = True
            self._boot_pending = False
        try:
            result = await asyncio.to_thread(self._run_sync, trigger=trigger, stop=self._stop)
        except Exception:
            logger.exception("price_scheduler_run_failed", trigger=trigger)
            return
        finally:
            with self._lock:
                self._running = False
        if self.mode == "auto":
            with self._lock:
                self._follow_up_at = (
                    _naive(self._now()) + self._follow_up_delay if result.capped else None
                )

    async def _wait(self, seconds: float | None) -> None:
        """Sleep until a wake or ``seconds`` pass (forever when ``None``)."""
        assert self._wake is not None
        timeout = _MAX_WAIT_SECS if seconds is None else min(seconds, _MAX_WAIT_SECS)
        with suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout)

    async def _wait_for_stop(self, seconds: float) -> None:
        """Sleep ``seconds``, ending early only on :meth:`stop` (a request keeps its flag)."""
        assert self._loop is not None
        deadline = self._loop.time() + seconds
        while not self._stop.is_set():
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                return
            await self._wait(remaining)
            assert self._wake is not None
            self._wake.clear()
