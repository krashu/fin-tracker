"""The prices version: a process-wide count of commits that wrote a price or FX row.

ADR-0022 rule 16. Analytics cache keys include it, so a sync that stores a new close makes the next
read compute again instead of serving a series built from the old prices. It lives apart from the
sync engine so readers can import it without importing the fetch code.
"""

from __future__ import annotations

import threading

_VERSION_LOCK = threading.Lock()
_PRICES_VERSION = 0


def prices_version() -> int:
    """Counts commits that wrote a price or FX row. Analytics cache keys include it (rule 16)."""
    with _VERSION_LOCK:
        return _PRICES_VERSION


def bump_prices_version() -> None:
    global _PRICES_VERSION
    with _VERSION_LOCK:
        _PRICES_VERSION += 1
