"""Fill a short public-API page from live public search when the cache is thin.

Stops at a deadline. One in-flight query is abandoned when the budget runs out
rather than holding the HTTP request open. People that qualify are written to
``global_people``. Email lookup is intentionally not called here.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass

from sqlalchemy.orm import Session

from backend.services.discovery.extract import ExtractedCandidate, extract_candidates
from backend.services.discovery.merge import merge_extracted
from backend.services.discovery.qualify import Criteria, _evaluate
from backend.services.discovery.queries import build_query_plan
from backend.services.global_cache.normalize import country_code
from backend.services.global_cache.upsert import PublicProspect, upsert_public_prospect
from backend.services.search_engines import SearchOutcome, search_text

logger = logging.getLogger(__name__)

#: How many distinct public queries a single API call will start.
MAX_LIVE_QUERIES = 3
RESULTS_PER_QUERY = 10


@dataclass
class DiscoveryBatch:
    person_ids: list[int]
    queries_run: int
    stopped_early: bool


def discover_people(
    db: Session,
    *,
    prompt: str,
    filters: dict,
    want: int,
    deadline: float,
    exclude_ids: set[int],
) -> DiscoveryBatch:
    """Return newly stored person ids, up to ``want``, or stop at ``deadline``."""
    if want <= 0 or time.monotonic() >= deadline:
        return DiscoveryBatch([], 0, want > 0 and time.monotonic() >= deadline)

    try:
        specs = [spec for spec in build_query_plan(prompt, filters, max_queries=8) if spec.page == 1]
    except Exception:
        logger.exception("public api query plan failed")
        return DiscoveryBatch([], 0, True)
    specs = specs[:MAX_LIVE_QUERIES]
    if not specs:
        return DiscoveryBatch([], 0, False)

    criteria = Criteria(prompt, filters)
    found: list[int] = []
    seen = set(exclude_ids)
    merged: dict[str, ExtractedCandidate] = {}
    qualified_keys: dict[str, int] = {}
    queries_run = 0
    stopped_early = False
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mark-api-search")
    try:
        for spec in specs:
            if len(found) >= want:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                stopped_early = True
                break
            queries_run += 1
            future = executor.submit(search_text, spec.text, max_results=RESULTS_PER_QUERY, page=spec.page)
            try:
                response = future.result(timeout=remaining)
            except FuturesTimeout:
                stopped_early = True
                break
            except Exception:
                logger.info("public api query failed", exc_info=True)
                stopped_early = True
                break
            if response is None or response.outcome not in {SearchOutcome.OK, SearchOutcome.EMPTY}:
                continue
            for candidate in extract_candidates(response.hits or []):
                if time.monotonic() >= deadline:
                    if len(found) < want:
                        stopped_early = True
                    break
                key = candidate.identity_key
                merged[key] = merge_extracted(merged[key], candidate) if key in merged else candidate
                current = merged[key]
                try:
                    qualified, _reason, _matched = _evaluate(current, criteria)
                except Exception:
                    logger.info("public api qualification failed", exc_info=True)
                    continue
                if not qualified:
                    person_id = qualified_keys.pop(key, None)
                    if person_id is not None and person_id in found:
                        found.remove(person_id)
                    continue
                person_id = _store_candidate(db, current, filters)
                if person_id is None or person_id in seen:
                    continue
                if person_id not in found:
                    seen.add(person_id)
                    found.append(person_id)
                qualified_keys[key] = person_id
            if len(found) >= want:
                break
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    if len(found) < want and time.monotonic() >= deadline:
        stopped_early = True
    return DiscoveryBatch(found[:want], queries_run, stopped_early)


def _store_candidate(db: Session, candidate, filters: dict) -> int | None:
    place = (candidate.location or filters.get("location") or filters.get("country") or "").strip()
    try:
        person = upsert_public_prospect(
            db,
            PublicProspect(
                full_name=candidate.name,
                title=candidate.title or None,
                company_name=candidate.company or None,
                industry=(filters.get("industry") or None) or None,
                city=(candidate.location or "").split(",")[0].strip() or None,
                region=candidate.location or None,
                country_code=country_code(place),
                profile_url=candidate.linkedin_url or None,
                source_url=candidate.source_url or candidate.linkedin_url or None,
                provider="public_api",
                share_scope="public",
            ),
        )
    except Exception:
        logger.info("public api could not store a discovered person", exc_info=True)
        db.rollback()
        return None
    return int(person.id) if person is not None and person.id else None
