"""Background email lookup for public-API leads.

The request that returned the leads only enqueues this job. SMTP checks and
pattern guesses run here, then land on ``global_people`` for the next poll.
Paid email providers are not called.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from backend.models import GlobalPerson, JobType
from backend.observability import log_event
from backend.services.EmailModule.intelligence import enrich_person
from backend.services.EmailModule.types import PersonInput
from backend.services.global_cache.policy import KNOWN_EMAIL_STATUSES
from backend.services.jobqueue import JobHandle
from backend.services.public_api.emails import public_email
from backend.worker import register

logger = logging.getLogger(__name__)


@register(JobType.API_EMAIL_ENRICHMENT.value)
def handle_api_email_enrichment(db: Session, handle: JobHandle) -> None:
    person_ids = [int(item) for item in (handle.payload.get("person_ids") or []) if str(item).strip()]
    updated = 0
    for person_id in person_ids:
        person = db.get(GlobalPerson, person_id)
        if person is None:
            continue
        _email, status = public_email(person)
        if status != "pending":
            continue
        try:
            result = enrich_person(
                PersonInput(
                    name=person.full_name or "",
                    first_name=person.given_name or "",
                    last_name=person.family_name or "",
                    job_title=person.title or "",
                    company_name=person.company_name or "",
                    company_domain=person.domain or "",
                    linkedin_url=person.profile_url or "",
                ),
                use_providers=False,
                use_public_web=True,
                verify=True,
            )
        except Exception:
            logger.exception("api email enrichment failed for person %s", person_id)
            db.rollback()
            continue
        found = (result.email or "").strip().lower()
        now = datetime.utcnow()
        if found and "@" in found:
            raw_status = (result.status or "found").strip().lower()
            person.email = found
            person.email_status = raw_status if raw_status in KNOWN_EMAIL_STATUSES else "found"
            person.email_confidence = result.confidence
        else:
            person.email = None
            person.email_status = "not_found"
        person.enriched_at = now
        person.updated_at = now
        db.commit()
        updated += 1
    log_event(
        logger,
        "api.email.enriched",
        job_id=handle.id,
        requested=len(person_ids),
        updated=updated,
        search_id=handle.payload.get("search_id"),
    )
