"""Volume, pacing, location, phones, cache, and non-blocking enrichment.

No test here touches the network.
"""

from __future__ import annotations

import time

from backend.models import (
    EnrichmentStatus,
    GlobalPerson,
    LeadRecord,
    SearchCandidate,
    SearchJob,
    SearchJobStatus,
)
from backend.services.CompanyModule.extract import extract_profile_geo
from backend.services.PhoneModule.extract import extract_phones, normalize_phone
from backend.services.discovery.qualify import qualify_candidates
from backend.services.discovery.queries import build_query_plan, expand_geography, expand_roles
from backend.services.global_cache.publish import backfill_public_cache, publish_search
from backend.services.global_cache.serve import serve_cached_people
from backend.lead_finder import person_location_matches
from backend.services.search_engines import health
from backend.services.search_engines.base import SearchOutcome
from backend.services.search_engines.dispatcher import EngineDispatcher
from backend.services.search_engines.engines import default_engines
from backend.services.search_engines.pace import host_wait, reset as reset_pace
from tests.test_search_engines import StubEngine, ok


def test_europe_coach_plan_is_large_and_multilingual():
    specs = build_query_plan(
        "Life coaches across Europe",
        {
            "job_titles": ["Life Coach"],
            "location": "Europe",
            "max_results": 500,
        },
    )
    text = " ".join(spec.text for spec in specs)
    lowered = text.lower()
    assert len(specs) >= 120, len(specs)
    assert "lebensberater" in lowered
    assert "coach de vie" in lowered
    # Life coaching in Dutch; career wording (loopbaancoach) belongs to career searches.
    assert "levenscoach" in lowered
    assert "Berlin" in text or "Paris" in text
    assert "Madrid" in text
    assert "Amsterdam" in text


def test_a_city_list_is_kept_and_a_region_fans_out():
    cities = expand_geography("Europe")
    assert "Paris" in cities
    assert "Berlin" in cities
    assert "Madrid" in cities
    assert "Stockholm" in cities
    specs = build_query_plan(
        "Career coaches",
        {"job_titles": ["Career Coach"], "location": "London, Berlin, Paris", "max_results": 500},
    )
    text = " ".join(spec.text for spec in specs)
    assert "London" in text and "Berlin" in text and "Paris" in text


def test_coach_synonyms_include_the_languages_people_use():
    variants = {item.lower() for item in expand_roles("life coach")}
    assert "lebensberater" in variants
    assert "coach de vie" in variants
    assert "coach ejecutivo" in variants
    assert "loopbaancoach" in variants


def test_default_target_is_500_and_the_cap_is_2000():
    from backend.filters import FILTER_DEFINITIONS
    from backend.schemas import SearchFilters

    assert FILTER_DEFINITIONS["max_results"]["default"] == 500
    assert FILTER_DEFINITIONS["max_results"]["max"] == 2000
    assert SearchFilters().max_results == 500


def test_location_field_ignores_surnames_and_schools():
    assert person_location_matches("Paris, France", "Paris")
    assert person_location_matches("Berlin, Germany", "Europe")
    assert not person_location_matches("Dan Berlin", "Berlin")
    assert not person_location_matches("HEC Paris", "Paris")
    assert not person_location_matches("", "Paris")
    assert not person_location_matches("Madrid, Spain", "Paris")
    assert extract_profile_geo("Dan Berlin - Career Coach at Acme") == ""
    assert "Madrid" in extract_profile_geo("Education: HEC Paris. Location: Madrid, Spain")


def test_ip_addresses_and_id_strings_are_not_phones():
    assert normalize_phone("35.198.232.215") is None
    assert extract_phones("Server 35.198.232.215 and id 1234567890123") == []
    assert normalize_phone("+46 70 123 45 67") == "+46 70 123 45 67"


def test_replicas_share_a_host_gate_and_rotation_uses_free_engines():
    reset_pace()
    host_wait("yahoo", 6)
    host_wait("yahoo", 6)
    host_wait("brave", 6)
    from backend.services.search_engines import pace

    assert set(pace._gates) == {"yahoo", "brave"}
    names = [engine.backend for engine in default_engines()]
    assert names[0] == "yahoo"
    for backend in ("duckduckgo", "brave", "mojeek", "startpage", "wikipedia"):
        assert backend in names


def test_a_fully_benched_pool_is_cooling_down():
    first, second = StubEngine("alpha", [ok()]), StubEngine("beta", [ok()])
    dispatcher = EngineDispatcher([first, second])
    assert dispatcher.all_cooling() is False
    health.record_failure("alpha", SearchOutcome.RATE_LIMITED)
    health.record_failure("beta", SearchOutcome.RATE_LIMITED)
    assert dispatcher.all_cooling() is True


