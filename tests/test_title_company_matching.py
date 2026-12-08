"""A search for two titles at one named employer.

Regression for the UWorx report: ``job_titles = ["Software Engineer", "SQAs"]`` with
``company = "UWorx"`` returned only QA people. Queries must always carry the
company, each title needs its own share of them, "SQAs" has to mean the people who
write SQA / QA Engineer / SDET on their profile, and the employer gate has to accept
"UWorx Group" while still rejecting unrelated companies.
"""

from __future__ import annotations

import re
from collections import Counter

import pytest

from backend.models import SearchCandidate, SearchJob, SearchJobStatus
from backend.services.discovery.qualify import Criteria, _evaluate, qualify_candidates
from backend.services.discovery.queries import build_query_plan, second_page
from backend.services.discovery.titles import (
    company_core,
    company_matches,
    company_variants,
    matching_title,
    normalize_title,
    title_aliases,
    title_matches,
)

PROMPT = "Employees at UWorx"
FILTERS = {
    "job_titles": ["Software Engineer", "SQAs"],
    "company": "UWorx",
    "location": "Lahore",
    "max_results": 500,
}


def plan(filters=None, prompt=PROMPT, **kwargs):
    return build_query_plan(prompt, filters if filters is not None else FILTERS, **kwargs)


# --------------------------------------------------------------------- titles


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("SQAs", "SQA"),
        ("QAs", "QA"),
        ("Software  Engineers", "Software Engineer"),
        ("CTOs", "CTO"),
        ("Sales", "Sales"),
        ("Head of Operations", "Head of Operations"),
        ("Business Analyst", "Business Analyst"),
    ],
)
def test_plural_titles_are_singularised_without_touching_real_words(typed, expected):
    assert normalize_title(typed) == expected


@pytest.mark.parametrize(
    "profile",
    [
        "Sara Khan - SQA Engineer - UWorx",
        "Bilal - QA Engineer at UWorx",
        "Ayesha - Software Quality Assurance Engineer",
        "Omar - SDET | LinkedIn",
        "Zed - Test Engineer II",
        "Hira - QA Analyst",
        "Ali - Senior SQA",
    ],
)
def test_sqa_title_matches_every_name_for_the_same_job(profile):
    assert title_matches(profile, "SQAs")
    assert title_matches(profile, "SQA")


@pytest.mark.parametrize(
    "profile",
    [
        "Ali Khan - Software Engineer - UWorx",
        "Ali - Sr. Software Engineer at UWorx",
        "Ali - Senior Software Engineer",
        "Ali - Associate Software Engineer",
        "Ali - Software Engineer II",
        "Ali - Lead Software Engineer",
        "Ali - Software-Engineer",
        "Ali - Software Developer",
    ],
)
def test_software_engineer_matches_seniority_variants(profile):
    assert title_matches(profile, "Software Engineer")


@pytest.mark.parametrize(
    "profile, title",
    [
        ("Usman - Product Manager", "Software Engineer"),
        ("Qatar Airways cabin crew", "SQAs"),
        ("Ali - Software Engineer", "SQAs"),
        ("Sara - SQA Engineer", "Software Engineer"),
        ("Ali - Junior Software Engineer", "Senior Software Engineer"),
        ("Ali - Software Engineer", "Marketing Manager"),
    ],
)
def test_titles_do_not_match_other_jobs(profile, title):
    assert not title_matches(profile, title)


def test_a_typed_seniority_is_kept_on_aliases_and_in_matching():
    assert title_aliases("Senior SQA")[:3] == ["Senior SQA", "Senior QA Engineer", "Senior Software Quality Assurance"]
    assert title_matches("Sr. QA Engineer at UWorx", "Senior SQA")
    assert not title_matches("QA Engineer at UWorx", "Senior SQA")


def test_matching_title_says_which_title_a_person_answers():
    titles = ["Software Engineer", "SQA"]
    assert matching_title("Ali - Software Engineer", titles) == "Software Engineer"
    assert matching_title("Sara - QA Engineer", titles) == "SQA"
    assert matching_title("Usman - Accountant", titles) == ""


def test_sqa_aliases_cover_the_documented_names():
    names = {alias.lower() for alias in title_aliases("SQAs")}
    assert {"sqa", "qa engineer", "software quality assurance", "sdet", "test engineer", "qa"} <= names


# ------------------------------------------------------------------ employers


@pytest.mark.parametrize(
    "text",
    [
        "Ramsha Amir - Software Engineer - Uworx",
        "Waleed Ali - UWorx Group",
        "Sara - QA at UWORX LTD",
        "Hira - SQA at U Worx",
        "Hira - SQA at U-Worx Pvt Ltd",
        "uworx.co.uk careers",
        "Engineer @ UWorx Technologies",
    ],
)
def test_company_gate_accepts_close_variants(text):
    assert company_matches(text, "UWorx")
    assert company_matches(text, "UWorx Group")
    assert company_matches(text, "uworx")


