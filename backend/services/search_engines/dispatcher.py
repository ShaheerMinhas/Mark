"""Picks an engine per query and falls back when one starts throttling.

Two jobs. First, *spread*: each engine has its own throttle, so rotating across
five engines raises sustained throughput well above what one engine allows.
Second, *survive*: when an engine rate-limits, it is benched and the query is
retried on the next healthy engine instead of being abandoned.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from typing import Any, Sequence

from backend.observability import log_event
from backend.services.search_engines import health
from backend.services.search_engines.base import (
    SearchOutcome,
    SearchResponse,
)
from backend.services.search_engines.engines import default_engines

logger = logging.getLogger(__name__)


#: Answers in a row with no usable hits before a backend is tried last. Bing-backed
#: endpoints often answer ``site:linkedin.com/in`` with unrelated pages, which the
#: LinkedIn filter turns into an empty answer; trying them first made every query
#: wait out their pacing before reaching an engine that actually returns profiles.
EMPTY_STREAK_DEMOTE = 3

#: Every Nth query ignores demotion, so a backend that recovers is noticed.
PROBE_EVERY = 12

#: Recent share of answers with usable hits, per backend (moving average). The
#: backend that is actually returning profiles is asked first, so each query does
#: not first wait out the pacing of hosts that are answering empty or challenged.
_INITIAL_YIELD = 0.5
_YIELD_WEIGHT = 0.3
#: Below this recent yield a backend is tried after the productive ones.
_QUIET_YIELD = 0.3


def _backend_of(engine: Any) -> str:
    return getattr(engine, "backend", None) or engine.name.split(":", 1)[-1].split("#", 1)[0]


class EngineDispatcher:
    """Round-robins queries across engines, skipping benched ones."""

    def __init__(self, engines: Sequence[Any] | None = None) -> None:
        self._engines: list[Any] = list(engines) if engines is not None else default_engines()
        self._cycle = itertools.cycle(range(len(self._engines))) if self._engines else None
        self._lock = threading.Lock()
        self._empty_streak: dict[str, int] = {}
        self._yield: dict[str, float] = {}
        #: Recent share of answers *without* usable hits (0 for an untried backend).
        self._miss: dict[str, float] = {}
        #: Backends that have returned usable hits during this process.
        self._proven: set[str] = set()
        self._issued = 0

    def _note_answer(self, engine: Any, productive: bool) -> None:
        backend = _backend_of(engine)
        with self._lock:
            self._empty_streak[backend] = 0 if productive else self._empty_streak.get(backend, 0) + 1
            if productive:
                self._proven.add(backend)
            miss = self._miss.get(backend, 0.0)
            self._miss[backend] = miss * (1 - _YIELD_WEIGHT) + (0.0 if productive else 1.0) * _YIELD_WEIGHT
            prior = self._yield.get(backend, _INITIAL_YIELD)
            self._yield[backend] = prior * (1 - _YIELD_WEIGHT) + (1.0 if productive else 0.0) * _YIELD_WEIGHT

    def yield_scores(self) -> dict[str, float]:
        with self._lock:
            return {k: round(v, 2) for k, v in self._yield.items()}

    def demoted(self) -> list[str]:
        with self._lock:
            return sorted(b for b, n in self._empty_streak.items() if n >= EMPTY_STREAK_DEMOTE)

    @property
    def engines(self) -> list[Any]:
        return list(self._engines)

    def engine_names(self) -> list[str]:
        return [engine.name for engine in self._engines]

    def all_cooling(self) -> bool:
        """True when every configured engine is in a cooldown, so another query would only extend it."""
        names = self.engine_names()
        return bool(names) and all(health.is_blocked(name) for name in names)

    def available(self) -> list[Any]:
        return [e for e in self._engines if not health.is_blocked(e.name)]

    def _ordered_for_next_query(self) -> list[Any]:
        """Healthy engines, interleaved by backend so replicas do not burn the budget.

        Email lookups cap ``max_attempts``. If we only walked google#0 then
        google#1, both EMPTY, we never reached yahoo — which often still has
        hits. Interleaving by backend name fixes that without raising the cap.
        """
        if not self._engines:
            return []
        with self._lock:
            start = next(self._cycle) if self._cycle else 0
            self._issued += 1
            probe = self._issued % PROBE_EVERY == 0
            streaks = dict(self._empty_streak)
            yields = dict(self._yield)
            misses = dict(self._miss)
            proven = set(self._proven)
            some_missed = any(value > 0 for value in misses.values())
        count = len(self._engines)
        rotated = [self._engines[(start + offset) % count] for offset in range(count)]
        healthy = [e for e in rotated if not health.is_blocked(e.name)]
        # All benched: fall back to the one that will free up soonest rather than
        # reporting a failure we have not actually observed.
        if not healthy:
            return [min(rotated, key=lambda e: health.retry_after(e.name))]

        buckets: dict[str, list[Any]] = {}
        order: list[str] = []
        for engine in healthy:
            backend = getattr(engine, "backend", None) or engine.name.split(":", 1)[-1].split("#", 1)[0]
            if backend not in buckets:
                buckets[backend] = []
                order.append(backend)
            buckets[backend].append(engine)

        interleaved: list[Any] = []
        while any(buckets.values()):
            for backend in order:
                bucket = buckets.get(backend) or []
                if bucket:
                    interleaved.append(bucket.pop(0))
        if not probe:
            # Stable: backends with a low recent yield, or a run of empty answers,
            # go last; productive ones keep rotating among themselves.
            interleaved.sort(
                key=lambda e: (
                    streaks.get(_backend_of(e), 0) >= EMPTY_STREAK_DEMOTE,
                    yields.get(_backend_of(e), _INITIAL_YIELD) < _QUIET_YIELD,
                    # Tried, and never returned anything, while another backend has.
                    bool(proven) and _backend_of(e) in yields and _backend_of(e) not in proven,
                    # A backend that rarely misses goes ahead of one that misses
                    # half the time; backends with similar miss rates keep rotating.
                    int(misses.get(_backend_of(e), 0.0) / 0.25),
                    # Once some backend has missed, ones that have returned profiles
                    # go ahead of untried ones; those are explored on probe turns
                    # instead of making every parallel query wait out their pacing.
                    some_missed and _backend_of(e) not in proven,
                )
            )
        return interleaved

    def search(
        self,
        query: str,
        *,
        max_results: int = 12,
        page: int = 1,
        max_attempts: int | None = None,
        empty_quorum: int | None = None,
    ) -> SearchResponse:
        """Try healthy engines in rotation until one answers. Never raises.

        ``max_attempts`` caps how many engines a single query may touch. Email
        lookups pass 2 so a miss does not waterfall through the whole replica
        set and stall the batch.
        """
        if not query or not query.strip():
            return SearchResponse(SearchOutcome.EMPTY, detail="blank query")

        candidates = self._ordered_for_next_query()
        logger.debug("event=engine.order engines=%s", ",".join(e.name for e in candidates[:5]))
        if not candidates:
            return SearchResponse(SearchOutcome.ERROR, detail="no_engines_configured")

        last = SearchResponse(SearchOutcome.ERROR, detail="no_engine_attempted")
        empty: SearchResponse | None = None
        attempts = 0
        empties = 0

        for engine in candidates:
            started = time.monotonic()
            response = engine.fetch(query, max_results=max_results, page=page)
            last = response
            attempts += 1
            logger.debug(
                "event=engine.answer engine=%s outcome=%s hits=%d wall_ms=%d",
                engine.name,
                response.outcome.value,
                len(response.hits),
                int((time.monotonic() - started) * 1000),
            )

            if response.outcome == SearchOutcome.OK:
                health.record_success(engine.name)
                self._note_answer(engine, True)
                return response

            if response.outcome == SearchOutcome.EMPTY:
                # The engine answered, so it is healthy, but one engine having no
                # results does not mean the others have none. Keep looking and only
                # report empty if every engine agrees.
                health.record_success(engine.name)
                self._note_answer(engine, False)
                empty = empty or response
                with self._lock:
                    trusted = _backend_of(engine) in self._proven
                if trusted:
                    empties += 1
                if empty_quorum is not None and empties >= empty_quorum:
                    # Enough engines that do return profiles agree there is
                    # nothing; walking the rest of the pool only waits out every
                    # other host's pacing. An empty answer from a backend that has
                    # never returned anything does not count.
                    return empty
            else:
                health.record_failure(engine.name, response.outcome)
                self._note_answer(engine, False)
                log_event(
                    logger,
                    "engine.failed",
                    level=logging.WARNING,
                    engine=engine.name,
                    outcome=response.outcome.value,
                    detail=response.detail,
                    blocked_for=round(health.retry_after(engine.name), 1) or None,
                )

            if max_attempts is not None and attempts >= max_attempts:
                return empty or last

        return empty or last


#: Module-level dispatcher. Tests build their own with stub engines.
dispatcher = EngineDispatcher()
#: Separate clients for email/company lookups so enrichment does not sit behind
#: discovery's per-engine throttle.
email_dispatcher = EngineDispatcher(default_engines(pool="email"))


def search_text(
    query: str,
    *,
    max_results: int = 12,
    page: int = 1,
    ddgs: Any | None = None,
) -> SearchResponse:
    """Run one query across the engine pool.

    ``ddgs`` is accepted for compatibility with the previous single-engine helper
    and is ignored: engines manage their own clients.
    """
    return dispatcher.search(
        query, max_results=max_results, page=page, empty_quorum=DISCOVERY_EMPTY_QUORUM
    )


#: Discovery stops asking once this many engines answered a query with nothing.
DISCOVERY_EMPTY_QUORUM = 2


def email_search_text(
    query: str,
    *,
    max_results: int = 8,
    page: int = 1,
    ddgs: Any | None = None,
) -> SearchResponse:
    """Email harvest: independent pool; try each backend once before giving up.

    Cap stays small so enrichment does not waterfall through every replica, but
    it must cover distinct backends (google/duckduckgo/yahoo) — otherwise an
    EMPTY google replica pair never reaches yahoo.
    """
    backends = {getattr(e, "backend", e.name) for e in email_dispatcher.engines}
    attempts = max(3, len(backends))
    return email_dispatcher.search(
        query, max_results=max_results, page=page, max_attempts=attempts
    )


def engine_health() -> dict[str, dict[str, float | int | str]]:
    return health.snapshot()
