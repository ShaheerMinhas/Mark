"""Correct employees must survive the required-term gate.

Search engines were returning the right people, then qualification rejected them
as ``missing_required_terms`` because the original SERP title was discarded and
the employer parse failed on country tags, skill headlines, prompt locations,
short names, and domain filters.
"""

from __future__ import annotations

import pytest

from backend.models import SearchCandidate, SearchJob, SearchJobStatus
from backend.services.discovery.extract import extract_candidate
from backend.services.discovery.qualify import Criteria, _evaluate, qualify_candidates
from backend.services.discovery.store import CandidateWriter
from backend.services.discovery.titles import company_matches
from backend.services.public_api.discover import discover_people
from backend.services.search_engines.base import SearchOutcome, SearchResponse

SNIPPET = "500+ connections on LinkedIn."
UWORX_FILTERS = {"company": "UWorx", "job_titles": ["Software Engineer"]}


def hit(title: str, slug: str, body: str = SNIPPET) -> dict:
    return {
        "title": title,
        "body": body,
        "href": f"https://www.linkedin.com/in/{slug}",
    }


def extracted(title: str, slug: str = "person"):
    candidate = extract_candidate(hit(title, slug))
    assert candidate is not None
    return candidate


def stored_from(title: str, slug: str = "person") -> SearchCandidate:
    candidate = extracted(title, slug)
    return SearchCandidate(
        search_job_id=1,
        identity_key=candidate.identity_key,
        name=candidate.name,
        title=candidate.title,
        company=candidate.company,
        location=candidate.location,
        raw_snippet=candidate.raw_snippet,
        serp_title=candidate.serp_title,
    )


@pytest.mark.parametrize(
    "title, company",
    [
        ("Sara Ahmed - Software Engineer - UWorx UK | LinkedIn", "UWorx"),
        ("Ali Khan - Software Engineer | React | Node.js | UWorx | LinkedIn", "UWorx"),
        ("Ali Khan - Senior Software Engineer | Lahore | UWorx | LinkedIn", "UWorx"),
        ("Jane Doe - Software Engineer - EY | LinkedIn", "EY"),
        (
            "Amina Shah - Software Engineer - National Bank of Pakistan | LinkedIn",
            "National Bank of Pakistan",
        ),
        (
            "Omar Ali - Software Engineer | Python | Django | AWS | Systems Limited | LinkedIn",
            "Systems Limited",
        ),
    ],
)
def test_parser_keeps_the_real_employer(title, company):
    candidate = extracted(title)
    assert candidate.company == company
    assert candidate.serp_title == title


@pytest.mark.parametrize(
    "title, prompt, filters",
    [
        (
            "Sara Ahmed - Software Engineer - UWorx UK | LinkedIn",
            "UWorx",
            UWORX_FILTERS,
        ),
        (
            "Ali Khan - Software Engineer | React | Node.js | UWorx | LinkedIn",
            "UWorx",
            UWORX_FILTERS,
        ),
        (
            "Ali Khan - Software Engineer - UWorx | LinkedIn",
            "Software Engineers at UWorx in Lahore",
            {},
        ),
        (
            "Ali Khan - Software Engineer - UWorx | LinkedIn",
            "UWorx",
            {"company": "uworx.co.uk", "job_titles": ["Software Engineer"]},
        ),
        (
            "Jane Doe - Software Engineer - EY | LinkedIn",
            "EY",
            {"company": "EY", "job_titles": ["Software Engineer"]},
        ),
        (
            "Amina Shah - Software Engineer - National Bank of Pakistan | LinkedIn",
            "National Bank of Pakistan",
            {"company": "National Bank of Pakistan", "job_titles": ["Software Engineer"]},
        ),
    ],
)
def test_correct_employees_are_not_missing_required_terms(title, prompt, filters):
    for candidate in (extracted(title), stored_from(title)):
        ok, reason, matched = _evaluate(candidate, Criteria(prompt, filters))
        assert ok, (title, reason, matched, candidate.company)
        assert reason is None


@pytest.mark.parametrize(
    "title, prompt, filters",
    [
        (
            "Ali Raza - Software Engineer - Worx Technologies | LinkedIn",
            "UWorx",
            UWORX_FILTERS,
        ),
        (
            "Ali Raza - Software Engineer - Netsol | LinkedIn",
            "Software Engineers at UWorx in Lahore",
            {},
        ),
        (
            "Ali Raza - Software Engineer - Netsol | LinkedIn",
            "UWorx",
            {"company": "uworx.co.uk", "job_titles": ["Software Engineer"]},
        ),
        (
            "Ali Raza - Software Engineer - Netsol | LinkedIn",
            "EY",
            {"company": "EY", "job_titles": ["Software Engineer"]},
        ),
    ],
)
def test_unrelated_companies_are_still_rejected(title, prompt, filters):
    ok, reason, _ = _evaluate(extracted(title, "other"), Criteria(prompt, filters))
    assert not ok and reason == "missing_required_terms"


def test_prompt_location_is_not_part_of_the_employer_name():
    criteria = Criteria("Software Engineers at UWorx in Lahore", {})
    assert criteria.required_terms == ["UWorx"]
    assert "UWorx in Lahore" not in criteria.required_terms


