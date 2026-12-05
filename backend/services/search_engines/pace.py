"""Shared per-host spacing.

Each replica has its own throttle. That is not enough: four Yahoo replicas would
still open Yahoo at the same moment. This gate is one clock per host, so a
search rotates across engines instead of emptying the first one.
"""

from __future__ import annotations

import threading

from backend.services.search_engines.base import Throttle

_lock = threading.Lock()
_gates: dict[str, Throttle] = {}


def host_wait(backend: str, interval: float) -> None:
    """Block until this host's minimum gap has elapsed. No-op for a zero interval."""
    gap = max(0.0, float(interval or 0.0))
    if gap <= 0 or not backend:
        return
    with _lock:
        gate = _gates.get(backend)
        if gate is None or gate.min_interval != gap:
            gate = Throttle(gap)
            _gates[backend] = gate
    gate.wait()


def reset() -> None:
    with _lock:
        _gates.clear()