@pytest.mark.parametrize(
    "text",
    [
        "Ali - Software Engineer - Worx Technologies",
        "Ali - Software Engineer - Uworks",
        "Ali - Software Engineer - Netsol",
        "Ali - Software Engineer at a Lahore startup",
    ],
)
def test_company_gate_rejects_unrelated_companies(text):
    assert not company_matches(text, "UWorx")


def test_a_company_that_is_only_generic_words_keeps_its_ending():
    assert company_matches("Dev at Systems Ltd", "Systems Limited")
    assert not company_matches("Dev at Netsol Systems", "Systems Limited")


def test_company_core_and_variants():
    assert company_core("UWorx Group") == company_core("Uworx Ltd") == ["uworx"]
    assert company_variants("UWorx") == ["UWorx", "UWorx Group", "UWorx Ltd"]
    assert company_variants("UWorx Group")[:2] == ["UWorx Group", "UWorx"]


# ----------------------------------------------------------------- query plan


def test_every_query_carries_the_company():
    specs = plan()
    assert specs
    assert all(re.search(r"(?i)uworx", spec.text) for spec in specs), [
        spec.text for spec in specs if not re.search(r"(?i)uworx", spec.text)
    ]


def test_company_is_kept_when_an_industry_is_also_set():
    specs = plan({**FILTERS, "industry": "Technology"})
    assert all(re.search(r"(?i)uworx", spec.text) for spec in specs)
    # The industry may refine a late query, but never replaces the company and
    # never leads the plan.
    assert all("Technology" not in spec.text for spec in specs if spec.priority < 3)
    assert not any(re.search(r'Technology "Lahore"$', spec.text) and "UWorx" not in spec.text for spec in specs)


def test_company_is_kept_without_a_location():
    no_place = {k: v for k, v in FILTERS.items() if k != "location"}
    specs = plan(no_place)
    assert all(re.search(r"(?i)uworx", spec.text) for spec in specs)
    # No fan-out across US states and countries for a named employer.
    assert not any("California" in spec.text or "Germany" in spec.text for spec in specs)


def test_plan_searches_each_title_by_its_own_name_and_aliases():
    texts = [spec.text for spec in plan()]
    joined = "\n".join(texts)
    assert '"Software Engineer" "UWorx"' in joined
    assert '"SQA" "UWorx"' in joined  # plural normalised
    assert "SQAs" not in joined
    for alias in ("QA Engineer", "Software Quality Assurance", "SDET", "Test Engineer"):
        assert f'"{alias}" "UWorx"' in joined
    assert '"Senior Software Engineer" "UWorx"' in joined


def test_plan_varies_the_company_spelling_instead_of_dropping_it():
    joined = "\n".join(spec.text for spec in plan())
    assert '"UWorx Group"' in joined
    assert '"UWorx Ltd"' in joined


def test_each_title_gets_a_fair_share_of_the_queries():
    specs = plan()
    share = Counter(spec.title for spec in specs)
    assert set(share) == {"Software Engineer", "SQA"}
    total = sum(share.values())
    assert min(share.values()) / total >= 0.4, share
    # The same holds for the part of the plan that survives a tight budget.
    for limit in (8, 16, 24):
        head = Counter(spec.title for spec in specs[:limit])
        assert min(head.values()) / limit >= 0.4, (limit, head)


def test_a_small_budget_still_covers_both_titles():
    specs = plan(max_queries=6)
    assert {spec.title for spec in specs} == {"Software Engineer", "SQA"}


def test_second_page_keeps_the_title():
    assert second_page(plan()[0]).title == plan()[0].title


def test_titles_written_only_in_the_prompt_are_split_on_commas():
    specs = build_query_plan("Software Engineer, SQAs at UWorx", {"company": "UWorx"})
    owners = {spec.title for spec in specs}
    assert owners == {"Software Engineer", "SQA"}


def test_plan_without_a_company_is_unchanged_in_shape():
    specs = build_query_plan(
        "Marketing managers in Swedish logistics companies",
        {"job_titles": ["Marketing Manager"], "location": "Sweden", "industry": "logistics"},
    )
    assert any('"Marketing Director"' in spec.text for spec in specs)


# -------------------------------------------------------------- qualification


def _candidate(name, title, company, snippet="", location="Lahore, Pakistan"):
    return SearchCandidate(
        search_job_id=1,
        identity_key=f"test-{name}",
        name=name,
        title=title,
        company=company,
        location=location,
        raw_snippet=snippet,
    )


CRITERIA_FILTERS = {"job_titles": ["Software Engineer", "SQAs"], "company": "UWorx", "location": "Lahore"}


def test_criteria_normalises_the_plural_title():
    criteria = Criteria(PROMPT, CRITERIA_FILTERS)
    assert criteria.job_titles == ["Software Engineer", "SQA"]