def test_domain_filter_matches_the_employer_name():
    assert company_matches("Sara Ahmed Software Engineer UWorx", "uworx.co.uk")
    assert not company_matches("Ali Raza Software Engineer Netsol", "uworx.co.uk")
    criteria = Criteria("UWorx", {"company": "uworx.co.uk"})
    assert "Uworx" in criteria.companies or "uworx" in {c.lower() for c in criteria.companies}


def test_app_search_persists_the_serp_title_and_qualifies(db, user):
    job = SearchJob(
        name="UWorx",
        prompt="UWorx",
        filters=UWORX_FILTERS,
        owner_id=user.id,
        status=SearchJobStatus.FILTERING,
    )
    db.add(job)
    db.commit()
    writer = CandidateWriter(db, job.id)
    hits = [
        extracted("Sara Ahmed - Software Engineer - UWorx UK | LinkedIn", "sara"),
        extracted("Ali Khan - Software Engineer | React | Node.js | UWorx | LinkedIn", "ali"),
        extracted("Ali Raza - Software Engineer - Worx Technologies | LinkedIn", "worx"),
    ]
    inserted, _ = writer.add_many(hits, query_text='"Software Engineer" "UWorx"')
    assert inserted == 3
    rows = {
        row.name: row
        for row in db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id)
    }
    assert rows["Sara Ahmed"].serp_title.startswith("Sara Ahmed")
    assert rows["Ali Khan"].company == "UWorx"
    qualify_candidates(db, search_job_id=job.id, prompt=job.prompt, filters=job.filters)
    rows = {
        row.name: row
        for row in db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id)
    }
    assert rows["Sara Ahmed"].status == "qualified"
    assert rows["Ali Khan"].status == "qualified"
    assert rows["Ali Raza"].rejection_reason == "missing_required_terms"


def test_public_api_discovery_keeps_uworx_employees(db, monkeypatch):
    hits = [
        hit("Sara Ahmed - Software Engineer - UWorx UK | LinkedIn", "sara-ahmed"),
        hit("Ali Khan - Software Engineer | React | Node.js | UWorx | LinkedIn", "ali-khan"),
        hit("Ali Raza - Software Engineer - Worx Technologies | LinkedIn", "ali-raza"),
    ]

    def found(*_args, **_kwargs):
        return SearchResponse(outcome=SearchOutcome.OK, hits=hits)

    monkeypatch.setattr("backend.services.public_api.discover.search_text", found)
    batch = discover_people(
        db,
        prompt="Software Engineer at UWorx",
        filters={"job_titles": ["Software Engineer"], "company": "UWorx", "max_results": 10},
        want=10,
        deadline=__import__("time").monotonic() + 5,
        exclude_ids=set(),
    )
    from backend.models import GlobalPerson

    people = [db.get(GlobalPerson, person_id) for person_id in batch.person_ids]
    names = {person.full_name for person in people if person is not None}
    companies = {person.full_name: person.company_name for person in people if person is not None}
    assert names == {"Sara Ahmed", "Ali Khan"}
    assert companies["Sara Ahmed"] == "UWorx"
    assert companies["Ali Khan"] == "UWorx"


def test_mcp_search_keeps_uworx_employees(db, user, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.main import app
    from backend.services.public_api.keys import create_api_key

    hits = [
        hit("Sara Ahmed - Software Engineer - UWorx UK | LinkedIn", "sara-mcp"),
        hit("Ali Raza - Software Engineer - Worx Technologies | LinkedIn", "raza-mcp"),
    ]

    def found(*_args, **_kwargs):
        return SearchResponse(outcome=SearchOutcome.OK, hits=hits)

    monkeypatch.setattr("backend.services.public_api.discover.search_text", found)
    _row, token = create_api_key(db, user, "mcp-uworx")
    with TestClient(app) as client:
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search_leads",
                    "arguments": {
                        "job_titles": ["Software Engineer"],
                        "company": "uworx.co.uk",
                        "limit": 5,
                    },
                },
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    payload = response.json()["result"]["content"][0]["text"]
    assert "Sara Ahmed" in payload
    assert "Ali Raza" not in payload
    assert "UWorx" in payload


def test_cache_domain_filter_serves_people_named_uworx(db):
    from backend.models import GlobalPerson
    from backend.services.global_cache.match import match_people, query_from_search_filters

    db.add_all(
        [
            GlobalPerson(
                full_name="Sara Ahmed",
                title="Software Engineer",
                title_normalized="software engineer",
                company_name="UWorx",
                city="Lahore",
                country_code="PK",
                profile_url="https://www.linkedin.com/in/sara-ahmed",
                profile_url_normalized="linkedin.com/in/sara-ahmed",
                canonical_key="k-sara",
            ),
            GlobalPerson(
                full_name="Ali Raza",
                title="Software Engineer",
                title_normalized="software engineer",
                company_name="Netsol",
                city="Lahore",
                country_code="PK",
                profile_url="https://www.linkedin.com/in/ali-raza",
                profile_url_normalized="linkedin.com/in/ali-raza",
                canonical_key="k-ali",
            ),
        ]
    )
    db.commit()
    total, rows = match_people(db, query_from_search_filters({"company": "uworx.co.uk"}))
    assert total == 1
    assert rows[0].company_name == "UWorx"
