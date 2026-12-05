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
    assert "quiet" in d.demoted()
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
