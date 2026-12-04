"""Copy public facts from an interactive search into the shared cache.

Notes, tags, CRM stage, and assignments stay on the workspace lead. A row with
no public identity (no LinkedIn profile and no name+company) is left alone, so
a private name-and-email record is not published.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from backend.models import CandidateStatus, LeadRecord, SearchCandidate, SearchJob
from backend.services.PhoneModule.extract import normalize_phone
from backend.services.global_cache.normalize import country_code
from backend.services.global_cache.upsert import PrivateEvidenceError, PublicProspect, upsert_public_prospect

logger = logging.getLogger(__name__)


def _city(location: str) -> str | None:
    text = (location or "").strip()
    if not text:
        return None
    return text.split(",")[0].strip() or None


def _prospect_from_parts(
    *,
    name: str,
    title: str,
    company: str,
    location: str,
    profile_url: str,
    email: str | None = None,
    email_status: str | None = None,
    phone: str | None = None,
    phone_source: str | None = None,
    source_url: str | None = None,
) -> PublicProspect | None:
    profile = (profile_url or "").strip()
    person = (name or "").strip()
    employer = (company or "").strip()
    if not profile and not (person and employer and " " in person):
        return None
    cleaned_phone = normalize_phone(phone or "") if phone else None
    evidenced = bool(cleaned_phone) and (phone_source or "") in {"snippet", "public_web", "shared_cache", "backfill"}
    place = (location or "").strip()
    return PublicProspect(
        full_name=person or "Unknown",
        title=title or None,
        company_name=employer or None,
        city=_city(place),
        region=place or None,
        country_code=country_code(place),
        profile_url=profile or None,
        email=(email or None),
        email_status=email_status if email else None,
        phone=cleaned_phone,
        phone_evidenced=evidenced,
        source_url=source_url or profile or None,
        provider="interactive_search",
        share_scope="public",
    )


def publish_lead(db: Session, lead: LeadRecord) -> bool:
    """Upsert one workspace lead's public fields. Returns False when it is not public."""
    prospect = _prospect_from_parts(
        name=lead.name or "",
        title=lead.work_designation or "",
        company=lead.company_name or "",
        location=lead.personal_location or lead.company_location or "",
        profile_url=lead.linkedin_url or "",
        email=lead.email,
        email_status=lead.email_status,
        phone=lead.phone,
        phone_source=lead.phone_source or ("backfill" if lead.phone else ""),
        source_url=lead.linkedin_url or None,
    )
    if prospect is None:
        return False
    try:
        upsert_public_prospect(db, prospect)
    except PrivateEvidenceError:
        return False
    except Exception:
        logger.exception("could not publish lead %s", getattr(lead, "id", None))
        return False
    return True


def publish_candidate(db: Session, candidate: SearchCandidate) -> bool:
    prospect = _prospect_from_parts(
        name=candidate.name or "",
        title=candidate.title or "",
        company=candidate.company or "",
        location=candidate.location or "",
        profile_url=candidate.linkedin_url or "",
        source_url=candidate.source_url or candidate.linkedin_url or None,
    )
    if prospect is None:
        return False
    try:
        upsert_public_prospect(db, prospect)
    except PrivateEvidenceError:
        return False
    except Exception:
        logger.exception("could not publish candidate %s", getattr(candidate, "id", None))
        return False
    return True


def publish_search(db: Session, job: SearchJob) -> int:
    """Upsert every qualified person from this interactive search."""
    published = 0
    candidates = (
        db.query(SearchCandidate)
        .filter(
            SearchCandidate.search_job_id == job.id,
            SearchCandidate.status == CandidateStatus.QUALIFIED.value,
        )
        .all()
    )
    for candidate in candidates:
        if publish_candidate(db, candidate):
            published += 1
    leads = db.query(LeadRecord).filter(LeadRecord.search_job_id == job.id).all()
    for lead in leads:
        if publish_lead(db, lead):
            published += 1
    return published


def backfill_public_cache(db: Session) -> int:
    """Publish existing public identities. Safe to run twice. Skips name-only rows.

    A lead that is only a name and an email has no public identity and is not copied.
    """
    published = 0
    try:
        leads = db.query(LeadRecord).all()
    except Exception:
        leads = []
    for lead in leads:
        if publish_lead(db, lead):
            published += 1
    try:
        candidates = (
            db.query(SearchCandidate)
            .filter(SearchCandidate.status == CandidateStatus.QUALIFIED.value)
            .all()
        )
    except Exception:
        candidates = []
    for candidate in candidates:
        if publish_candidate(db, candidate):
            published += 1
    return published