@pytest.mark.parametrize(
    "name, title, company, expected_title",
    [
        ("Ramsha Amir", "Software Engineer", "Uworx", "Software Engineer"),
        ("Sara Khan", "SQA Engineer", "UWorx Group", "SQA"),
        ("Bilal Ahmed", "Senior Software Engineer", "UWorx Ltd", "Software Engineer"),
        ("Faiza Khan", "Software Quality Assurance Engineer", "UWorx", "SQA"),
        ("Omar Sheikh", "SDET", "U Worx", "SQA"),
    ],
)
def test_both_titles_qualify_at_a_variant_of_the_company(name, title, company, expected_title):
    candidate = _candidate(name, title, company, f"{title} at {company} · Lahore, Pakistan")
    ok, reason, matched = _evaluate(candidate, Criteria(PROMPT, CRITERIA_FILTERS))
    assert ok, (reason, matched)
    assert matched["matched_title"] == expected_title


def test_unrelated_company_is_still_rejected():
    candidate = _candidate("Ali Raza", "Software Engineer", "Worx Technologies", "Software Engineer at Worx Technologies")
    ok, reason, _ = _evaluate(candidate, Criteria(PROMPT, CRITERIA_FILTERS))
    assert not ok and reason == "missing_required_terms"


def test_wrong_title_at_the_right_company_is_rejected():
    candidate = _candidate("Hamza Iqbal", "Accountant", "UWorx", "Accountant at UWorx")
    ok, reason, _ = _evaluate(candidate, Criteria(PROMPT, CRITERIA_FILTERS))
    assert not ok and reason == "title_mismatch"


def test_qualification_treats_both_titles_alike(db, user):
    job = SearchJob(
        name="UWorx",
        prompt=PROMPT,
        filters=CRITERIA_FILTERS,
        owner_id=user.id,
        status=SearchJobStatus.FILTERING,
    )
    db.add(job)
    db.commit()
    rows = [
        ("Ramsha Amir", "Software Engineer", "Uworx"),
        ("Bilal Ahmed", "Sr. Software Engineer", "UWorx Group"),
        ("Sara Khan", "SQA Engineer", "UWorx Group"),
        ("Omar Sheikh", "SDET", "UWorx"),
        ("Zoya Malik", "QA Analyst", "UWorx Ltd"),
        ("Nobody Else", "Software Engineer", "Other Co"),
        ("Not Eng", "Accountant", "UWorx"),
    ]
    for name, title, company in rows:
        db.add(
            SearchCandidate(
                search_job_id=job.id,
                identity_key=f"li:{name}",
                name=name,
                title=title,
                company=company,
                location="Lahore, Pakistan",
                linkedin_url=f"https://www.linkedin.com/in/{name.lower().replace(' ', '-')}",
                raw_snippet=f"{title} at {company} · Lahore, Pakistan",
                status="discovered",
            )
        )
    db.commit()
    qualify_candidates(db, search_job_id=job.id, prompt=job.prompt, filters=job.filters)
    result = {r.name: r for r in db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id)}
    qualified = {n for n, r in result.items() if r.status == "qualified"}
    assert qualified == {"Ramsha Amir", "Bilal Ahmed", "Sara Khan", "Omar Sheikh", "Zoya Malik"}
    assert result["Nobody Else"].rejection_reason == "missing_required_terms"
    assert result["Not Eng"].rejection_reason == "title_mismatch"
    per_title = Counter(result[n].filter_match["matched_title"] for n in qualified)
    assert per_title == {"Software Engineer": 2, "SQA": 3}


# --------------------------------------------------------------- shared cache


def test_cache_query_names_the_company_and_the_aliases():
    from backend.services.global_cache.match import query_from_search_filters

    query = query_from_search_filters(CRITERIA_FILTERS)
    assert query.companies == ["UWorx"]
    assert {"software engineer", "sqa", "qa engineer", "sdet"} <= set(query.titles)
    # Two-letter aliases would match "Qatar" inside any title.
    assert "qa" not in query.titles


def test_cache_does_not_serve_people_from_other_companies(db):
    from backend.models import GlobalPerson
    from backend.services.global_cache.match import match_people, query_from_search_filters

    def person(i, company):
        return GlobalPerson(
            full_name=f"Person {i}",
            title="Software Engineer",
            title_normalized="software engineer",
            company_name=company,
            city="Lahore",
            country_code="PK",
            profile_url=f"https://www.linkedin.com/in/person-{i}",
            profile_url_normalized=f"linkedin.com/in/person-{i}",
            canonical_key=f"k{i}",
        )

    db.add_all([person(1, "UWorx Group"), person(2, "Uworx"), person(3, "Netsol Technologies")])
    db.commit()
    total, rows = match_people(db, query_from_search_filters(CRITERIA_FILTERS))
    assert {r.company_name for r in rows} == {"UWorx Group", "Uworx"}
    assert total == 2


# ------------------------------------------------------------- city + country


@pytest.mark.parametrize(
    "location, verdict",
    [
        ("Lahore", "match"),
        ("Lahore, Pakistan", "match"),
        ("Lahore, Punjab, Pakistan", "match"),
        ("Karachi, Pakistan", "conflict"),
        ("Ottawa, Canada", "conflict"),
    ],
)
def test_a_city_search_accepts_the_city_with_its_own_country(location, verdict):
    from backend.lead_finder import location_verdict

    assert location_verdict(location, "", "Lahore", "Employees at UWorx") == verdict
