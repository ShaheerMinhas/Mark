"""The individual public search engines.

Live discovery tries the pinned HTML path first (DuckDuckGo HTML / Yahoo JP),
then falls back to the ``ddgs`` library backends that still return LinkedIn
hits when those HTML endpoints are challenged or blocked. A test can still
pass a fake client whose ``text`` method returns hits.

Each engine owns its own throttle, which is what makes a rotation faster than a
single engine: one shared delay serialised every query behind it.
"""

from __future__ import annotations

import os
import time
from typing import Any

from backend.services.search_engines.base import (
    SearchOutcome,
    SearchResponse,
    Throttle,
    classify_exception,
    dedupe_hits,
)

REQUEST_TIMEOUT = 15.0

#: Backends verified live for ``site:linkedin.com/in`` via the ``ddgs`` library
#: after Yahoo JP HTML started answering with an unavailable page and DuckDuckGo
#: HTML with a bot challenge. Raise MARK_SEARCH_ENGINES to widen.
DEFAULT_BACKENDS: tuple[tuple[str, float], ...] = (
    # (backend, minimum seconds between calls to that host)
    # Free HTML / library SERPs only. No API key is read or required.
    # Intervals are long enough that a second and third search still have room.
    ("yahoo", 6.0),
    # Yandex's public site-search page still answers ``site:linkedin.com/in``
    # with ~6 real profiles per query when Brave/DuckDuckGo/Startpage challenge
    # the host. It was in the 1 December rotation that produced ~1,170 leads.
    ("yandex", 2.5),
    ("duckduckgo", 8.0),
    ("brave", 6.0),
    ("mojeek", 6.0),
    ("startpage", 8.0),
    ("wikipedia", 5.0),
)

#: Yandex answers a throttled client with a captcha page instead of a 429.
_YANDEX_CAPTCHA = ("showcaptcha", "smartcaptcha", "captcha-page", "checkcaptcha")


class _YandexBlocked(Exception):
    """Yandex served its captcha. Classified as a rate limit (429)."""

    def __init__(self) -> None:
        super().__init__("429 yandex captcha")


def _yandex_text(query: str, page: int) -> list[dict]:
    """Yandex site search. ``ddgs`` ships the parser but marks the engine disabled,
    so ``DDGS(backend="yandex")`` silently searched other engines instead."""
    from ddgs.engines.yandex import Yandex

    engine = Yandex(proxy=None, timeout=int(REQUEST_TIMEOUT), verify=True)
    payload = engine.build_payload(query, "us-en", "moderate", None, page=page)
    html_text = engine.request(engine.search_method, engine.search_url, params=payload) or ""
    lowered = html_text.lower()
    if any(marker in lowered for marker in _YANDEX_CAPTCHA):
        raise _YandexBlocked()
    results = engine.extract_results(html_text) if html_text else []
    return [
        {"title": r.title or "", "href": r.href or "", "body": r.body or ""}
        for r in results
        if getattr(r, "href", "")
    ]


#: Phrases these backends use for a genuine zero-result answer, which the library
#: raises as an exception rather than returning an empty list.
_EMPTY_MARKERS = ("no results found", "no results")


