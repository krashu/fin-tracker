"""Per-host pacing (ADR-0022 rule 11).

At most one request per host every ``min_interval_s`` plus a random jitter. The sync runs one
key at a time, so concurrency per host is always 1. Pacing lives in memory and has no
database access. A 429/403 or a network failure stops the host inside the sync run, not here.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HostPolicy:
    """Pacing for one upstream host."""

    min_interval_s: float = 2.0  # minimum gap between two requests
    jitter_s: float = 1.0  # extra random gap, 0..jitter_s


def default_host_policies() -> dict[str, HostPolicy]:
    return {
        "mfapi": HostPolicy(min_interval_s=1.5, jitter_s=1.0),
        "yahoo": HostPolicy(min_interval_s=2.5, jitter_s=1.5),
        # One request a day in normal operation; the gap only guards retries.
        "amfi": HostPolicy(min_interval_s=30.0, jitter_s=0.0),
    }


def _sleep_unless_stopped(seconds: float, stop: threading.Event | None) -> None:
    """Sleep ``seconds``, or less when ``stop`` is set meanwhile."""
    if stop is None:
        time.sleep(seconds)
    else:
        stop.wait(seconds)


class HostGate:
    def __init__(
        self,
        policies: Mapping[str, HostPolicy] | None = None,
        *,
        default: HostPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float, threading.Event | None], None] = _sleep_unless_stopped,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._policies = dict(policies or {})
        self._default = default or HostPolicy()
        self._monotonic = monotonic
        self._sleep = sleep
        self._rng = rng
        self._next_slot: dict[str, float] = {}
        self._lock = threading.Lock()

    def policy(self, host: str) -> HostPolicy:
        return self._policies.get(host, self._default)

    def wait_turn(self, host: str, stop: threading.Event | None = None) -> float:
        """Block until this host may be called again, or until ``stop`` is set.

        Returns the seconds the turn was due in. The caller checks ``stop`` afterwards and
        skips its request when set: the wait may have ended early.
        """
        policy = self.policy(host)
        with self._lock:
            now = self._monotonic()
            slot = max(now, self._next_slot.get(host, now))
            gap = policy.min_interval_s + self._rng() * policy.jitter_s
            self._next_slot[host] = slot + gap
        wait = slot - now
        if wait > 0:
            self._sleep(wait, stop)
        return max(0.0, wait)

    def seconds_until_slot(self, host: str) -> float:
        """How long ``wait_turn(host)`` would sleep right now."""
        with self._lock:
            now = self._monotonic()
            return max(0.0, self._next_slot.get(host, now) - now)
