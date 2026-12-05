"""Europe coach volume: engine benching, quiet-engine demotion, Yandex, cooldown waits.

No test here touches the network.
"""

from __future__ import annotations

import pytest

from backend.models import SearchJob, SearchJobStatus
from backend.services.discovery import runner
import backend.services.search_engines as search_engines_pkg
from backend.services.search_engines import engines as engines_module
from backend.services.search_engines import health
from backend.services.search_engines.base import SearchOutcome, SearchResponse
from backend.services.search_engines.dispatcher import EMPTY_STREAK_DEMOTE, EngineDispatcher
from backend.services.search_engines.engines import DEFAULT_BACKENDS, DdgsEngine
from tests.test_search_engines import StubEngine, ok


@pytest.fixture(autouse=True)
def _clean_health():
    health.reset()
    yield
    health.reset()


def empty():
    return SearchResponse(SearchOutcome.EMPTY)


# --- (b) one throttled engine does not stop the others ----------------------


def test_a_rate_limited_engine_is_benched_alone_and_the_query_still_answers():
    limited = StubEngine("limited", [SearchResponse(SearchOutcome.RATE_LIMITED, detail="429")])
    healthy = StubEngine("healthy", [ok(3)])
    d = EngineDispatcher([limited, healthy])
    response = d.search("site:linkedin.com/in coach")
    assert response.ok
    assert health.is_blocked("limited")
    assert not health.is_blocked("healthy")
    assert d.all_cooling() is False


def test_discovery_waits_for_a_cooling_engine_instead_of_pausing(db, user, monkeypatch):
    job = SearchJob(
        name="wait",
        prompt="Career coaches in Germany",
        filters={"job_titles": ["Career Coach"], "location": "Germany", "max_results": 20},
        owner_id=user.id,
        status=SearchJobStatus.PENDING,
        trace_id="waittrace0000000",
    )
    db.add(job)
    db.commit()
    monkeypatch.setattr("backend.services.search_jobs.enqueue_enrichment", lambda *a, **k: None)
    monkeypatch.setattr(runner.time, "sleep", lambda _s: None)

    state = {"cooling_checks": 0}

    class FakeDispatcher:
        def all_cooling(self):
            state["cooling_checks"] += 1
            return state["cooling_checks"] == 1  # cooling once, then an engine is back

        def engine_names(self):
            return ["a#0"]

    monkeypatch.setattr(search_engines_pkg, "dispatcher", FakeDispatcher())
    monkeypatch.setattr(runner, "_soonest_engine_seconds", lambda: 20.0)
    monkeypatch.setattr(runner, "search_text", lambda q, **kw: SearchResponse(SearchOutcome.EMPTY))

    runner.run_discovery(db, job)
    db.refresh(job)
    assert job.completed_queries == job.total_queries
    assert "cooling down" not in (job.message or "").lower() or job.status != SearchJobStatus.PARTIALLY_COMPLETED


def test_a_long_cooldown_still_pauses_with_results_saved(db, user, monkeypatch):
    job = SearchJob(
        name="pause",
        prompt="Career coaches in Germany",
        filters={"job_titles": ["Career Coach"], "location": "Germany", "max_results": 20},
        owner_id=user.id,
        status=SearchJobStatus.PENDING,
        trace_id="pausetrace000000",
    )
    db.add(job)
    db.commit()
    monkeypatch.setattr("backend.services.search_jobs.enqueue_enrichment", lambda *a, **k: None)

    class AllDown:
        def all_cooling(self):
            return True

        def engine_names(self):
            return ["a#0"]

    monkeypatch.setattr(search_engines_pkg, "dispatcher", AllDown())
    monkeypatch.setattr(runner, "_soonest_engine_seconds", lambda: 600.0)
    runner.run_discovery(db, job)
    db.refresh(job)
    assert job.completed_queries == 0
    assert job.error_message == "engines_cooling"


# --- quiet engines go last ---------------------------------------------------


def test_an_engine_that_keeps_answering_empty_is_tried_last():
    quiet = StubEngine("quiet#0", [empty()])
    quiet.backend = "quiet"
    useful = StubEngine("useful#0", [ok(4)])
    useful.backend = "useful"
    d = EngineDispatcher([quiet, useful])
    for _ in range(2 * EMPTY_STREAK_DEMOTE + 1):
        assert d.search("q").ok
    before = quiet.calls
    # Rotation would start on the quiet engine half the time; demotion skips it.
    for _ in range(6):
        d.search("q")
    assert quiet.calls - before <= 1  # at most one probe


