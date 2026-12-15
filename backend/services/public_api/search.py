"""Assemble one public-API page from the cache, then live discovery if needed.

Email enrichment is queued and never awaited.
"""

from __future__ import annotations

import secrets
import time

from sqlalchemy.orm import Session, joinedload

from backend.models import ApiSearch, ApiSearchHit, GlobalPerson, JobType
from backend.services.discovery_engine.distribution import ensure_policy
from backend.services.global_cache.match import match_people, query_from_search_filters
from backend.services.global_cache.normalize import seniority_from_title
from backend.services.jobqueue import queue
from backend.services.public_api.discover import discover_people
from backend.services.public_api.emails import lead_payload

_SENIORITY_LABELS = {"c-level", "vp", "director", "manager", "individual"}
DEFAULT_LIMIT = 30
MAX_LIMIT = 40
MAX_OFFSET = 2000


class EmptyCriteria(ValueError):
    """The caller did not name anything to search for."""


def normalize_criteria(raw: dict | None) -> dict:
    """Trim a request into the filters the cache and the query planner share."""
    raw = raw or {}
    criteria = {
        "job_titles": _terms(raw.get("job_titles")),
        "keywords": _terms(raw.get("keywords")),
        "company": _term(raw.get("company")),
        "location": _term(raw.get("location")),
        "country": _term(raw.get("country")),
        "industry": _term(raw.get("industry")),
        "seniority": _seniority(raw.get("seniority")),
    }
    if not any(criteria.values()):
        raise EmptyCriteria(
            "Provide at least one of job_titles, company, location, country, industry, keywords, or seniority"
        )
    return criteria


def clamp_limit(value: int | None) -> int:
    if value is None:
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, int(value)))


def clamp_offset(value: int | None) -> int:
    if value is None:
        return 0
    return max(0, min(MAX_OFFSET, int(value)))


def run_lead_search(
    db: Session,
    *,
    user_id: int,
    api_key_id: int | None,
    criteria: dict,
    limit: int,
    offset: int,
) -> dict:
    """Run one capped search and persist it so the caller can poll for emails."""
    from backend import config

    started = time.monotonic()
    budget = float(config.API_SEARCH_BUDGET_SECONDS)
    deadline = started + budget
    filters = normalize_criteria(criteria)
    limit = clamp_limit(limit)
    offset = clamp_offset(offset)
    planner_filters = dict(filters)
    if not planner_filters["location"] and planner_filters["country"]:
        planner_filters["location"] = planner_filters["country"]

    cache_query = query_from_search_filters(planner_filters)
    cache_query.industries = []
    if filters["industry"]:
        cache_query.industry_like = [filters["industry"]]
    cache_query.keywords = list(filters["keywords"])
    if filters["seniority"]:
        cache_query.seniorities = [filters["seniority"]]
    cache_query.offset = offset
    cache_query.page = 1
    cache_query.page_size = limit
    cache_query.serve_name_only = True
    cache_query.customer_key = f"user:{user_id}"
    cache_query.max_recipients = int(ensure_policy(db).max_customers or 3)

    total_cached, cached = match_people(db, cache_query)
    cached_ids = [person.id for person in cached]
    discovered_ids: list[int] = []
    queries_run = 0
    stopped_early = False
    # Later pages are the cache tail. Live discovery only fills the first page.
    if offset == 0 and len(cached_ids) < limit and time.monotonic() < deadline:
        batch = discover_people(
            db,
            prompt=_prompt(planner_filters),
            filters={**planner_filters, "max_results": limit},
            want=limit - len(cached_ids),
            deadline=deadline,
            exclude_ids=set(cached_ids),
        )
        discovered_ids = [person_id for person_id in batch.person_ids if person_id not in set(cached_ids)]
        queries_run = batch.queries_run
        stopped_early = batch.stopped_early

    ordered: list[tuple[int, str]] = [(person_id, "cache") for person_id in cached_ids]
    ordered.extend((person_id, "discovery") for person_id in discovered_ids)
    ordered = ordered[:limit]

    leads: list[dict] = []
    for person_id, source in ordered:
        person = db.get(GlobalPerson, person_id)
        if person is None or person.archived_at is not None:
            continue
        leads.append(lead_payload(person, source=source))

    pending_ids = [lead["id"] for lead in leads if lead["email_status"] == "pending"]
    duration_ms = int((time.monotonic() - started) * 1000)
    complete = not (stopped_early and len(leads) < limit)
    public_id = "srch_" + secrets.token_hex(16)
    row = ApiSearch(
        public_id=public_id,
        user_id=user_id,
        api_key_id=api_key_id,
        criteria=filters,
        limit=limit,
        offset=offset,
        status="ready",
        duration_ms=duration_ms,
        cache_hits=sum(1 for lead in leads if lead["source"] == "cache"),
        discovered_count=sum(1 for lead in leads if lead["source"] == "discovery"),
        emails_pending=len(pending_ids),
        total_cached=int(total_cached),
        complete=complete,
    )
    db.add(row)
    db.flush()
    for position, lead in enumerate(leads):
        db.add(
            ApiSearchHit(
                search_id=row.id,
                person_id=lead["id"],
                position=position,
                source=lead["source"],
            )
        )
    db.flush()
    if pending_ids:
        queue.enqueue(
            db,
            JobType.API_EMAIL_ENRICHMENT.value,
            {"person_ids": pending_ids, "search_id": public_id},
            max_attempts=2,
        )
    else:
        db.commit()

    return _search_body(
        public_id=public_id,
        filters=filters,
        leads=leads,
        limit=limit,
        offset=offset,
        total_cached=int(total_cached),
        duration_ms=duration_ms,
        budget_ms=int(budget * 1000),
        complete=complete,
        queries_run=queries_run,
        truncated=int(total_cached) > offset + len(cached_ids),
    )


