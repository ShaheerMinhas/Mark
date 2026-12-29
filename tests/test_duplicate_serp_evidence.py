"""Later SERP hits for the same person must be merged, not dropped.

The first result can omit the job title. A later result can name the role and
the current employer. Former employees, conflicting cities, unknown roles, and
glued text from another profile must still be rejected.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from backend.models import GlobalPerson, SearchCandidate, SearchJob, SearchJobStatus
from backend.services.discovery.extract import extract_candidate
from backend.services.discovery.qualify import Criteria, qualify_candidates
from backend.services.discovery.store import CandidateWriter
from backend.services.public_api.discover import discover_people
from backend.services.search_engines.base import SearchOutcome, SearchResponse

PROMPT = "Employees at UWorx"
FILTERS = {
    "job_titles": ["Software Engineer", "SQAs"],
    "company": "UWorx",
    "location": "Lahore",
}


def hit(slug: str, title: str, body: str) -> dict:
    return {
        "href": f"https://www.linkedin.com/in/{slug}",
        "title": title,
        "body": body,
    }


def extracted(slug: str, title: str, body: str):
    candidate = extract_candidate(hit(slug, title, body))
    assert candidate is not None
    return candidate


def _job(db, user) -> SearchJob:
    job = SearchJob(
        name="UWorx Lahore",
        prompt=PROMPT,
        filters=FILTERS,
        owner_id=user.id,
        status=SearchJobStatus.FILTERING,
    )
    db.add(job)
    db.commit()
    return job


def _qualify(db, job) -> dict[str, SearchCandidate]:
    qualify_candidates(db, search_job_id=job.id, prompt=job.prompt, filters=job.filters)
    return {
        row.name: row
        for row in db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id)
    }


THIN = (
    "Amina Rahman - UWorx Group | LinkedIn",
    "500+ connections on LinkedIn.",
)
RICH = (
    "Amina Rahman - Software Quality Assurance Engineer | LinkedIn",
    "Experienced Software Quality Assurance Engineer. · Experience: UWorx Group · Location: Lahore District",
)
FORMER_LAHORE = (
    "Hira Malik - Software Engineer - Netsol Technologies | LinkedIn",
    "Software Engineer at Netsol Technologies · Experience: UWorx Group · Location: Lahore",
)
FORMER_US_FULL = (
    "Bilal Hussain - Software Engineer - Northwind Labs | LinkedIn",
    "Software Engineer at Northwind Labs. Austin, Texas, United States. Experience: UWorx Group.",
)
FORMER_US_LOST_PLACE = (
    "Bilal Hussain - Software Engineer | LinkedIn",
    "Experience: UWorx Group. Now at Northwind Labs.",
)
UNKNOWN_ROLE = (
    "Omar Sheikh - UWorx Group | LinkedIn",
    "500+ connections on LinkedIn.",
)
CERT = (
    "Sana Iqbal - SQA Engineer | LinkedIn",
    "Experience: ISTQB ® Certified · Experience: UWorx Group · Location: Lahore",
)
GLUED = (
    "Amina Rahman - UWorx Group | LinkedIn Bilal Hussain - Software Engineer - Northwind Labs | LinkedIn",
    "Amina Rahman at UWorx Group. Bilal Hussain - Software Engineer - Northwind Labs. Austin, Texas.",
)


def test_later_hit_supplies_the_missing_role_regardless_of_order(db, user):
    for order in ((THIN, RICH), (RICH, THIN)):
        job = _job(db, user)
        writer = CandidateWriter(db, job.id)
        for title, body in order:
            writer.add_many([extracted("amina-rahman", title, body)], query_text="q")
        rows = _qualify(db, job)
        row = rows["Amina Rahman"]
        assert row.status == "qualified", (order, row.rejection_reason, row.title, row.company)
        assert row.title == "Software Quality Assurance Engineer"
        assert "UWorx" in (row.company or "")
        assert "Lahore" in (row.location or "")
        db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id).delete()
        db.commit()


def test_snippet_role_fills_an_empty_headline_title(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [
            extracted(
                "nadia-karim",
                "Nadia Karim - UWorx Group | LinkedIn",
                "Detail-oriented Software Quality Assurance Engineer. · Experience: UWorx Group · Location: Lahore",
            )
        ],
        query_text="q",
    )
    row = _qualify(db, job)["Nadia Karim"]
    assert row.status == "qualified", (row.rejection_reason, row.title)
    assert row.title in {"SQA", "Software Quality Assurance Engineer"}


def test_unknown_role_is_not_accepted_from_the_company_alone(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many([extracted("omar-sheikh", *UNKNOWN_ROLE)], query_text="q")
    row = _qualify(db, job)["Omar Sheikh"]
    assert row.status == "rejected"
    assert row.rejection_reason == "title_mismatch"


def test_former_employee_in_lahore_stays_rejected(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [
            extracted("hira-malik", "Hira Malik - UWorx Group | LinkedIn", "500+ connections on LinkedIn."),
            extracted("hira-malik", *FORMER_LAHORE),
        ],
        query_text="q",
    )
    row = _qualify(db, job)["Hira Malik"]
    assert row.status == "rejected"
    assert row.rejection_reason == "missing_required_terms"
    assert "Netsol" in (row.company or "")


def test_former_employee_keeps_a_conflicting_us_location(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [
            extracted("bilal-hussain", *FORMER_US_FULL),
            extracted("bilal-hussain", *FORMER_US_LOST_PLACE),
        ],
        query_text="q",
    )
    row = _qualify(db, job)["Bilal Hussain"]
    assert row.status == "rejected"
    assert row.rejection_reason in {"location_mismatch", "missing_required_terms"}
    assert "Austin" in (row.location or "") or "United States" in (row.location or "")


def test_certification_is_not_kept_as_the_employer(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many([extracted("sana-iqbal", *CERT)], query_text="q")
    row = _qualify(db, job)["Sana Iqbal"]
    assert row.status == "qualified", (row.rejection_reason, row.company)
    assert "UWorx" in (row.company or "")
    assert "ISTQB" not in (row.company or "")


def test_glued_title_does_not_borrow_another_persons_role(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many([extracted("amina-rahman", *GLUED)], query_text="q")
    row = _qualify(db, job)["Amina Rahman"]
    assert row.status == "rejected"
    assert row.rejection_reason == "title_mismatch"
    assert "Northwind" not in (row.company or "")
    assert "Software Engineer" not in (row.title or "")


def test_public_api_merges_duplicate_hits(db, monkeypatch):
    hits = [
        hit("amina-rahman", *THIN),
        hit("amina-rahman", *RICH),
        hit("hira-malik", *FORMER_LAHORE),
        hit("omar-sheikh", *UNKNOWN_ROLE),
    ]

    def found(*_args, **_kwargs):
        return SearchResponse(outcome=SearchOutcome.OK, hits=hits)

    monkeypatch.setattr("backend.services.public_api.discover.search_text", found)
    batch = discover_people(
        db,
        prompt=PROMPT,
        filters={**FILTERS, "max_results": 10},
        want=10,
        deadline=__import__("time").monotonic() + 5,
        exclude_ids=set(),
    )
    people = [db.get(GlobalPerson, person_id) for person_id in batch.person_ids]
    names = {person.full_name for person in people if person is not None}
    assert names == {"Amina Rahman"}
    person = next(person for person in people if person is not None)
    assert "UWorx" in (person.company_name or "")
    assert "Lahore" in (person.region or person.city or "")


def test_merged_snippet_keeps_a_role_stated_after_the_first_result(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [extracted("amina-rahman", "Amina Rahman - UWorx Group | LinkedIn", "Connections and activity. " * 20)],
        query_text="q1",
    )
    writer.add_many(
        [
            extracted(
                "amina-rahman",
                "Amina Rahman - UWorx Group | LinkedIn",
                "Experienced Software Quality Assurance Engineer at UWorx. Lahore.",
            )
        ],
        query_text="q2",
    )
    row = _qualify(db, job)["Amina Rahman"]
    assert row.status == "qualified", (row.rejection_reason, row.title, row.raw_snippet)
    assert "Quality Assurance" in (row.title or "") or row.title == "SQA"


def test_country_of_the_requested_city_is_not_a_location_conflict(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [extracted("hira-malik", "Hira Malik - Software Engineer - UWorx | LinkedIn", "Location: Pakistan")],
        query_text="q",
    )
    row = _qualify(db, job)["Hira Malik"]
    assert row.status == "qualified", (row.rejection_reason, row.location)


def test_a_foreign_city_in_the_snippet_is_rejected(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [extracted("sara-ahmed", "Sara Ahmed - Software Engineer - UWorx | LinkedIn", "Location: Oulu, Finland")],
        query_text="q",
    )
    row = _qualify(db, job)["Sara Ahmed"]
    assert row.status == "rejected"
    assert row.rejection_reason == "location_mismatch"
    assert "Oulu" in (row.location or "")


def test_prior_employer_open_to_work_is_rejected(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [
            extracted(
                "bilal-hussain",
                "Bilal Hussain - Open to work | LinkedIn",
                "Looking for a new opportunity. Prior role: Software Engineer at UWorx Group. Lahore.",
            )
        ],
        query_text="q",
    )
    row = _qualify(db, job)["Bilal Hussain"]
    assert row.status == "rejected"
    assert row.rejection_reason == "missing_required_terms"


def test_later_location_updates_the_saved_lead(db, user):
    from backend.models import LeadRecord
    from backend.services.discovery.promote import promote_qualified

    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [extracted("omar-sheikh", "Omar Sheikh - Software Engineer - UWorx | LinkedIn", "Software Engineer at UWorx.")],
        query_text="q1",
    )
    _qualify(db, job)
    promote_qualified(db, job)
    lead = db.query(LeadRecord).filter(LeadRecord.search_job_id == job.id).one()
    assert not (lead.personal_location or "").strip()
    writer.add_many(
        [
            extracted(
                "omar-sheikh",
                "Omar Sheikh - Software Engineer - UWorx | LinkedIn",
                "Software Engineer at UWorx. Location: Lahore",
            )
        ],
        query_text="q2",
    )
    _qualify(db, job)
    promote_qualified(db, job)
    db.refresh(lead)
    assert "Lahore" in (lead.personal_location or "")


def test_a_later_current_employer_is_not_left_blank(db, user):
    job = _job(db, user)
    writer = CandidateWriter(db, job.id)
    writer.add_many(
        [
            extracted(
                "nadia-karim",
                "Nadia Karim - Lead Software Engineer... | LinkedIn",
                "Senior Software Engineer at Flooid / UWorx Services. Lead Software Engineer at Northwind Labs.",
            )
        ],
        query_text="q",
    )
    row = _qualify(db, job)["Nadia Karim"]
    assert row.status == "rejected"
    assert row.rejection_reason == "missing_required_terms"
    assert "Northwind" in (row.company or "")


def test_java_backend_engineer_matches_software_engineer():
    from backend.services.discovery.titles import title_matches

    assert title_matches("Java Backend Engineer", "Software Engineer")
    assert not title_matches("Java Backend Engineer", "SQA")


def test_mcp_search_merges_duplicate_hits(db, user, monkeypatch):
    from backend.main import app
    from backend.services.public_api.keys import create_api_key

    hits = [
        hit("amina-rahman", *THIN),
        hit("amina-rahman", *RICH),
        hit("hira-malik", *FORMER_LAHORE),
    ]

    def found(*_args, **_kwargs):
        return SearchResponse(outcome=SearchOutcome.OK, hits=hits)

    monkeypatch.setattr("backend.services.public_api.discover.search_text", found)
    _row, token = create_api_key(db, user, "mcp-merge")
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
                        "job_titles": ["Software Engineer", "SQA"],
                        "company": "UWorx",
                        "location": "Lahore",
                        "limit": 5,
                    },
                },
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text
    payload = response.json()["result"]["content"][0]["text"]
    assert "Amina Rahman" in payload
    assert "Hira Malik" not in payload
