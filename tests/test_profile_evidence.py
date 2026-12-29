"""Each candidate is judged on their own profile text.

Search engines glue several LinkedIn results into one title and snippet. Another
person's past job, role, or city must not decide this candidate. Role
abbreviations are not employers, and the displayed title is the person's own.
"""

from __future__ import annotations

from backend.models import SearchCandidate, SearchJob, SearchJobStatus
from backend.services.discovery.extract import extract_candidate
from backend.services.discovery.merge import trim_other_people
from backend.services.discovery.qualify import qualify_candidates
from backend.services.discovery.store import CandidateWriter

FILTERS = {
    "job_titles": ["Software Engineer", "SQAs"],
    "company": "UWorx",
    "location": "Lahore",
}


def hit(slug: str, title: str, body: str) -> dict:
    return {"href": f"https://www.linkedin.com/in/{slug}", "title": title, "body": body}


def _job(db, user) -> SearchJob:
    job = SearchJob(
        name="UWorx Lahore",
        prompt="Employees at UWorx",
        filters=FILTERS,
        owner_id=user.id,
        status=SearchJobStatus.FILTERING,
    )
    db.add(job)
    db.commit()
    return job


def _qualify_one(db, user, slug: str, title: str, body: str) -> SearchCandidate:
    job = _job(db, user)
    candidate = extract_candidate(hit(slug, title, body))
    assert candidate is not None
    CandidateWriter(db, job.id).add_many([candidate], query_text="q")
    qualify_candidates(db, search_job_id=job.id, prompt=job.prompt, filters=job.filters)
    return db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id).one()


def test_other_persons_previous_job_does_not_reject_a_current_engineer(db, user):
    row = _qualify_one(
        db,
        user,
        "nadia-karim",
        "Nadia Karim - Senior Software Engineer @ Uworx | Java ...Omar Sheikh - TPM @ Northwind ...",
        "Senior Software Engineer @ Uworx | Java | SpringBoot · Experience: UWorx Group · "
        "Location: Lahore · 500+... Previously, I was Team Lead at UWorx Group. Now at Northwind.",
    )
    assert row.status == "qualified", (row.rejection_reason, row.title, row.company, row.location)
    assert "uworx" in (row.company or "").lower()
    assert "Lahore" in (row.location or "")
    assert "Senior" in (row.title or "")


def test_other_persons_role_does_not_qualify_a_founder_abroad(db, user):
    row = _qualify_one(
        db,
        user,
        "sana-malik",
        "Sana Malik - Founder at UWorx Group | LinkedIn",
        "Founder at UWorx Group · Experience: UWorx Group · Location: Coventry · "
        "500+ connections on LinkedIn. View Sana Malik’s profile on LinkedIn. "
        "View Omar Sheikh’s profile on LinkedIn. I’m a Senior Java Full-Stack Engineer.",
    )
    assert row.status == "rejected"
    assert row.rejection_reason == "title_mismatch"


def test_exhibition_city_and_another_persons_city_are_not_this_location(db, user):
    row = _qualify_one(
        db,
        user,
        "hira-qureshi",
        "Hira Qureshi - QA Engineer | Manual Testing ...Bilal Ahmed - Quality Analyst at UWorx Group",
        "UWorx is Exhibiting at the Retail Technology Show 2025 in London this April! "
        "I'm Hira, a Software Quality Assurance Engineer at UWorx Group. "
        "Location: Lahore · 500+ connections on LinkedIn.",
    )
    assert row.status == "qualified", (row.rejection_reason, row.location, row.title)
    assert "London" not in (row.location or "")
    assert "Lahore" in (row.location or "")


def test_sqae_is_a_role_not_a_conflicting_employer(db, user):
    row = _qualify_one(
        db,
        user,
        "ayesha-noor",
        "Ayesha Noor - SQAE | UWorx Group | LinkedIn",
        "Software Quality Assurance Engineer (SQAE) at UWorx Group. Location: Lahore.",
    )
    assert row.status == "qualified", (row.rejection_reason, row.company, row.title)
    assert row.company and "SQAE" not in row.company
    assert "UWorx" in row.company


def test_truncated_headline_word_is_not_a_second_employer(db, user):
    row = _qualify_one(
        db,
        user,
        "ayesha-qureshi",
        "Ayesha Qureshi - ISTQB Certified Tester | Software ... | LinkedIn",
        "ISTQB Certified Tester | Software Quality Assurance Engineer · "
        "Experience: UWorx Group · Location: Lahore, Pakistan",
    )
    assert row.status == "qualified", (row.rejection_reason, row.company, row.title)
    assert "uworx" in (row.company or "").lower()
    assert "software" != (row.company or "").strip().lower()


def test_quality_analyst_counts_as_qa(db, user):
    row = _qualify_one(
        db,
        user,
        "zain-arif",
        "Zain Arif - Quality Analyst at UWorx Group | LinkedIn",
        "Quality Analyst at UWorx Group. Built automation frameworks. Location: Lahore.",
    )
    assert row.status == "qualified", (row.rejection_reason, row.title)
    assert "UWorx" in (row.company or "")


def test_certification_headline_still_keeps_the_employer(db, user):
    row = _qualify_one(
        db,
        user,
        "lina-raza",
        "Lina Raza - ISTQB Certified | QA Engineer | UWorx | LinkedIn",
        "QA Engineer focused on manual testing and release quality.",
    )
    assert row.status == "qualified", (row.rejection_reason, row.company, row.title)
    assert "UWorx" in (row.company or "")
    assert "ISTQB" not in (row.company or "")


def test_displayed_title_prefers_the_current_headline(db, user):
    sdet = _qualify_one(
        db,
        user,
        "omar-siddiqui",
        "Omar Siddiqui - UWorx Group | LinkedIn",
        "As a Software Development Engineer in Test (SDET) at UWorx Group. Location: Lahore.",
    )
    assert sdet.status == "qualified", (sdet.rejection_reason, sdet.title)
    assert "SDET" in (sdet.title or "") or "Test" in (sdet.title or "")

    senior = _qualify_one(
        db,
        user,
        "waleed-example",
        "Samir Khan - Senior Software Engineer at UWorx Group | LinkedIn",
        "Senior Software Engineer at UWorx Group. Experienced Junior Software Engineer "
        "with a history in Python. Location: Lahore.",
    )
    assert senior.status == "qualified", (senior.rejection_reason, senior.title)
    assert senior.title == "Senior Software Engineer"


def test_trim_keeps_the_named_persons_opening_snippet():
    text = (
        "Senior Software Engineer at UWorx Group. Location: Lahore. "
        "Previously, I was Team Lead at Northwind."
    )
    # No second profile boundary: the person's own past-tense sentence stays,
    # and qualification can still reject a former employee.
    assert "Previously" in trim_other_people(text, "Nadia Karim")
    glued = (
        "Senior Software Engineer at UWorx · Location: Lahore · 500+... "
        "Previously, I was Team Lead at UWorx Group."
    )
    assert "Previously" not in trim_other_people(glued, "Nadia Karim")