def test_qualified_people_are_cached_and_the_next_search_reads_them_first(db, user):
    job = SearchJob(
        name="Coaches",
        prompt="Life coaches in Paris",
        filters={"location": "Paris", "job_titles": ["Life Coach"], "max_results": 5},
        owner_id=user.id,
        status=SearchJobStatus.DISCOVERING,
    )
    db.add(job)
    db.commit()
    db.add(
        SearchCandidate(
            search_job_id=job.id,
            identity_key="li:ada-coach",
            name="Ada Coach",
            title="Life Coach",
            company="North Star",
            location="Paris, France",
            linkedin_url="https://www.linkedin.com/in/ada-coach",
            status="qualified",
            relevance_score=0.8,
        )
    )
    db.commit()
    assert publish_search(db, job) >= 1
    stored = db.query(GlobalPerson).filter(GlobalPerson.full_name == "Ada Coach").one()
    assert stored.profile_url_normalized
    assert stored.city == "Paris"
    assert stored.title == "Life Coach"

    again = SearchJob(
        name="Again",
        prompt="Life coaches in Paris",
        filters={"location": "Paris", "job_titles": ["Life Coach"], "max_results": 5, "enrichment_mode": "selected"},
        owner_id=user.id,
        status=SearchJobStatus.DISCOVERING,
    )
    db.add(again)
    db.commit()
    coverage = serve_cached_people(db, again)
    assert coverage.served == 1
    assert db.query(LeadRecord).filter(LeadRecord.search_job_id == again.id).count() == 1

    # The same identity published twice is still one cache row.
    assert publish_search(db, job) >= 1
    assert db.query(GlobalPerson).filter(GlobalPerson.full_name == "Ada Coach").count() == 1


def test_backfill_skips_a_private_name_and_copies_a_public_profile(db, user):
    job = SearchJob(
        name="Old",
        prompt="people",
        filters={},
        owner_id=user.id,
        status=SearchJobStatus.COMPLETED,
    )
    db.add(job)
    db.commit()
    db.add(LeadRecord(search_job_id=job.id, name="Anna Lind", email="anna@example.com"))
    db.add(
        LeadRecord(
            search_job_id=job.id,
            name="Ada Coach",
            company_name="North Star",
            work_designation="Life Coach",
            personal_location="Paris, France",
            linkedin_url="https://www.linkedin.com/in/ada-coach",
            email="ada@example.com",
            email_status="found",
            phone="35.198.232.215",
        )
    )
    db.commit()
    backfill_public_cache(db)
    names = {row.full_name for row in db.query(GlobalPerson).all()}
    assert "Anna Lind" not in names
    assert "Ada Coach" in names
    ada = db.query(GlobalPerson).filter(GlobalPerson.full_name == "Ada Coach").one()
    assert ada.email == "ada@example.com"
    assert not ada.phone


def test_wrong_city_is_rejected_and_the_location_field_is_accepted(db, user):
    job = SearchJob(
        name="Paris coaches",
        prompt="Life coaches in Paris",
        filters={"location": "Paris", "job_titles": ["Life Coach"], "active_only": False},
        owner_id=user.id,
        status=SearchJobStatus.FILTERING,
    )
    db.add(job)
    db.commit()
    db.add_all(
        [
            SearchCandidate(
                search_job_id=job.id,
                identity_key="li:dan-berlin",
                name="Dan Berlin",
                title="Life Coach",
                company="Acme Coaching",
                location="Madrid, Spain",
                linkedin_url="https://www.linkedin.com/in/dan-berlin",
                raw_snippet="Dan Berlin studied at HEC Paris.",
                status="discovered",
            ),
            SearchCandidate(
                search_job_id=job.id,
                identity_key="li:marie-paris",
                name="Marie Paris",
                title="Life Coach",
                company="Atelier",
                location="Paris, France",
                linkedin_url="https://www.linkedin.com/in/marie-paris",
                raw_snippet="Life Coach in Paris, France.",
                status="discovered",
            ),
        ]
    )
    db.commit()
    qualify_candidates(db, search_job_id=job.id, prompt=job.prompt, filters=job.filters)
    rows = {row.name: row for row in db.query(SearchCandidate).filter(SearchCandidate.search_job_id == job.id)}
    assert rows["Dan Berlin"].status == "rejected"
    assert rows["Dan Berlin"].rejection_reason == "location_mismatch"
    assert rows["Marie Paris"].status == "qualified"


def test_cancel_stops_enrichment_without_waiting_for_the_rest(db, user, monkeypatch):
    from concurrent.futures import Future

    from backend.services.discovery import enrichment

    job = SearchJob(
        name="Emails",
        prompt="coaches",
        filters={"enrichment_mode": "after_discovery"},
        owner_id=user.id,
        status=SearchJobStatus.COMPLETED,
        qualified_leads=3,
    )
    db.add(job)
    db.commit()
    for index, name in enumerate(("Ada Coach", "Bea Coach", "Cara Coach")):
        db.add(
            LeadRecord(
                search_job_id=job.id,
                identity_key=f"li:{index}",
                name=name,
                company_name="North Star",
                work_designation="Life Coach",
                linkedin_url=f"https://www.linkedin.com/in/{name.split()[0].lower()}-coach",
                enrichment_status=EnrichmentStatus.PENDING.value,
                relevance_score=0.5,
            )
        )
    db.commit()
    monkeypatch.setattr(enrichment, "ENRICHMENT_PARALLELISM", 1)

    class _InlinePool:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def submit(self, fn, *args, **kwargs):
            future = Future()
            future.set_result(fn(*args, **kwargs))
            return future

    called: list[str] = []

    def slow(snapshot, *, use_providers):
        called.append(snapshot["name"])
        if len(called) == 1:
            job.cancel_requested = True
            db.commit()
        else:
            time.sleep(5)
        return snapshot["id"], None, None, enrichment._LeadShim("", "", ""), None

    monkeypatch.setattr(enrichment, "ThreadPoolExecutor", _InlinePool)
    monkeypatch.setattr(enrichment, "_network_enrich", slow)
    started = time.monotonic()
    enrichment.run_enrichment(db, job)
    elapsed = time.monotonic() - started
    db.refresh(job)
    assert called == ["Ada Coach"]
    assert elapsed < 3, elapsed
    assert "stopped" in (job.message or "").lower()
