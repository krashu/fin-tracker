"""Test doubles for the market pricing sync: a controllable clock and a scripted provider."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.services.market_pricing import (
    FetchResult,
    InstrumentNotFound,
    PricePoint,
    SplitEvent,
    Valuation,
)


class SimClock:
    def __init__(self, start: datetime = datetime(2026, 11, 20, 6, 0, 0)):
        self.now = start
        self.mono = 1000.0
        self.slept: list[float] = []
        self.on_sleep: Callable[[], None] | None = None  # runs at the start of every sleep

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, seconds: float, stop: threading.Event | None = None) -> None:
        if self.on_sleep is not None:
            self.on_sleep()
        self.slept.append(seconds)
        self.advance(seconds=seconds)

    def advance(self, **kwargs) -> None:
        delta = timedelta(**kwargs)
        self.now += delta
        self.mono += delta.total_seconds()


class FakeProvider:
    def __init__(self, name: str):
        self.name = name
        self.series: dict[str, list[PricePoint]] = {}
        self.splits: dict[str, list[SplitEvent]] = {}
        self.failures: dict[str, list[Exception]] = {}
        self.calls: list[tuple[str, date | None]] = []

    def fetch_history(self, symbol: str, start: date | None = None) -> FetchResult:
        self.calls.append((symbol, start))
        queue = self.failures.get(symbol) or self.failures.get("*")
        if queue:
            raise queue.pop(0)
        if symbol not in self.series:
            raise InstrumentNotFound(f"unknown symbol {symbol}")
        points = [p for p in self.series[symbol] if start is None or p.day >= start]
        return FetchResult(points=points, splits=list(self.splits.get(symbol, [])))


class StubValuer:
    """A ``Valuer`` for TWR maths: INR closes by instrument id, carried forward day to day.

    A day before an instrument's first close, or an unknown instrument, has no value.
    """

    def __init__(self, closes: dict[int, dict[date, Decimal | int | str]]):
        self._closes = {
            iid: sorted((d, Decimal(str(p))) for d, p in series.items())
            for iid, series in closes.items()
        }

    def value_on(self, instrument_id: int, day: date) -> Valuation | None:
        found = None
        for d, price in self._closes.get(instrument_id, []):
            if d > day:
                break
            found = (d, price)
        if found is None:
            return None
        return Valuation(found[1], "INR", Decimal(1), "market", found[0])