# --- Yandex ------------------------------------------------------------------


def test_yandex_is_in_the_default_rotation():
    assert "yandex" in [name for name, _ in DEFAULT_BACKENDS]


def test_yandex_engine_uses_its_own_parser_not_the_disabled_ddgs_registry(monkeypatch):
    seen = {}

    def fake_yandex(query, page):
        seen["query"], seen["page"] = query, page
        return [
            {"title": "Anna Coach - Karrierecoach | LinkedIn", "href": "https://de.linkedin.com/in/anna", "body": "Berlin"},
            {"title": "Not a profile", "href": "https://example.com/x", "body": ""},
        ]

    monkeypatch.setattr(engines_module, "_yandex_text", fake_yandex)

    class FakeDDGS:  # looks like the real library to DdgsEngine
        __module__ = "ddgs.ddgs"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    engine = DdgsEngine("yandex", 0.0)
    monkeypatch.setattr(engine, "_client", lambda: FakeDDGS())
    response = engine.fetch('site:linkedin.com/in "Karrierecoach"', max_results=25, page=1)
    assert response.ok
    assert [h["href"] for h in response.hits] == ["https://de.linkedin.com/in/anna"]
    assert seen == {"query": 'site:linkedin.com/in "Karrierecoach"', "page": 1}


def test_a_yandex_captcha_is_a_rate_limit(monkeypatch):
    def blocked(query, page):
        raise engines_module._YandexBlocked()

    monkeypatch.setattr(engines_module, "_yandex_text", blocked)

    class FakeDDGS:
        __module__ = "ddgs.ddgs"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    engine = DdgsEngine("yandex", 0.0)
    monkeypatch.setattr(engine, "_client", lambda: FakeDDGS())
    response = engine.fetch("site:linkedin.com/in coach", max_results=25, page=1)
    assert response.outcome == SearchOutcome.RATE_LIMITED


# --- (a) the coach plan is broad and multilingual ---------------------------

from backend.services.discovery.coach_terms import title_matches_coach  # noqa: E402
from backend.services.discovery.queries import build_query_plan  # noqa: E402

EUROPE = {"job_titles": ["Coach"], "location": "Europe", "max_results": 500}


def _places(specs):
    import re

    return {re.findall(r'"([^"]+)"$', s.text)[0] for s in specs if re.findall(r'"([^"]+)"$', s.text)}


def test_europe_coach_plan_has_250_to_320_queries_across_many_places():
    specs = build_query_plan("Coaches in Europe, including career, executive, life and business coaches", EUROPE)
    assert 250 <= len(specs) <= 320, len(specs)
    places = _places(specs)
    assert len(places) >= 120
    for city in ("London", "Paris", "Berlin", "Madrid", "Amsterdam", "Stockholm", "Warsaw", "Lisbon"):
        assert city in places, city
    text = " ".join(s.text for s in specs).lower()
    for term in ("career coach", "executive coach", "life coach", "business coach", "karrierecoach", "coach de dirigeants"):
        assert term in text, term
    # No seniority nonsense for coaches.
    assert "vp coach" not in text and "coach manager" not in text and "head of coach" not in text


def test_the_named_coach_kinds_lead_a_europe_plan():
    specs = build_query_plan("Coaches in Europe, including career, executive, life and business coaches", EUROPE)
    first = " ".join(s.text for s in specs[:40]).lower()
    assert "career coach" in first


def test_country_coach_plans_use_local_wording_and_many_cities():
    germany = build_query_plan("career coaches in Germany", {"job_titles": ["Career Coach"], "location": "Germany", "max_results": 500})
    france = build_query_plan("executive coaches in France", {"job_titles": ["Executive Coach"], "location": "France", "max_results": 500})
    assert len(germany) >= 120 and len(france) >= 120
    g = " ".join(s.text for s in germany)
    f = " ".join(s.text for s in france)
    assert "Karrierecoach" in g and "Laufbahnberater" in g and "Munich" in g and "Leipzig" in g
    assert "coach de dirigeants" in f and "Lyon" in f and "Bordeaux" in f
    # A career search stays on career wording.
    assert "Life Coach" not in g


