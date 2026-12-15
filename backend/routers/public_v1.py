"""Versioned leads API. Authenticated with a Mark API key, not a session token."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import ApiKey
from backend.services.public_api.keys import verify_api_key
from backend.services.public_api.limits import RateLimitExceeded, consume_rate_limit
from backend.services.public_api.schemas import ApiIndex, LeadSearchIn, LeadSearchOut, PublicLead
from backend.services.public_api.search import EmptyCriteria, load_lead, load_search, run_lead_search

router = APIRouter(prefix="/api/v1", tags=["Leads API"])

_bearer = HTTPBearer(auto_error=False, description="Mark API key as a Bearer token (mk_live_...)")
_api_key_header = APIKeyHeader(name="X-Api-Key", auto_error=False, description="Mark API key")

DOCS_URL = "https://markdiscovery.netlify.app/docs"


def require_api_key(
    response: Response,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    header_key: str | None = Depends(_api_key_header),
    db: Session = Depends(get_db),
) -> ApiKey:
    presented = (header_key or "").strip() or (creds.credentials if creds else "")
    key = verify_api_key(db, presented)
    if key is None:
        raise HTTPException(
            status_code=401,
            detail="A valid Mark API key is required. Send Authorization: Bearer mk_live_... or X-Api-Key.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        limit, remaining = consume_rate_limit(key.id)
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={
                "Retry-After": str(exc.retry_after),
                "X-RateLimit-Limit": str(exc.limit),
                "X-RateLimit-Remaining": "0",
            },
        ) from exc
    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    return key


@router.get("", response_model=ApiIndex, summary="API index")
def api_index() -> ApiIndex:
    """Where the leads API, the OpenAPI document, the docs site, and the MCP server live."""
    return ApiIndex(
        name="Mark Leads API",
        version="1",
        docs=DOCS_URL,
        openapi="/api/openapi.json",
        mcp="/mcp",
        endpoints={
            "search": "POST /api/v1/leads/search",
            "poll": "GET /api/v1/leads/searches/{search_id}",
            "lead": "GET /api/v1/leads/{lead_id}",
        },
    )


@router.post(
    "/leads/search",
    response_model=LeadSearchOut,
    summary="Search leads",
    responses={
        401: {"description": "Missing or revoked API key"},
        422: {"description": "No criteria, or limit outside 1–40"},
        429: {"description": "Rate limit exceeded. See Retry-After"},
    },
)
def search_leads(
    body: LeadSearchIn,
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
) -> dict:
    """Return up to 40 leads for the criteria.

    Cached people come back immediately, including an email when one is already
    stored. Missing emails are marked ``pending`` and looked up in the background.
    When the cache cannot fill the page, public web search runs inside a short
    time budget and new people are written to the shared cache. Poll
    ``poll_path`` to pick up emails that finish after this response.
    """
    try:
        return run_lead_search(
            db,
            user_id=key.user_id,
            api_key_id=key.id,
            criteria=body.model_dump(),
            limit=body.limit,
            offset=body.offset,
        )
    except EmptyCriteria as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get(
    "/leads/searches/{search_id}",
    response_model=LeadSearchOut,
    summary="Poll a search",
    responses={404: {"description": "No search with this id for the key's account"}},
)
def get_search(
    search_id: str,
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
) -> dict:
    """Same leads as the original call, with emails re-read from the cache."""
    found = load_search(db, user_id=key.user_id, public_id=search_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Search not found")
    return found


@router.get(
    "/leads/{lead_id}",
    response_model=PublicLead,
    summary="Look up a lead",
    responses={404: {"description": "This account has not received that lead"}},
)
def get_lead(
    lead_id: int,
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
) -> dict:
    """One lead from a previous search, including an email if the cache has one now."""
    found = load_lead(db, user_id=key.user_id, person_id=lead_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    return found
