"""Map stored email fields onto the public status vocabulary.

The HTTP request only reads what is already on ``global_people``. It never calls
the enrichment waterfall.
"""

from __future__ import annotations

from datetime import datetime

from backend.models import GlobalPerson

#: Addresses produced by the pattern / SMTP guesser.
_PATTERN = frozenset({"inferred"})
#: Lookup finished and there is nothing to return.
_NONE = frozenset({"not_found", "invalid"})


def public_email(person: GlobalPerson) -> tuple[str | None, str]:
    """Return ``(email or None, status)``.

    Status is one of ``cached``, ``pattern-guessed``, ``pending``, ``none``.
    An address is included only when it is already stored.
    """
    email = (person.email or "").strip() or None
    status = (person.email_status or "").strip().lower()
    if email and status in _PATTERN:
        return email, "pattern-guessed"
    if email and status not in _NONE:
        return email, "cached"
    if status in _NONE:
        return None, "none"
    return None, "pending"


def lead_payload(person: GlobalPerson, *, source: str) -> dict:
    """JSON-ready lead. Email is null unless it was already cached."""
    email, status = public_email(person)
    parts = [person.city, person.region, person.country_code]
    location = ", ".join(part for part in parts if part) or None
    enriched = person.enriched_at
    return {
        "id": person.id,
        "name": person.full_name,
        "title": person.title,
        "seniority": person.seniority,
        "company": person.company_name,
        "company_domain": person.domain,
        "industry": person.industry,
        "location": location,
        "country_code": person.country_code,
        "profile_url": person.profile_url,
        "email": email,
        "email_status": status,
        "email_confidence": person.email_confidence if email else None,
        "enriched_at": _iso(enriched),
        "source": source,
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat(timespec="seconds") + "Z"