def test_a_500_lead_region_search_gets_a_larger_budget_than_before():
    specs = build_query_plan("Coaches in Europe", EUROPE)
    assert len(specs) > 166


def test_non_coach_searches_keep_their_old_plan():
    specs = build_query_plan(
        "Marketing managers in Swedish logistics companies",
        {"job_titles": ["Marketing Manager"], "location": "Sweden", "industry": "logistics"},
    )
    assert specs and all("coach" not in s.text.lower() for s in specs)


# --- coach titles in many languages ----------------------------------------


def test_plain_coach_accepts_compounds_and_local_words():
    assert title_matches_coach("Marketa Burger – Karrierecoach für Jobglück", ["Coach"])
    assert title_matches_coach("Ute Möller – Laufbahnberatung & Coaching", ["Coach"])
    assert title_matches_coach("Jean Dupont - Coach professionnel certifié", ["Coach"])
    assert not title_matches_coach("Anna Lind - Marketing Manager at Nordic AB", ["Coach"])


def test_a_coach_kind_needs_that_kind_in_any_language():
    assert title_matches_coach("Marketa Burger – Karrierecoach für Jobglück mit 50+", ["Career Coach"])
    assert title_matches_coach("Hans Weber - Laufbahnberater", ["Career Coach"])
    assert title_matches_coach("Coach für berufliche Neuorientierung", ["Career Coach"])
    assert title_matches_coach("Agnès Motte - coach de dirigeants", ["Executive Coach"])
    assert title_matches_coach("Coach exécutif et d'équipes", ["Executive Coach"])
    assert not title_matches_coach("Maria Rossi - Life coach and yoga teacher", ["Executive Coach"])


def test_qualification_accepts_a_karrierecoach_for_a_career_coach_search():
    from backend.lead_finder import _hit_matches_titles

    assert _hit_matches_titles(
        "Marketa Burger – Karrierecoach für Jobglück mit 50+ | LinkedIn",
        "Du bist um die 50 und möchtest in deinem Wunschjob landen",
        ["Career Coach"],
        prompt="career coaches in Germany",
    )


# --- (c) location for region and country searches --------------------------

from backend.lead_finder import location_verdict  # noqa: E402


def test_region_location_matches_countries_cities_local_names_and_subregions():
    for field in ("Munich, Bavaria, Germany", "München, Bayern", "Bavaria", "Deutschland",
                  "Greater Paris Metropolitan Region", "Région de Paris", "Kraków, Małopolskie",
                  "Wien", "Lisboa", "Den Haag"):
        assert location_verdict(field, "", "Europe") == "match", field


def test_region_location_uses_the_snippet_when_the_field_is_blank():
    assert location_verdict("", "Executive coach. Paris, Île-de-France, France. 2K followers", "Europe") == "match"
    assert location_verdict("", "Certified coach helping leaders", "Europe") == "unknown"


def test_a_clearly_different_place_is_still_rejected():
    assert location_verdict("Greater Sacramento", "", "Europe") == "conflict"
    assert location_verdict("Toronto, Ontario, Canada", "", "Europe") == "conflict"
    assert location_verdict("Madrid, Comunidad de Madrid, Spain", "", "Germany") == "conflict"


def test_the_persons_name_is_not_a_place():
    # "Erica Madrid" lives in Sacramento.
    assert (
        location_verdict("", "Erica Madrid. Life coach at My own. Join to connect.", "Europe", person="Erica Madrid")
        == "unknown"
    )


def test_a_country_search_accepts_local_spellings():
    assert location_verdict("Köln, Nordrhein-Westfalen, Deutschland", "", "Germany") == "match"
    assert location_verdict("Lyon et périphérie", "", "France") == "match"


def test_the_engine_with_the_best_recent_yield_is_asked_first():
    a = StubEngine("a#0", [empty()])
    a.backend = "a"
    b = StubEngine("b#0", [ok(5)])
    b.backend = "b"
    d = EngineDispatcher([a, b])
    for _ in range(4):
        d.search("q")
    scores = d.yield_scores()
    assert scores["b"] > scores.get("a", 0.5)
    before_a = a.calls
    for _ in range(5):
        d.search("q")
    assert a.calls - before_a <= 1


