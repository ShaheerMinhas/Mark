"""Stage A + B orchestration.

Discovery walks the query plan, persisting candidates as each query returns and
recording each query's outcome. One failing query never fails the search: the job
finishes `completed` when enough queries succeeded, `partially_completed` when
some failed but a pool was still collected, and `failed` only when nothing
useful was gathered.

Enrichment is queued separately at the end and never blocks this stage.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from sqlalchemy.orm import Session

from backend.config import QUERY_PARALLELISM
from backend.models import (
    CandidateStatus,
    LeadRecord,
    QueryRunStatus,
    SearchCandidate,
    SearchJob,
    SearchJobStatus,
    SearchQueryRun,
)
from backend.observability import log_event
from backend.services import search_state
from backend.services.search_engines import SearchOutcome, SearchResponse, search_text
from backend.services.discovery import cache
from backend.services.discovery.extract import extract_candidates
from backend.services.discovery.promote import promote_qualified
from backend.services.discovery.qualify import qualify_candidates, rejection_breakdown
from backend.services.discovery.queries import QuerySpec, build_query_plan, second_page
from backend.services.discovery.store import CandidateWriter

logger = logging.getLogger(__name__)

#: Hits requested per query. A productive page earns a follow-up page.
#: 25 keeps a 2,000-lead search inside a few hundred queries instead of stalling
#: in the low hundreds after qualification.
RESULTS_PER_QUERY = 25
SECOND_PAGE_THRESHOLD = 8

#: Pages to walk for a query that keeps producing. Stopping at page 2 left a lot
#: of the index unread for the queries that were working best.
MAX_PAGES_PER_QUERY = 5

#: A follow-up page is only worth fetching if the previous one yielded this many
#: candidates that were not already in the pool.
NEW_CANDIDATE_THRESHOLD = 2

#: Follow-up pages fetched before judging whether they are worth it for this
#: search. On Railway every page-2 request (Yahoo and Yandex alike) came back
#: empty: 36 of 336 Europe queries, some taking 15-25s each.
DEEP_PAGE_PROBES = 6
#: Share of follow-up pages that must return hits to keep queueing more.
DEEP_PAGE_MIN_YIELD = 0.2


class DeepPages:
    """Tracks whether follow-up pages return anything during one search."""

    def __init__(self) -> None:
        self.tried = 0
        self.productive = 0

    def record(self, spec: QuerySpec, hits: int) -> None:
        if spec.page > 1:
            self.tried += 1
            if hits:
                self.productive += 1

    def worth_it(self) -> bool:
        if self.tried < DEEP_PAGE_PROBES:
            return True
        return self.productive >= DEEP_PAGE_MIN_YIELD * self.tried

#: Backstop only. A rate-limited query has already been offered to every healthy
#: engine, and each engine benches itself, so one throttled host no longer stops
#: a search: discovery pauses when *every* engine is cooling down (see
#: ``_wait_for_an_engine``). This count only guards against a dispatcher that
#: cannot report health (tests, a single custom engine).
RATE_LIMIT_STREAK_LIMIT = 25

#: When every engine is cooling, wait for the first one to come back if that is
#: soon, instead of pausing the whole search. Bounded per wait and per search.
COOLING_WAIT_MAX_SECONDS = 75.0
COOLING_WAIT_BUDGET_SECONDS = 300.0
_COOLING_POLL_SECONDS = 5.0

#: Attempts per query before giving up on it. Rate limits and timeouts are
#: transient — on live runs more than half the queries failed this way, and
#: abandoning them on the first error threw away most of the candidate pool.
MAX_QUERY_ATTEMPTS = 3

#: Only transient outcomes are worth retrying. A genuine error is not.
_RETRYABLE_OUTCOMES = frozenset({SearchOutcome.RATE_LIMITED, SearchOutcome.TIMEOUT})

#: Backoff before a retried query is re-issued, indexed by attempt number.
_RETRY_BACKOFF_SECONDS = (4.0, 10.0)

#: Roughly half of a candidate pool survives qualification, and a chunk of the
#: rest are duplicates, so the pool has to be several times the wanted lead count.
CANDIDATE_POOL_MULTIPLIER = 5

#: Floor on the pool regardless of ``max_results``, which is a display preference
#: rather than a statement about how widely to search. Sized so a default 1000-lead
#: target still has room after qualification and dedup.
MIN_CANDIDATE_POOL = 120

#: Ceiling, so one search cannot run away with the worker.
MAX_CANDIDATE_POOL = 15000


def candidate_pool_target(filters: dict) -> int:
    """How many raw candidates discovery should gather for this search.

    ``max_results`` used to cap the pool directly, which quietly limited a search
    to ~50 qualified leads: the cap was reached long before the query plan was
    exhausted.
    """
    wanted = int(filters.get("max_results") or 100)
    requested = int(filters.get("max_candidates") or 0)
    target = requested or max(MIN_CANDIDATE_POOL, wanted * CANDIDATE_POOL_MULTIPLIER)
    return max(1, min(MAX_CANDIDATE_POOL, target))


def _plan_rows(db: Session, job: SearchJob, specs: list[QuerySpec]) -> None:
    for spec in specs:
        db.add(
            SearchQueryRun(
                search_job_id=job.id,
                query_text=spec.text,
                query_hash=spec.hash,
                dimension=spec.dimension,
                page=spec.page,
                status=QueryRunStatus.PENDING.value,
            )
        )
    job.total_queries = len(specs)
    db.commit()


def _record_run(
    db: Session,
    job: SearchJob,
    spec: QuerySpec,
    *,
    status: str,
    hits: int = 0,
    candidates_found: int = 0,
    duplicates: int = 0,
    error_kind: str | None = None,
    duration_ms: int = 0,
    from_cache: bool = False,
) -> None:
    run = (
        db.query(SearchQueryRun)
        .filter(
            SearchQueryRun.search_job_id == job.id,
            SearchQueryRun.query_hash == spec.hash,
        )
        .first()
    )
    if run is None:
        run = SearchQueryRun(
            search_job_id=job.id,
            query_text=spec.text,
            query_hash=spec.hash,
            dimension=spec.dimension,
            page=spec.page,
        )
        db.add(run)
        job.total_queries = int(job.total_queries or 0) + 1
    run.status = status
    run.attempts = int(run.attempts or 0) + 1
    run.hits = hits
    run.candidates_found = candidates_found
    run.duplicates = duplicates
    run.error_kind = error_kind
    run.duration_ms = duration_ms
    run.from_cache = from_cache
    run.finished_at = datetime.utcnow()
    if run.started_at is None:
        run.started_at = run.finished_at
    db.commit()


def _issue_query(spec: QuerySpec, prior_attempts: int) -> tuple[QuerySpec, SearchResponse]:
    """Run one public search. Safe to call from a worker thread (no DB)."""
    if prior_attempts:
        backoff = _RETRY_BACKOFF_SECONDS[
            min(prior_attempts - 1, len(_RETRY_BACKOFF_SECONDS) - 1)
        ]
        time.sleep(backoff)
    return spec, search_text(spec.text, max_results=RESULTS_PER_QUERY, page=spec.page)


def _accept_hits(
    db: Session,
    job: SearchJob,
    writer: CandidateWriter,
    spec: QuerySpec,
    response: SearchResponse,
    *,
    from_cache: bool,
    queued_pages: set[str],
    deep_pages: DeepPages | None = None,
) -> QuerySpec | None:
    """Persist candidates for a successful query. Returns a follow-up page, if any."""
    if deep_pages is not None:
        deep_pages.record(spec, len(response.hits))
    extracted = extract_candidates(response.hits)
    inserted, duplicates = writer.add_many(extracted, query_text=spec.text)
    _record_run(
        db,
        job,
        spec,
        status=(
            QueryRunStatus.SUCCEEDED.value
            if response.hits
            else QueryRunStatus.EMPTY.value
        ),
        hits=len(response.hits),
        candidates_found=inserted,
        duplicates=duplicates,
        duration_ms=response.duration_ms,
        from_cache=from_cache,
    )
    search_state.bump(
        db,
        job,
        completed_queries=1,
        candidates_found=inserted,
        candidates_deduplicated=duplicates,
    )
    search_state.set_progress(
        db,
        job,
        progress=search_state.discovery_progress(job),
        message=f"{writer.known_count} candidates found",
    )
    log_event(
        logger,
        "query.done",
        trace_id=job.trace_id,
        search_id=job.id,
        dimension=spec.dimension,
        page=spec.page,
        hits=len(response.hits),
        candidates=inserted,
        duplicates=duplicates,
        duration_ms=response.duration_ms,
        from_cache=from_cache,
        engine=response.engine or None,
    )
    if (
        len(response.hits) >= SECOND_PAGE_THRESHOLD
        and inserted >= NEW_CANDIDATE_THRESHOLD
        and spec.page < MAX_PAGES_PER_QUERY
        and (deep_pages is None or deep_pages.worth_it())
    ):
        follow_up = second_page(spec)
        if follow_up.hash not in queued_pages:
            queued_pages.add(follow_up.hash)
            return follow_up
    return None


def _accept_failure(
    db: Session,
    job: SearchJob,
    spec: QuerySpec,
    response: SearchResponse,
    *,
    used: int,
) -> bool:
    """Record a failed attempt. Returns True when the query should be retried."""
    retryable = response.outcome in _RETRYABLE_OUTCOMES and used < MAX_QUERY_ATTEMPTS
    _record_run(
        db,
        job,
        spec,
        status=(
            QueryRunStatus.RUNNING.value if retryable else QueryRunStatus.FAILED.value
        ),
        error_kind=response.outcome.value,
        duration_ms=response.duration_ms,
    )
    log_event(
        logger,
        "query.failed",
        level=logging.WARNING,
        trace_id=job.trace_id,
        search_id=job.id,
        dimension=spec.dimension,
        outcome=response.outcome.value,
        detail=response.detail,
        attempt=used,
        will_retry=retryable,
        engine=response.engine or None,
    )
    return retryable


def _soonest_engine_seconds() -> float:
    from backend.services.search_engines import dispatcher as engine_dispatcher
    from backend.services.search_engines import health

    names = engine_dispatcher.engine_names()
    if not names:
        return 0.0
    return min(health.retry_after(name) for name in names)


def _wait_for_an_engine(db: Session, job: SearchJob, waited: float) -> float:
    """Wait for the first engine to leave its cooldown. Returns seconds waited.

    Returns 0 when the wait would be too long or the search's wait budget is
    spent; the caller then pauses the search with its results saved.
    """
    soonest = _soonest_engine_seconds()
    remaining_budget = COOLING_WAIT_BUDGET_SECONDS - waited
    if soonest <= 0 or soonest > COOLING_WAIT_MAX_SECONDS or soonest > remaining_budget:
        return 0.0
    job.message = (
        f"All public search engines are cooling down. Continuing in about {int(soonest) + 1}s…"
    )
    db.commit()
    slept = 0.0
    while slept < soonest + 0.5:
        search_state.check_cancelled(db, job)
        step = min(_COOLING_POLL_SECONDS, soonest + 0.5 - slept)
        time.sleep(step)
        slept += step
    return slept


def _other_engine_available() -> bool:
    from backend.services.search_engines import dispatcher as engine_dispatcher

    return bool(engine_dispatcher.engine_names()) and not engine_dispatcher.all_cooling()


def run_discovery(db: Session, job: SearchJob, *, final_attempt: bool = True) -> None:
    """Execute discovery and qualification for one SearchJob."""
    if search_state.is_terminal(job):
        log_event(
            logger,
            "discovery.skipped_terminal",
            trace_id=job.trace_id,
            search_id=job.id,
            status=job.status.value,
        )
        return

    started = time.monotonic()
    search_state.begin_stage(
        db,
        job,
        SearchJobStatus.DISCOVERING,
        "discovery",
        message="Checking the shared cache, then public profiles if needed…",
    )

    from backend.services.global_cache.serve import serve_cached_people

    coverage = serve_cached_people(db, job)
    if coverage.sufficient:
        search_state.finish(
            db,
            job,
            SearchJobStatus.COMPLETED,
            message=(
                f"Served {coverage.served} people from the shared cache. "
                "Live search was not needed."
            ),
        )
        _maybe_enqueue_enrichment(db, job)
        return
    if coverage.served:
        job.message = (
            f"{coverage.served} people came from the shared cache. "
            "Live search is continuing because that does not cover this request."
        )
        db.commit()

    filters = dict(job.filters or {})
    max_candidates = candidate_pool_target(filters)
    specs = build_query_plan(job.prompt, filters)
    if not specs:
        search_state.finish(
            db,
            job,
            SearchJobStatus.FAILED,
            message="Could not build a search from that prompt. Try naming a role and a place.",
            error_message="empty_query_plan",
        )
        return

    _plan_rows(db, job, specs)
    log_event(
        logger,
        "discovery.plan",
        trace_id=job.trace_id,
        search_id=job.id,
        queries=len(specs),
        max_candidates=max_candidates,
    )

    writer = CandidateWriter(db, job.id)
    pending: list[QuerySpec] = list(specs)
    queued_pages: set[str] = set()
    deep_pages = DeepPages()
    rate_limit_streak = 0
    attempted = 0
    tries: dict[str, int] = {}
    width = max(1, QUERY_PARALLELISM)
    cooling = False
    cooling_waited = 0.0

    try:
        while pending:
            if writer.known_count >= max_candidates:
                break
            search_state.check_cancelled(db, job)
            from backend.services.search_engines import dispatcher as engine_dispatcher

            if engine_dispatcher.all_cooling():
                waited = _wait_for_an_engine(db, job, cooling_waited)
                if waited:
                    cooling_waited += waited
                    continue
                cooling = True
                log_event(
                    logger,
                    "discovery.engines_cooling",
                    level=logging.WARNING,
                    trace_id=job.trace_id,
                    search_id=job.id,
                    remaining=len(pending),
                )
                job.message = (
                    "Public search engines are cooling down. "
                    "Results found so far are saved. Resume this search in a few minutes to continue."
                )
                db.commit()
                break

            batch: list[QuerySpec] = []
            while pending and len(batch) < width:
                if writer.known_count >= max_candidates:
                    break
                batch.append(pending.pop(0))
            if not batch:
                break

            fetched: list[tuple[QuerySpec, SearchResponse, bool]] = []
            work: list[QuerySpec] = []
            for spec in batch:
                attempted += 1
                cached = cache.get_cached(db, spec.hash)
                if cached is not None:
                    fetched.append(
                        (spec, SearchResponse(SearchOutcome.OK, hits=cached), True)
                    )
                else:
                    work.append(spec)

            if width == 1 or len(work) == 1:
                for spec in work:
                    try:
                        issued, response = _issue_query(spec, tries.get(spec.hash, 0))
                    except Exception as exc:
                        issued, response = spec, SearchResponse(
                            SearchOutcome.ERROR, detail=type(exc).__name__
                        )
                    fetched.append((issued, response, False))
            elif work:
                slots: list[tuple[QuerySpec, SearchResponse] | BaseException | None] = [
                    None
                ] * len(work)

                def _run(index: int, spec: QuerySpec) -> None:
                    try:
                        slots[index] = _issue_query(spec, tries.get(spec.hash, 0))
                    except Exception as exc:  # noqa: BLE001 — converted to a query error
                        slots[index] = exc

                threads = [
                    threading.Thread(
                        target=_run,
                        args=(index, spec),
                        name=f"mark-search-{index}",
                        daemon=True,
                    )
                    for index, spec in enumerate(work)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                for spec, slot in zip(work, slots):
                    if isinstance(slot, BaseException):
                        fetched.append(
                            (
                                spec,
                                SearchResponse(
                                    SearchOutcome.ERROR, detail=type(slot).__name__
                                ),
                                False,
                            )
                        )
                    elif slot is None:
                        fetched.append(
                            (
                                spec,
                                SearchResponse(SearchOutcome.ERROR, detail="thread_lost"),
                                False,
                            )
                        )
                    else:
                        fetched.append((*slot, False))

            for spec, response, from_cache in fetched:
                if response.outcome == SearchOutcome.OK and not from_cache:
                    cache.store(
                        db,
                        query_hash=spec.hash,
                        query_text=spec.text,
                        page=spec.page,
                        hits=response.hits,
                    )

            stop = False
            prev_known = writer.known_count
            for spec, response, from_cache in fetched:
                if response.ok:
                    rate_limit_streak = 0
                    follow_up = _accept_hits(
                        db,
                        job,
                        writer,
                        spec,
                        response,
                        from_cache=from_cache,
                        queued_pages=queued_pages,
                        deep_pages=deep_pages,
                    )
                    if follow_up is not None:
                        pending.append(follow_up)
                    continue

                tries[spec.hash] = tries.get(spec.hash, 0) + 1
                used = tries[spec.hash]
                if _accept_failure(db, job, spec, response, used=used):
                    pending.append(spec)
                    continue

                search_state.bump(db, job, failed_queries=1, errors_count=1)
                if response.outcome == SearchOutcome.RATE_LIMITED:
                    rate_limit_streak += 1
                if rate_limit_streak >= RATE_LIMIT_STREAK_LIMIT and not _other_engine_available():
                    cooling = True
                    log_event(
                        logger,
                        "discovery.rate_limit_stop",
                        level=logging.WARNING,
                        trace_id=job.trace_id,
                        search_id=job.id,
                        remaining=len(pending),
                    )
                    stop = True
                    break
            if writer.known_count > prev_known and not job.cancel_requested:
                qualify_candidates(
                    db,
                    search_job_id=job.id,
                    prompt=job.prompt,
                    filters=filters,
                )
                promoted_now = promote_qualified(db, job)
                job.qualified_leads = max(int(job.qualified_leads or 0), promoted_now)
                job.message = f"{writer.known_count} candidates found · {job.qualified_leads} relevant leads"
                db.commit()
            if stop:
                break

    except search_state.SearchCancelled:
        # People already qualified before Stop still belong in the shared cache.
        _publish_qualified(db, job)
        search_state.finish(
            db,
            job,
            SearchJobStatus.CANCELLED,
            message=f"Search cancelled · {writer.known_count} candidates kept",
        )
        return

    discovery_ms = int((time.monotonic() - started) * 1000)
    log_event(
        logger,
        "discovery.complete",
        trace_id=job.trace_id,
        search_id=job.id,
        queries_attempted=attempted,
        queries_succeeded=job.completed_queries,
        queries_failed=job.failed_queries,
        candidates=job.candidates_found,
        duplicates=job.candidates_deduplicated,
        parallelism=width,
        duration_ms=discovery_ms,
    )

    _qualify_and_finish(db, job, discovery_ms=discovery_ms, cooling=cooling)


def _qualify_and_finish(db: Session, job: SearchJob, *, discovery_ms: int, cooling: bool = False) -> None:
    search_state.begin_stage(
        db, job, SearchJobStatus.FILTERING, "qualification", message="Scoring candidates…"
    )

    stats = qualify_candidates(
        db,
        search_job_id=job.id,
        prompt=job.prompt,
        filters=dict(job.filters or {}),
    )
    promoted = promote_qualified(db, job)
    job.qualified_leads = max(int(job.qualified_leads or 0), promoted)
    _publish_qualified(db, job)
    job.emails_found = (
        db.query(LeadRecord)
        .filter(LeadRecord.search_job_id == job.id, LeadRecord.email.isnot(None))
        .count()
    )
    job.phones_found = (
        db.query(LeadRecord)
        .filter(LeadRecord.search_job_id == job.id, LeadRecord.phone.isnot(None))
        .count()
    )
    db.commit()

    breakdown = rejection_breakdown(db, job.id)
    log_event(
        logger,
        "qualification.complete",
        trace_id=job.trace_id,
        search_id=job.id,
        evaluated=stats["evaluated"],
        qualified=stats["qualified"],
        rejected=stats["rejected"],
        promoted=promoted,
        top_rejection=max(breakdown, key=breakdown.get) if breakdown else None,
    )

    discovered = int(job.candidates_found or 0)
    failed = int(job.failed_queries or 0)
    succeeded = int(job.completed_queries or 0)

    rate_limited = (
        db.query(SearchQueryRun)
        .filter(
            SearchQueryRun.search_job_id == job.id,
            SearchQueryRun.error_kind == "rate_limited",
        )
        .count()
    )
    broaden = (
        "Broaden the place or title, and leave Active LinkedIn and "
        "Business-associated off unless you need them."
    )
    if discovered == 0 and (cooling or rate_limited or succeeded == 0):
        if cooling or rate_limited:
            message = (
                "Public search engines are cooling down, so this search paused before it found anyone. "
                "Results are not invented. Resume in a few minutes, or broaden the place or title. "
                + broaden
            )
            error_message = "engines_cooling" if cooling else "provider_rate_limited"
        else:
            message = (
                "The public search engine did not respond. Wait a moment and try again — "
                "no sample leads were invented."
            )
            error_message = "all_queries_failed"
        search_state.finish(
            db,
            job,
            SearchJobStatus.FAILED,
            message=message,
            error_message=error_message,
        )
        return

    if discovered and not promoted:
        summary = (
            f"{discovered} candidates were found, but none were close enough to the title and place. "
            + broaden
        )
    elif discovered:
        summary = f"{discovered} candidates found · {promoted} relevant leads"
    else:
        summary = "No people matched that prompt. " + broaden

    if cooling or (rate_limited and promoted):
        summary += (
            " Public search engines are cooling down. These leads are saved. "
            "Resume the search in a few minutes to continue."
        )
    if cooling or (failed and succeeded):
        search_state.finish(
            db,
            job,
            SearchJobStatus.PARTIALLY_COMPLETED,
            message=f"{summary} · {failed} of {failed + succeeded} queries failed"
            if failed
            else summary,
        )
    else:
        search_state.finish(db, job, SearchJobStatus.COMPLETED, message=summary)

    if int(getattr(job, "cache_served", 0) or 0) and "shared cache" not in (job.message or ""):
        job.message = f"{job.message} · {int(job.cache_served)} from the shared cache"
        db.commit()
    _maybe_enqueue_enrichment(db, job)


def _publish_qualified(db: Session, job: SearchJob) -> None:
    """Copy this search's public people into the shared cache. CRM fields stay private."""
    try:
        from backend.services.global_cache.publish import publish_search

        publish_search(db, job)
    except Exception:
        logger.exception("shared cache publish failed for search %s", job.id)


def _maybe_enqueue_enrichment(db: Session, job: SearchJob) -> None:
    if int(job.qualified_leads or 0) <= 0:
        return
    enrichment_mode = str((job.filters or {}).get("enrichment_mode") or "after_discovery").lower()
    if enrichment_mode != "selected":
        from backend.services.search_jobs import enqueue_enrichment

        enqueue_enrichment(db, job)


def qualified_candidate_query(db: Session, search_job_id: int):
    return db.query(SearchCandidate).filter(
        SearchCandidate.search_job_id == search_job_id,
        SearchCandidate.status == CandidateStatus.QUALIFIED.value,
    )