def load_search(db: Session, *, user_id: int, public_id: str) -> dict | None:
    """Re-read one stored search. Emails reflect the cache at call time."""
    row = (
        db.query(ApiSearch)
        .filter(ApiSearch.public_id == (public_id or "").strip(), ApiSearch.user_id == user_id)
        .first()
    )
    if row is None:
        return None
    hits = (
        db.query(ApiSearchHit)
        .options(joinedload(ApiSearchHit.person))
        .filter(ApiSearchHit.search_id == row.id)
        .order_by(ApiSearchHit.position.asc(), ApiSearchHit.id.asc())
        .all()
    )
    leads = []
    for hit in hits:
        person = hit.person
        if person is None or person.archived_at is not None:
            continue
        leads.append(lead_payload(person, source=hit.source or "cache"))
    pending = sum(1 for lead in leads if lead["email_status"] == "pending")
    body = _search_body(
        public_id=row.public_id,
        filters=dict(row.criteria or {}),
        leads=leads,
        limit=int(row.limit or DEFAULT_LIMIT),
        offset=int(row.offset or 0),
        total_cached=int(row.total_cached or 0),
        duration_ms=int(row.duration_ms or 0),
        budget_ms=0,
        complete=bool(row.complete),
        queries_run=0,
        truncated=int(row.total_cached or 0) > int(row.offset or 0) + int(row.cache_hits or 0),
    )
    body["emails_pending"] = pending
    body["refreshed"] = True
    return body


def load_lead(db: Session, *, user_id: int, person_id: int) -> dict | None:
    """One person this account has already received from the API."""
    hit = (
        db.query(ApiSearchHit)
        .join(ApiSearch, ApiSearch.id == ApiSearchHit.search_id)
        .filter(ApiSearch.user_id == user_id, ApiSearchHit.person_id == int(person_id))
        .order_by(ApiSearchHit.id.desc())
        .first()
    )
    if hit is None:
        return None
    person = db.get(GlobalPerson, int(person_id))
    if person is None or person.archived_at is not None:
        return None
    return lead_payload(person, source=hit.source or "cache")


def _search_body(
    *,
    public_id: str,
    filters: dict,
    leads: list[dict],
    limit: int,
    offset: int,
    total_cached: int,
    duration_ms: int,
    budget_ms: int,
    complete: bool,
    queries_run: int,
    truncated: bool,
) -> dict:
    pending = sum(1 for lead in leads if lead["email_status"] == "pending")
    return {
        "object": "lead_search",
        "search_id": public_id,
        "status": "ready",
        "complete": complete,
        "limit": limit,
        "offset": offset,
        "returned": len(leads),
        "total_cached": total_cached,
        "truncated": bool(truncated),
        "next_offset": offset + limit if truncated else None,
        "cache_hits": sum(1 for lead in leads if lead["source"] == "cache"),
        "discovered": sum(1 for lead in leads if lead["source"] == "discovery"),
        "emails_pending": pending,
        "live_queries": queries_run,
        "duration_ms": duration_ms,
        "budget_ms": budget_ms,
        "criteria": filters,
        "leads": leads,
        "poll_path": f"/api/v1/leads/searches/{public_id}",
        "refreshed": False,
    }


def _prompt(filters: dict) -> str:
    bits: list[str] = []
    titles = filters.get("job_titles") or []
    if titles:
        bits.append(", ".join(titles))
    if filters.get("seniority"):
        bits.append(str(filters["seniority"]))
    if filters.get("company"):
        bits.append(f"at {filters['company']}")
    if filters.get("industry"):
        bits.append(str(filters["industry"]))
    location = filters.get("location") or filters.get("country")
    if location:
        bits.append(f"in {location}")
    keywords = filters.get("keywords") or []
    if keywords:
        bits.append(" ".join(keywords))
    return " ".join(bits) or "professionals"


def _term(value: object, limit: int = 80) -> str:
    text = " ".join(str(value or "").replace("%", " ").replace("_", " ").split())
    text = text[:limit]
    return text if len(text) >= 2 else ""


def _terms(value: object, limit: int = 8) -> list[str]:
    if value is None or value == "":
        items: list[object] = []
    elif isinstance(value, str):
        items = [part.strip() for part in value.replace(";", ",").split(",")]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = [value]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = _term(item)
        key = text.lower()
        if not text or key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _seniority(value: object) -> str:
    text = _term(value, 40).lower()
    if not text:
        return ""
    if text in _SENIORITY_LABELS:
        return text
    return seniority_from_title(text) or ""
