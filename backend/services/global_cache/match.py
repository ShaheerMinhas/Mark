"""Indexed cache search. Filtering happens in SQL, not by loading the table."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.orm import Session, joinedload

from sqlalchemy import and_, case, or_

from backend.models import DistributionSlot, GlobalPerson, GlobalPersonTechnology, LeadAllocation
from backend.services.global_cache.normalize import country_code, normalize_domain, normalize_technology


@dataclass
class CacheQuery:
    country_codes: list[str] = field(default_factory=list)
    industries: list[str] = field(default_factory=list)
    seniorities: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)
    domain: str | None = None
    #: Employer names the search asked for. A name that is not a domain used to
    #: constrain nothing, so cached people from any company were served.
    companies: list[str] = field(default_factory=list)
    technologies: list[str] = field(default_factory=list)
    email_statuses: list[str] = field(default_factory=list)
    size_bands: list[str] = field(default_factory=list)
    #: Case-insensitive industry fragments. Empty for the interactive search.
    industry_like: list[str] = field(default_factory=list)
    #: Match when any term appears in the title, company, industry, or function.
    keywords: list[str] = field(default_factory=list)
    updated_after: datetime | None = None
    page: int = 1
    page_size: int = 25
    #: When set, skip page math and start at this row. Used by the public API.
    offset: int | None = None
    customer_key: str | None = None
    max_recipients: int | None = None
    serve_name_only: bool = True


def _filtered(db: Session, query: CacheQuery):
    from backend.services.discovery_engine.suppression import suppressed_people_filter

    q = suppressed_people_filter(db, db.query(GlobalPerson).filter(GlobalPerson.archived_at.is_(None)))
    place_clauses = []
    if query.country_codes:
        place_clauses.append(GlobalPerson.country_code.in_(list(query.country_codes)))
    for city in query.cities:
        token = (city or "").strip()
        if token:
            like = f"%{token}%"
            place_clauses.append(GlobalPerson.city.ilike(like))
            place_clauses.append(GlobalPerson.region.ilike(like))
    if place_clauses:
        cond = place_clauses[0]
        for extra in place_clauses[1:]:
            cond = cond | extra
        q = q.filter(cond)
    if query.industries:
        q = q.filter(GlobalPerson.industry.in_(query.industries))
    if query.industry_like:
        clauses = [GlobalPerson.industry.ilike(f"%{term}%") for term in query.industry_like if term]
        if clauses:
            cond = clauses[0]
            for extra in clauses[1:]:
                cond = cond | extra
            q = q.filter(cond)
    if query.keywords:
        clauses = []
        for term in query.keywords:
            if not term:
                continue
            like = f"%{term}%"
            clauses.append(GlobalPerson.title.ilike(like))
            clauses.append(GlobalPerson.company_name.ilike(like))
            clauses.append(GlobalPerson.industry.ilike(like))
            clauses.append(GlobalPerson.job_function.ilike(like))
        if clauses:
            cond = clauses[0]
            for extra in clauses[1:]:
                cond = cond | extra
            q = q.filter(cond)
    if query.seniorities:
        q = q.filter(GlobalPerson.seniority.in_(query.seniorities))
    if query.functions:
        q = q.filter(GlobalPerson.job_function.in_(query.functions))
    company_clauses = []
    if query.companies:
        from backend.services.discovery.titles import company_core

        for name in query.companies:
            core = " ".join(company_core(name))
            if core:
                company_clauses.append(GlobalPerson.company_name.ilike(f"%{core}%"))
    if query.domain and company_clauses:
        # A company filter of "uworx.co.uk" should keep cached people stored as
        # UWorx even when the domain column is empty.
        domain_or_name = GlobalPerson.domain == query.domain
        for clause in company_clauses:
            domain_or_name = domain_or_name | clause
        q = q.filter(domain_or_name)
    elif query.domain:
        q = q.filter(GlobalPerson.domain == query.domain)
    elif company_clauses:
        cond = company_clauses[0]
        for extra in company_clauses[1:]:
            cond = cond | extra
        q = q.filter(cond)
    if query.email_statuses:
        q = q.filter(GlobalPerson.email_status.in_(query.email_statuses))
    if query.size_bands:
        q = q.filter(GlobalPerson.size_band.in_(query.size_bands))
    if query.updated_after is not None:
        q = q.filter(GlobalPerson.updated_at >= query.updated_after)
    if query.titles:
        clauses = [GlobalPerson.title_normalized.contains(title) for title in query.titles if title]
        if clauses:
            cond = clauses[0]
            for extra in clauses[1:]:
                cond = cond | extra
            q = q.filter(cond)
    if query.customer_key and query.max_recipients:
        mine = db.query(LeadAllocation.canonical_key).filter(LeadAllocation.customer_key == query.customer_key)
        q = q.outerjoin(DistributionSlot, DistributionSlot.canonical_key == GlobalPerson.canonical_key)
        q = q.filter(
            or_(
                DistributionSlot.recipient_count.is_(None),
                DistributionSlot.recipient_count < int(query.max_recipients),
                GlobalPerson.canonical_key.in_(mine),
            )
        )
    if not query.serve_name_only:
        q = q.filter(
            or_(
                and_(GlobalPerson.email.isnot(None), GlobalPerson.email != ""),
                and_(GlobalPerson.phone.isnot(None), GlobalPerson.phone != ""),
            )
        )
    if query.technologies:
        q = q.filter(
            GlobalPerson.id.in_(
                db.query(GlobalPersonTechnology.person_id).filter(
                    GlobalPersonTechnology.technology.in_(query.technologies)
                )
            )
        )
    return q


def match_people(db: Session, query: CacheQuery) -> tuple[int, list[GlobalPerson]]:
    page = max(1, int(query.page or 1))
    size = max(1, min(100, int(query.page_size or 25)))
    start = (page - 1) * size
    if query.offset is not None:
        start = max(0, int(query.offset))
    filtered = _filtered(db, query)
    total = filtered.order_by(None).count()
    contact_rank = case(
        (and_(GlobalPerson.email.isnot(None), GlobalPerson.email_status == "verified"), 0),
        (and_(GlobalPerson.phone.isnot(None), GlobalPerson.phone != ""), 1),
        (and_(GlobalPerson.email.isnot(None), GlobalPerson.email_status.in_(("found", "unverified"))), 2),
        (and_(GlobalPerson.email.isnot(None), GlobalPerson.email_status == "inferred"), 3),
        else_=4,
    )
    rows = (
        filtered.options(joinedload(GlobalPerson.company))
        .order_by(contact_rank.asc(), GlobalPerson.quality_score.desc(), GlobalPerson.updated_at.desc(), GlobalPerson.id.desc())
        .offset(start)
        .limit(size)
        .all()
    )
    return int(total), rows


def _places(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        for item in raw:
            out.extend(_places(item))
        return out
    return [part.strip() for part in str(raw).replace(";", ",").split(",") if part.strip()]


def query_from_search_filters(filters: dict) -> CacheQuery:
    """Map a customer search onto cache fields. Unmapped places do not match a guessed country."""
    filters = filters or {}
    from backend.services.discovery.queries import expand_roles, region_countries, region_key

    codes: list[str] = []
    cities: list[str] = []
    for raw in (filters.get("country"), filters.get("location"), filters.get("company_location")):
        for part in _places(raw):
            if region_key(part):
                for country in region_countries(part):
                    code = country_code(country)
                    if code and code not in codes:
                        codes.append(code)
                continue
            code = country_code(part)
            if code and code not in codes:
                codes.append(code)
                continue
            if part not in cities:
                cities.append(part)
    from backend.services.discovery.titles import normalize_title, title_aliases

    titles = []
    seen_titles: set[str] = set()
    for title in list(filters.get("job_titles") or []):
        typed = normalize_title(str(title))
        for variant in [typed, *(a for a in title_aliases(typed) if len(a) >= 3), *expand_roles(typed)]:
            text = normalize_technology(variant)
            if text and text not in seen_titles:
                seen_titles.add(text)
                titles.append(text)
    industry = (filters.get("industry") or "").strip()
    domain = normalize_domain(filters.get("company") or "")
    companies = [] if domain else _places(filters.get("company"))
    if domain:
        from backend.services.discovery.titles import domain_employer_label

        label = domain_employer_label(filters.get("company") or "")
        if label:
            companies = [label]
    return CacheQuery(
        country_codes=codes,
        industries=[industry] if industry else [],
        titles=titles,
        cities=cities,
        domain=domain,
        companies=companies,
        page=1,
        page_size=100,
    )