def test_a_query_two_proven_engines_agree_is_empty_stops_there():
    engines = []
    for name in ("a", "b", "c", "d"):
        e = StubEngine(f"{name}#0", [ok(3), empty()])
        e.backend = name
        engines.append(e)
    d = EngineDispatcher(engines)
    for e in engines:  # each engine proves itself once
        d._note_answer(e, True)
        e.calls = 1
    response = d.search("q", empty_quorum=2)
    assert response.outcome == SearchOutcome.EMPTY
    assert sum(e.calls for e in engines) - 4 == 2


def test_empty_answers_from_unproven_engines_do_not_end_a_query():
    dead = []
    for name in ("a", "b", "c"):
        e = StubEngine(f"{name}#0", [empty()])
        e.backend = name
        dead.append(e)
    good = StubEngine("g#0", [ok(4)])
    good.backend = "g"
    d = EngineDispatcher([*dead, good])
    response = d.search("q", empty_quorum=2)
    assert response.ok


def test_discovery_search_text_uses_the_empty_quorum(monkeypatch):
    seen = {}

    def fake(query, **kwargs):
        seen.update(kwargs)
        return empty()

    monkeypatch.setattr(search_engines_pkg.dispatcher, "search", fake)
    from backend.services.search_engines.dispatcher import DISCOVERY_EMPTY_QUORUM, search_text

    search_text("q")
    assert seen.get("empty_quorum") == DISCOVERY_EMPTY_QUORUM


def test_an_engine_that_misses_half_the_time_goes_after_a_reliable_one():
    flaky = StubEngine("flaky#0", [ok(3), empty()])
    flaky.backend = "flaky"
    steady = StubEngine("steady#0", [ok(3)])
    steady.backend = "steady"
    d = EngineDispatcher([flaky, steady])
    for answer in (True, False, True, False):
        d._note_answer(flaky, answer)
    d._note_answer(steady, True)
    d._issued = 1  # not a probe turn
    order = [e.name for e in d._ordered_for_next_query()]
    assert order[0] == "steady#0"


def test_once_an_engine_misses_proven_engines_go_before_untried_ones():
    missed = StubEngine("missed#0", [empty()])
    missed.backend = "missed"
    proven = StubEngine("proven#0", [ok(3)])
    proven.backend = "proven"
    untried = [StubEngine(f"u{i}#0", [empty()]) for i in range(3)]
    for i, e in enumerate(untried):
        e.backend = f"u{i}"
    d = EngineDispatcher([*untried, missed, proven])
    d._note_answer(missed, False)
    d._note_answer(proven, True)
    d._issued = 1
    assert d._ordered_for_next_query()[0].name == "proven#0"


def test_a_long_linkedin_slug_still_fits_the_identity_column():
    from backend.services.identity import IDENTITY_KEY_MAX, identity_key

    url = "https://de.linkedin.com/in/bernd-ziethen-executivesearch-personalberatung-interimmanagement-50plus/en"
    key = identity_key(linkedin_url=url)
    assert key and len(key) <= IDENTITY_KEY_MAX
    assert key == identity_key(linkedin_url=url.replace("de.", "www."))
    assert identity_key(linkedin_url="https://www.linkedin.com/in/anna-lind") == "li:anna-lind"


def test_european_city_names_in_the_us_are_not_european_leads():
    from backend.lead_finder import location_verdict

    for field in (
        "Birmingham, Alabama, United States",
        "Hamburg, Arkansas, United States",
        "Athens, Ohio, United States",
        "Naples, Florida, United States",
        "Rome, Georgia, United States",
        "Geneva, Illinois, United States",
    ):
        assert location_verdict(field, "", "Europe") == "conflict", field
    assert location_verdict("Athens, Ohio, United States", "", "Germany") == "conflict"
    snippet = "Life Coach/Counselor/Educator. Schenectady, New York, United States70 connections."
    assert location_verdict("", snippet, "Europe") == "conflict"


def test_european_locations_still_match_when_a_snippet_also_names_the_us():
    from backend.lead_finder import location_verdict

    assert location_verdict("Birmingham, England, United Kingdom", "", "Europe") == "match"
    assert location_verdict("Geneva, Switzerland", "", "Europe") == "match"
    assert location_verdict("Hamburg, Germany", "", "Germany") == "match"
    other_profile = "Career coach. Berlin, Germany. 500+ connections. Jane Doe. Austin, Texas, United States"
    assert location_verdict("", other_profile, "Germany") == "match"
    assert location_verdict("", "Coach. Paris, Île-de-France, France. 500+", "France") == "match"
