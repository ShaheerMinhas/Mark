"""Stage B — qualification.

The previous pipeline dropped a candidate by returning early from its extraction
loop, so there was no record of how many people were found or why they were
discarded. Here every candidate keeps its row and gains a ``relevance_score``,
a ``filter_match`` breakdown and, when rejected, a ``rejection_reason``.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Sequence

from sqlalchemy.orm import Session

from backend.lead_finder import (
    _activity_status,
    _as_list,
    _business_associated,
    _query_job_titles,
    location_conflicts,
    location_verdict,
    person_location_matches,
    _hit_matches_terms,
    _hit_matches_titles,
    _role_from_snippet,
    _has_marketing_cue,
    _matches_sector,
    _relevance_score,
    _required_terms,
    _sector_terms,
    _serp_title_head,
    _wants_marketing,
    _wants_usa,
)
from backend.models import CandidateStatus, SearchCandidate
from backend.services.CompanyModule.finder import is_usable_company
from backend.services.discovery.titles import employer_search_names, matching_title, mentions_company, title_matches
from backend.services.discovery.queries import (
    _extend_unique,
    expand_company,
    expand_geography,
    expand_industry,
)

logger = logging.getLogger(__name__)


class RejectionReason:
    MISSING_TERMS = "missing_required_terms"
    TITLE_MISMATCH = "title_mismatch"
    NO_COMPANY = "no_usable_company"
    BELOW_SCORE = "below_minimum_score"
    FOREIGN_COLLISION = "foreign_name_collision"
    LOCATION_MISMATCH = "location_mismatch"


# Hard gates disqualify outright: the user named a company we did not match, the
# role is not the one asked for, or there is no employer when one was required.
# Everything else is a soft signal that moves the score instead of deleting the
# candidate — a "Marketing Manager at Nordic Freight AB" should rank below an
# explicit logistics match for a logistics search, not disappear from it.
SECTOR_MATCH_BONUS = 0.06
SECTOR_MISS_PENALTY = 0.18
LOCATION_MATCH_BONUS = 0.04
LOCATION_MISS_PENALTY = 0.15
#: The query already named the place, so a profile that simply does not state
#: one (common in SERP snippets) is a weak miss for a region or country search.
LOCATION_UNSTATED_PENALTY = 0.06
ROLE_FOCUS_MISS_PENALTY = 0.10
INACTIVE_PENALTY = 0.05
#: A failed company parse is a gap in our data, not evidence the person is wrong.
#: Enrichment resolves the employer later, so rank these down instead of dropping
#: them — on live searches this gate alone discarded ~40% of the candidate pool.
NO_COMPANY_PENALTY = 0.12
#: When the user named an employer, a clear match should rise; a miss should drop
#: but not delete — missing company parse is common on SERP snippets.
COMPANY_MATCH_BONUS = 0.10
COMPANY_MISS_PENALTY = 0.08

#: Rank floor after hard gates. Title already matched; sector/location only
#: move the person up or down the list instead of deleting them. Live pools were
#: throwing away ~60% of title-matched people as ``below_minimum_score``.
DEFAULT_MIN_SCORE = 0.22

#: Soft signals must not stack into a hard reject. Two misses used to subtract
#: 0.33 and dump a correct title below the cut.
MAX_SOFT_PENALTY = 0.22

#: SERP hits for Pakistani universities that are actually foreign namesakes.
_FOREIGN_COLLISION = re.compile(
    r"(?i)\b(namibia|windhoek|nust\.na|university of montana|\bmso\.umt\.edu\b|"
    r"missoula|central university of punjab|cup\.edu\.in|bathinda|"
    r"greater jaipur|jaunpur)\b"
)


class Criteria:
    """Precomputed matching rules, derived once per search."""

    def __init__(self, prompt: str, filters: dict[str, Any] | None) -> None:
        f = filters or {}
        self.prompt = prompt or ""
        self.location = str(f.get("location") or "")
        self.industry = str(f.get("industry") or "")
        self.company = str(f.get("company") or "")
        self.companies = _as_list(self.company)
        for named in list(self.companies):
            self.companies = _extend_unique(self.companies, employer_search_names(named))
            self.companies = _extend_unique(self.companies, expand_company(named))
        self.industries = _as_list(self.industry)
        self.job_titles = _query_job_titles(_as_list(f.get("job_titles")), self.prompt)
        self.required_terms = _required_terms(
            self.prompt, companies=self.companies, industries=self.industries
        )
        # Qualification has to recognise the same vocabulary discovery searched
        # with. Without this, widening the query plan to "freight"/"shipping" finds
        # people and then rejects them for not saying "logistics" — on a live run
        # that dropped the qualification rate from 55% to 19%.
        self.sector_terms = _extend_unique(
            _sector_terms(self.prompt, self.industry, self.company),
            expand_industry(self.industry or self.prompt),
        )
        self.nearby_places = expand_geography(self.location, self.prompt)
        self.wants_marketing = _wants_marketing(self.prompt, self.job_titles)
        self.wants_us = _wants_usa(self.location, self.prompt)
        self.active_only = bool(f.get("active_only", False))
        self.business_only = bool(f.get("business_only", False))
        # A separate opt-in key: the API fills ``business_only`` with a default on
        # every search, so its presence cannot signal that the user asked for it.
        self.require_company = bool(f.get("require_company", False))
        self.min_score = float(f.get("min_relevance_score") or DEFAULT_MIN_SCORE)
        loc_l = self.location.lower()
        self.guard_pakistan = bool(
            re.search(r"(?i)\bpakistan\b", self.prompt)
            or loc_l in {
                "pakistan", "lahore", "islamabad", "karachi", "faisalabad",
                "rawalpindi", "multan", "peshawar", "gujranwala",
            }
            or any(
                re.search(r"(?i)\b(nust|lums|umt|ucp|fast|nuces|uet)\b", c)
                for c in self.companies
            )
        )


def _looks_like_place(field: str) -> bool:
    from backend.lead_finder import _looks_like_location

    return _looks_like_location(field)


def _looks_like_role_safe(value: str) -> bool:
    from backend.lead_finder import _looks_like_role

    return _looks_like_role(value)


def _looks_like_bad_employer(value: str) -> bool:
    from backend.lead_finder import _looks_like_skill
    from backend.services.discovery.merge import looks_like_certification

    text = (value or "").strip()
    if not text or looks_like_certification(text) or _looks_like_skill(text):
        return True
    return not is_usable_company(text)


_PRIOR_ROLE = re.compile(
    r"(?i)\b(looking for (?:a |an )?new|open to work|seeking (?:a |an )?new|"
    r"prior role|previous(?:ly)?(?: worked)?|former(?:ly)?|ex-)\b"
)


_FOLLOWER_ONLY = re.compile(r"(?i)(?:•|\|)\s*[\d,.]+\s*[KkMm]?\s*followers")


def _follower_mention_only(text: str, companies: Sequence[str]) -> bool:
    """A company page follow is not employment."""
    blob = text or ""
    if not _mentions_requested_company(companies, blob):
        return False
    for company in companies:
        token = re.escape((company or "").strip())
        if token and re.search(rf"(?i)\b(?:at|@|experience:)\s*{token}\b", blob):
            return False
    return bool(_FOLLOWER_ONLY.search(blob)) and not re.search(
        r"(?i)\b(?:software|qa|sqa|quality|engineer|developer).{0,40}\b(?:at|@)\b",
        blob,
    )


def _employed_at_requested(title: str, body: str, companies: Sequence[str]) -> bool:
    blob = f"{title} {body}"
    if _follower_mention_only(blob, companies):
        return False
    return _hit_matches_terms(title, body, list(companies))


def _prior_employer_only(text: str, companies: Sequence[str]) -> bool:
    """True when the requested company is described as a past job, not the current one."""
    blob = text or ""
    if not _PRIOR_ROLE.search(blob):
        return False
    if not _mentions_requested_company(companies, blob):
        return False
    return not re.search(r"(?i)\b(current(?:ly)?|present|now at)\b", blob)


def _mentions_requested_company(companies: Sequence[str], *texts: str) -> bool:
    """True when any named employer (or alias) appears in the candidate text.

    Close variants count ("UWorx Group", "Uworx Ltd"); other companies do not.
    """
    haystack = " ".join(t for t in texts if t)
    if not haystack or not companies:
        return False
    return mentions_company(haystack, [c for c in companies if len((c or "").strip()) >= 2])


def _evaluate(candidate: SearchCandidate, criteria: Criteria) -> tuple[bool, str | None, dict]:
    """Return ``(qualified, rejection_reason, filter_match)`` for one candidate."""
    from backend.services.discovery.serp_fields import LOCATION_STATED, fill_unstated_location

    person = candidate.name or ""
    body = candidate.raw_snippet or ""
    role = candidate.title or ""
    company = candidate.company or ""
    from backend.lead_finder import _sanitize_serp_title
    from backend.services.discovery.merge import LOCATION_CONFLICT, looks_like_certification, trim_other_people

    raw_titles = [
        trim_other_people(_sanitize_serp_title(part), person)
        for part in re.split(r"\s+·\s+", getattr(candidate, "serp_title", None) or "")
        if part.strip()
    ]
    serp_title = " · ".join(part for part in raw_titles if part)
    body = trim_other_people(body, person) or body
    if looks_like_certification(company) or _looks_like_bad_employer(company):
        company = ""
        candidate.company = None
    if role and company and role.strip().lower() == company.strip().lower():
        role = ""
        candidate.title = None
    if not company:
        from backend.lead_finder import _company_from_snippet

        recovered_company = _company_from_snippet(body, name=person) or _company_from_snippet(serp_title, name=person)
        if recovered_company and not _looks_like_bad_employer(recovered_company):
            company = recovered_company
            candidate.company = recovered_company
    if serp_title:
        from backend.lead_finder import _looks_like_skill, _parse_linkedin_title

        _parsed_name, parsed_role, parsed_company = _parse_linkedin_title(serp_title, body)
        if parsed_company and not looks_like_certification(parsed_company) and (
            not company or _looks_like_skill(company)
        ):
            company = parsed_company
            candidate.company = parsed_company
        if not role and parsed_role:
            role = parsed_role
            candidate.title = parsed_role
    if role and company and role.strip().lower() == company.strip().lower():
        role = ""
        candidate.title = None
    if getattr(candidate, "location_source", None) != LOCATION_CONFLICT:
        location, source = fill_unstated_location(
            location=candidate.location or "",
            company=company,
            requested=criteria.location,
        )
        if location:
            candidate.location = location
            candidate.location_source = source or candidate.location_source or LOCATION_STATED
    # Keep the original SERP title. Parsed fields drop the employer when it
    # contains a country tag ("UWorx UK") or when a skill is mistaken for one.
    haystack_title = " ".join(part for part in (serp_title, person, role, company) if part).strip()
    evidence = f"{haystack_title} {candidate.location or ''} {body}"

    matched: dict[str, Any] = {}

    # --- Hard gates ---------------------------------------------------------
    # A parsed current employer decides the company gate. A past "Experience:
    # UWorx" line must not qualify someone whose headline names another firm.
    if criteria.companies and " · " in company:
        sides = [part.strip() for part in company.split(" · ") if part.strip()]
        matching = [side for side in sides if _mentions_requested_company(criteria.companies, side)]
        others = [side for side in sides if side not in matching]
        # A later misparsed employer must not erase a hit that already named
        # the requested company. Two real current employers stay a conflict.
        if matching and (
            not others
            or all(
                looks_like_certification(side)
                or _looks_like_bad_employer(side)
                or _looks_like_role_safe(side)
                or re.search(r"(?i)\b(testing|automation|manual|certified|software|quality)\b", side)
                for side in others
            )
        ):
            company = matching[0]
            candidate.company = company
            matched["required_terms"] = True
        else:
            matched["required_terms"] = False
    elif criteria.companies and company and is_usable_company(company) and not looks_like_certification(company):
        matched["required_terms"] = _mentions_requested_company(criteria.companies, company)
    elif criteria.companies:
        matched["required_terms"] = _employed_at_requested(haystack_title, body, criteria.companies)
    else:
        matched["required_terms"] = _hit_matches_terms(haystack_title, body, criteria.required_terms)
    if criteria.companies and _prior_employer_only(f"{serp_title} {body}", criteria.companies):
        matched["required_terms"] = False
    if criteria.companies and _follower_mention_only(f"{serp_title} {body}", criteria.companies) and not (
        company and _mentions_requested_company(criteria.companies, company)
    ):
        matched["required_terms"] = False
    if not matched["required_terms"]:
        return False, RejectionReason.MISSING_TERMS, matched

    matched["job_title"] = _hit_matches_titles(
        haystack_title, body, criteria.job_titles, prompt=criteria.prompt
    )
    if not matched["job_title"]:
        return False, RejectionReason.TITLE_MISMATCH, matched
    headline_role = ""
    if serp_title:
        from backend.lead_finder import _parse_linkedin_title

        _n, headline_role, _c = _parse_linkedin_title(serp_title.split(" · ")[0], "")
    own_phrase = headline_role or _role_from_snippet(body or "")
    generic = (role or "").strip().lower() in {
        "",
        "software engineer",
        "software developer",
        "sqa",
        "qa",
        "engineer",
        "junior software engineer",
    }
    if own_phrase and (generic or own_phrase.lower() in (serp_title or "").lower()):
        if (
            not criteria.job_titles
            or any(title_matches(own_phrase, title) for title in criteria.job_titles)
            or any(title_matches(f"{serp_title} {body}", title) for title in criteria.job_titles)
        ):
            if not role or own_phrase.lower() != role.lower():
                # Keep a headline title. A search alias such as "Software Engineer"
                # must not replace "SDET" or "Senior Software Engineer".
                if not role or generic or own_phrase.lower() in (serp_title or "").lower():
                    role = own_phrase
                    candidate.title = own_phrase[:255]
    if not role:
        recovered = matching_title(f"{serp_title}\n{body or ''}", criteria.job_titles)
        if recovered:
            role = recovered
            candidate.title = recovered
    # Which of the user's titles this person answers. Each is checked on its own,
    # so one title's wording never decides another's result.
    matched["matched_title"] = matching_title(
        f"{haystack_title}\n{(body or '')[:220]}", criteria.job_titles
    )

    matched["usable_company"] = is_usable_company(company)
    if criteria.require_company and not matched["usable_company"]:
        return False, RejectionReason.NO_COMPANY, matched

    # Drop clear foreign namesakes (NUST Namibia, UMT Montana, CUP India) when
    # the search is Pakistan / Pakistani-university scoped. Does not require a
    # company parse — only rejects the collision itself.
    matched["foreign_collision"] = bool(
        criteria.guard_pakistan and _FOREIGN_COLLISION.search(evidence)
    )
    if matched["foreign_collision"]:
        return False, RejectionReason.FOREIGN_COLLISION, matched

    # --- Soft signals -------------------------------------------------------
    activity, activity_boost = _activity_status(haystack_title, body)
    matched["activity_status"] = activity
    matched["business_associated"] = _business_associated(haystack_title, body, company)
    matched["sector"] = _matches_sector(
        criteria.sector_terms, name=person, company=company, role=role, body=body
    )
    # A filled-in location has to be the place asked for. A surname or a school
    # ("Dan Berlin", "HEC Paris") does not count, and a different city is rejected.
    # An empty location is a penalty, not a match: many snippets never state a city.
    field = (candidate.location or "").strip()
    place_requested = bool((criteria.location or "").strip()) or criteria.wants_us
    location_unstated = False
    if getattr(candidate, "location_source", None) == LOCATION_CONFLICT and place_requested:
        matched["location_verdict"] = "conflict"
        return False, RejectionReason.LOCATION_MISMATCH, matched
    if criteria.location.strip() and not criteria.wants_us:
        # Region and country searches: the field decides when it names a place;
        # otherwise the headline/snippet may, and only a clearly different place
        # rejects. "Coach · Bavaria" or a blank field no longer sinks a lead the
        # place-scoped query found.
        verdict = location_verdict(
            field,
            f"{role} {company} {body}",
            criteria.location,
            criteria.prompt,
            person=person,
        )
        matched["location_verdict"] = verdict
        if verdict == "conflict":
            return False, RejectionReason.LOCATION_MISMATCH, matched
        if verdict == "unknown" and field and _looks_like_place(field):
            # A stated place we cannot place inside the area: keep the old rule.
            return False, RejectionReason.LOCATION_MISMATCH, matched
        matched["location"] = verdict == "match"
        location_unstated = verdict == "unknown"
    else:
        # A filled-in location has to be the place asked for. A surname or a school
        # ("Dan Berlin", "HEC Paris") does not count, and a different city is rejected.
        # An empty location is a penalty, not a match: many snippets never state a city.
        matched["location"] = bool(field) and person_location_matches(
            field,
            criteria.location,
            criteria.prompt,
        )
        if field and place_requested and not matched["location"]:
            return False, RejectionReason.LOCATION_MISMATCH, matched
        if location_conflicts(field, criteria.location, criteria.prompt):
            return False, RejectionReason.LOCATION_MISMATCH, matched
    matched["company_match"] = (
        _mentions_requested_company(
            criteria.companies, company, haystack_title, body, candidate.location or ""
        )
        if criteria.companies
        else True
    )
    matched["role_focus"] = (
        bool(
            _has_marketing_cue(role)
            or _has_marketing_cue(_serp_title_head(haystack_title))
            or _has_marketing_cue(body[:280])
        )
        if criteria.wants_marketing
        else True
    )

    score = _relevance_score(
        prompt=criteria.prompt,
        title=haystack_title,
        body=body,
        role=role,
        company=company,
        location=candidate.location or "",
        job_titles=criteria.job_titles,
        wants_marketing=criteria.wants_marketing,
        wants_us=criteria.wants_us,
    )
    score += activity_boost
    soft = 0.0
    soft += SECTOR_MATCH_BONUS if matched["sector"] else -SECTOR_MISS_PENALTY
    if matched["location"]:
        soft += LOCATION_MATCH_BONUS
    else:
        soft -= LOCATION_UNSTATED_PENALTY if location_unstated else LOCATION_MISS_PENALTY
    if criteria.companies:
        soft += COMPANY_MATCH_BONUS if matched["company_match"] else -COMPANY_MISS_PENALTY
    if not matched["role_focus"]:
        soft -= ROLE_FOCUS_MISS_PENALTY
    if not matched["usable_company"]:
        soft -= NO_COMPANY_PENALTY
    if criteria.active_only and activity == "Unknown activity" and not matched["business_associated"]:
        soft -= INACTIVE_PENALTY
    # Two independent misses (wrong city *and* sector not in the snippet) used
    # to stack past the cut-off and hide a person whose job title matched.
    score += max(soft, -MAX_SOFT_PENALTY)

    score = round(max(0.0, min(0.96, score)), 2)
    matched["relevance_score"] = score
    # Separate evidence-based breakdown (person, company, title, location, identity, email).
    title_match = 0.85 if matched["job_title"] and role else (0.55 if matched["job_title"] else 0.15)
    if criteria.wants_marketing and not matched["role_focus"]:
        title_match = max(0.2, title_match - 0.25)
    company_rel = (
        0.88
        if (matched["usable_company"] and matched["sector"] and matched["company_match"])
        else (0.68 if matched["usable_company"] and (matched["sector"] or matched["company_match"]) else (0.45 if matched["usable_company"] else 0.22))
    )
    loc_match = 0.9 if matched["location"] and candidate.location else (0.72 if matched["location"] else 0.3)
    id_conf = (
        0.92
        if (candidate.linkedin_url and person and matched["usable_company"])
        else (0.76 if candidate.linkedin_url and person else 0.45)
    )
    person_rel = round(min(0.94, max(0.2, (title_match * 0.55 + loc_match * 0.25 + (0.15 if matched["business_associated"] else 0.05)))), 2)
    matched["scores"] = {
        "person_relevance": person_rel,
        "company_relevance": round(company_rel, 2),
        "job_title_match": round(title_match, 2),
        "location_match": round(loc_match, 2),
        "identity_confidence": round(id_conf, 2),
        "email_confidence": 0.0,
    }
    if getattr(candidate, "location_source", None):
        matched["location_source"] = candidate.location_source
    if score < criteria.min_score:
        return False, RejectionReason.BELOW_SCORE, matched

    return True, None, matched


def qualify_candidates(
    db: Session,
    *,
    search_job_id: int,
    prompt: str,
    filters: dict[str, Any] | None,
    batch_size: int = 200,
) -> dict[str, int]:
    """Score and classify every unqualified candidate for a search."""
    criteria = Criteria(prompt, filters)
    stats = {"evaluated": 0, "qualified": 0, "rejected": 0}

    while True:
        batch = (
            db.query(SearchCandidate)
            .filter(
                SearchCandidate.search_job_id == search_job_id,
                SearchCandidate.status == CandidateStatus.DISCOVERED.value,
            )
            .order_by(SearchCandidate.id)
            .limit(batch_size)
            .all()
        )
        if not batch:
            break

        for candidate in batch:
            qualified, reason, matched = _evaluate(candidate, criteria)
            candidate.filter_match = matched
            candidate.relevance_score = float(matched.get("relevance_score") or 0.0)
            if qualified:
                candidate.status = CandidateStatus.QUALIFIED.value
                candidate.rejection_reason = None
                stats["qualified"] += 1
            else:
                candidate.status = CandidateStatus.REJECTED.value
                candidate.rejection_reason = reason
                stats["rejected"] += 1
            stats["evaluated"] += 1
        db.commit()

    return stats


def rejection_breakdown(db: Session, search_job_id: int) -> dict[str, int]:
    """Counts per rejection reason, for surfacing why a pool shrank."""
    from sqlalchemy import func

    rows = (
        db.query(SearchCandidate.rejection_reason, func.count(SearchCandidate.id))
        .filter(
            SearchCandidate.search_job_id == search_job_id,
            SearchCandidate.rejection_reason.isnot(None),
        )
        .group_by(SearchCandidate.rejection_reason)
        .all()
    )
    return {str(reason): int(count) for reason, count in rows}