class DdgsEngine:
    """One ``ddgs`` backend replica, with its own pacing and its own client.

    Several replicas of the same backend can run at once: each has a private
    throttle, so ten DuckDuckGo replicas are ten sessions, not one session
    asked ten times in a row.
    """

    def __init__(
        self,
        backend: str,
        min_interval: float = 2.0,
        replica: int = 0,
        *,
        pool: str = "",
    ) -> None:
        self.backend = backend
        self.replica = replica
        self.pool = pool
        self.name = f"{pool}:{backend}#{replica}" if pool else f"{backend}#{replica}"
        self.min_interval = min_interval
        self.throttle = Throttle(min_interval)

    def _client(self) -> Any:
        try:
            from ddgs import DDGS
        except ImportError:  # pragma: no cover
            from duckduckgo_search import DDGS  # type: ignore

        try:
            return DDGS(timeout=REQUEST_TIMEOUT)
        except TypeError:  # pragma: no cover - older library signature
            return DDGS()

    def _ddgs_text(self, client: Any, query: str, max_results: int, page: int) -> list[dict]:
        attempts = (
            {"backend": self.backend, "max_results": max_results, "page": page},
            {"backend": self.backend, "max_results": max_results},
        )
        last: Exception | None = None
        raw: list[dict] = []
        for kwargs in attempts:
            try:
                raw = list(client.text(query, **kwargs) or [])
                break
            except TypeError as exc:  # pragma: no cover - signature drift
                last = exc
            except Exception as exc:
                last = exc
                break

        if last is not None and not raw:
            raise last
        return raw

    def _query(self, client: Any, query: str, max_results: int, page: int) -> list[dict]:
        is_real_ddgs = type(client).__module__.startswith(("ddgs", "duckduckgo_search"))
        if is_real_ddgs and self.backend == "yandex":
            return _yandex_text(query, page)
        if is_real_ddgs:
            # Each backend hits only its own host. Calling the shared Yahoo-then-
            # DuckDuckGo helper here made every replica exhaust the same two engines.
            try:
                from backend.services.search_engines.pinned import search_backend

                pinned = search_backend(
                    self.backend, query, max_results=max_results, page=page
                )
            except Exception:
                pinned = []
            if pinned:
                return pinned
            return self._ddgs_text(client, query, max_results, page)

        return self._ddgs_text(client, query, max_results, page)

    def fetch(self, query: str, *, max_results: int, page: int) -> SearchResponse:
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        self.throttle.wait()
        if self.min_interval > 0:
            # Replicas of one host share a second gate so they cannot stampede it.
            from backend.services.search_engines.pace import host_wait

            host_wait(self.backend, self.min_interval)
        try:
            with self._client() as client:
                raw = self._query(client, query, max_results, page)
        except Exception as exc:
            if any(marker in str(exc).lower() for marker in _EMPTY_MARKERS):
                # Not a failure: the engine answered, it just had nothing.
                return SearchResponse(
                    SearchOutcome.EMPTY, duration_ms=elapsed(), engine=self.name
                )
            outcome, detail = classify_exception(exc)
            return SearchResponse(
                outcome, detail=detail, duration_ms=elapsed(), engine=self.name
            )

        hits = dedupe_hits(
            {
                "title": hit.get("title") or "",
                "href": hit.get("href") or hit.get("link") or hit.get("url") or "",
                "body": hit.get("body") or hit.get("snippet") or hit.get("description") or "",
            }
            for hit in raw
        )[:max_results]

        if "site:linkedin.com" in (query or "").lower():
            hits = [h for h in hits if "linkedin.com" in (h.get("href") or "").lower()]

        if not hits:
            return SearchResponse(
                SearchOutcome.EMPTY, duration_ms=elapsed(), engine=self.name
            )
        return SearchResponse(
            SearchOutcome.OK, hits=hits, duration_ms=elapsed(), engine=self.name
        )


def _configured_backends() -> tuple[tuple[str, float], ...]:
    """Rotation from MARK_SEARCH_ENGINES, falling back to the verified set."""
    raw = (os.getenv("MARK_SEARCH_ENGINES") or "").strip()
    if not raw:
        return DEFAULT_BACKENDS
    known = dict(DEFAULT_BACKENDS)
    chosen: list[tuple[str, float]] = []
    for name in (part.strip().lower() for part in raw.split(",")):
        if name:
            chosen.append((name, known.get(name, 2.0)))
    return tuple(chosen) or DEFAULT_BACKENDS


def default_engines(*, pool: str = "") -> list[DdgsEngine]:
    """One throttle and one client per replica, so N copies really run in parallel.

    ``pool`` namespaces health and pacing so email lookups can run on their own
    clients instead of sharing discovery's throttle slots.
    """
    # Two replicas per backend keeps parallelism without stampeding one host.
    raw = os.getenv("MARK_ENGINE_REPLICAS", "2")
    try:
        replicas = max(1, min(4, int(raw)))
    except ValueError:
        replicas = 2
    engines: list[DdgsEngine] = []
    for backend, interval in _configured_backends():
        for replica in range(replicas):
            engines.append(DdgsEngine(backend, interval, replica=replica, pool=pool))
    return engines
