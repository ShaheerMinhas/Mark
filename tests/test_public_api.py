"""Public leads API: key auth, the 40-lead cap, and cached emails that do not block."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from backend.models import GlobalPerson, JobType, QueuedJob
from backend.services.jobqueue import JobHandle
from backend.services.public_api.keys import create_api_key
from backend.services.search_engines.base import SearchOutcome, SearchResponse
from tests.conftest import serp_hit


@pytest.fixture
def client():
    from backend.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _quiet_live_search(monkeypatch):
    """Live search must not touch the network. Individual tests replace this."""

    def empty(*_args, **_kwargs):
        return SearchResponse(outcome=SearchOutcome.EMPTY, hits=[])

    monkeypatch.setattr("backend.services.public_api.discover.search_text", empty)


@pytest.fixture
def secret(db, user):
    _row, token = create_api_key(db, user, "tests")
    return token


def _headers(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def _person(db, index: int, **overrides) -> GlobalPerson:
    fields = dict(
        full_name=f"Pat Example {index}",
        title="Head of Marketing",
        title_normalized="head of marketing",
        company_name="Acme",
        industry="Software",
        country_code="DE",
        city="Berlin",
        quality_score=float(1000 - index),
        profile_url=f"https://www.linkedin.com/in/pat-example-{index}",
    )
    fields.update(overrides)
    person = GlobalPerson(**fields)
    db.add(person)
    db.commit()
    db.refresh(person)
    return person


def test_public_api_tables_are_migrated(db):
    from backend.migrations import STEPS

    tables = set(inspect(db.bind).get_table_names())
    assert {"api_keys", "api_searches", "api_search_hits"} <= tables
    assert 8 in {version for version, _name, _step in STEPS}


def test_search_requires_a_mark_api_key(client, secret, db, user):
    body = {"job_titles": ["Head of Marketing"]}
    missing = client.post("/api/v1/leads/search", json=body)
    assert missing.status_code == 401

    bad = client.post("/api/v1/leads/search", json=body, headers=_headers("mk_live_not-a-real-key"))
    assert bad.status_code == 401

    session = client.post(
        "/api/auth/login",
        json={"email": user.email, "password": "test-password-123"},
    )
    assert session.status_code == 200
    session_token = session.json()["access_token"]
    rejected = client.post(
        "/api/v1/leads/search",
        json=body,
        headers={"Authorization": f"Bearer {session_token}"},
    )
    assert rejected.status_code == 401

    ok = client.post("/api/v1/leads/search", json=body, headers=_headers(secret))
    assert ok.status_code == 200

    header = client.post("/api/v1/leads/search", json=body, headers={"X-Api-Key": secret})
    assert header.status_code == 200

    _row, other = create_api_key(db, user, "revoke me")
    listed = client.get(
        "/api/account/api-keys",
        headers={"Authorization": f"Bearer {session_token}"},
    )
    assert listed.status_code == 200
    doomed = next(item for item in listed.json() if item["name"] == "revoke me")
    revoked = client.delete(
        f"/api/account/api-keys/{doomed['id']}",
        headers={"Authorization": f"Bearer {session_token}"},
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"]
    after = client.post("/api/v1/leads/search", json=body, headers=_headers(other))
    assert after.status_code == 401
    assert other not in listed.text


def test_page_is_capped_at_40_and_defaults_to_30(client, secret, db):
    for index in range(45):
        _person(db, index)
    default = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"]},
        headers=_headers(secret),
    )
    assert default.status_code == 200, default.text
    body = default.json()
    assert body["limit"] == 30
    assert body["returned"] == 30
    assert len(body["leads"]) == 30
    assert body["truncated"] is True
    assert body["next_offset"] == 30
    assert body["total_cached"] >= 45
    assert body["live_queries"] == 0

    full = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "limit": 40},
        headers=_headers(secret),
    )
    assert full.status_code == 200
    assert full.json()["returned"] == 40
    assert len(full.json()["leads"]) == 40

    page = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "limit": 30, "offset": 30},
        headers=_headers(secret),
    )
    assert page.status_code == 200
    assert page.json()["returned"] == 15
    assert page.json()["live_queries"] == 0

    too_many = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "limit": 41},
        headers=_headers(secret),
    )
    assert too_many.status_code == 422
    empty = client.post("/api/v1/leads/search", json={"limit": 30}, headers=_headers(secret))
    assert empty.status_code == 422


def test_cached_emails_return_immediately_and_enrichment_is_not_called(client, secret, db, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("email enrichment ran inside the request")

    monkeypatch.setattr("backend.services.EmailModule.intelligence.enrich_person", boom)
    monkeypatch.setattr("backend.services.api_email_jobs.enrich_person", boom)

    cached = _person(db, 1, email="ada@acme.test", email_status="found", email_confidence="medium")
    guessed = _person(db, 2, email="bea@acme.test", email_status="inferred", email_confidence="low")
    finished = _person(db, 3, email=None, email_status="not_found")
    waiting = _person(db, 4, email=None, email_status=None)

    started = time.perf_counter()
    response = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "limit": 4},
        headers=_headers(secret),
    )
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["returned"] == 4
    assert body["live_queries"] == 0
    assert body["duration_ms"] < 2000
    assert elapsed_ms < 2000
    by_id = {lead["id"]: lead for lead in body["leads"]}
    assert by_id[cached.id]["email"] == "ada@acme.test"
    assert by_id[cached.id]["email_status"] == "cached"
    assert by_id[guessed.id]["email"] == "bea@acme.test"
    assert by_id[guessed.id]["email_status"] == "pattern-guessed"
    assert by_id[finished.id]["email"] is None
    assert by_id[finished.id]["email_status"] == "none"
    assert by_id[waiting.id]["email"] is None
    assert by_id[waiting.id]["email_status"] == "pending"
    assert body["emails_pending"] == 1

    jobs = db.query(QueuedJob).filter(QueuedJob.job_type == JobType.API_EMAIL_ENRICHMENT.value).all()
    assert len(jobs) == 1
    assert jobs[0].payload["person_ids"] == [waiting.id]


def test_poll_picks_up_an_email_written_after_the_search(client, secret, db):
    waiting = _person(db, 7, email=None, email_status=None)
    created = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "limit": 1},
        headers=_headers(secret),
    )
    assert created.status_code == 200
    search_id = created.json()["search_id"]
    assert created.json()["leads"][0]["email_status"] == "pending"

    waiting.email = "pat@acme.test"
    waiting.email_status = "verified"
    db.commit()

    polled = client.get(f"/api/v1/leads/searches/{search_id}", headers=_headers(secret))
    assert polled.status_code == 200
    lead = polled.json()["leads"][0]
    assert lead["email"] == "pat@acme.test"
    assert lead["email_status"] == "cached"
    assert polled.json()["emails_pending"] == 0
    assert polled.json()["refreshed"] is True

    looked = client.get(f"/api/v1/leads/{waiting.id}", headers=_headers(secret))
    assert looked.status_code == 200
    assert looked.json()["email"] == "pat@acme.test"

    hidden = client.get("/api/v1/leads/999999", headers=_headers(secret))
    assert hidden.status_code == 404


def test_a_search_is_private_to_the_account(client, secret, db, user):
    from backend.auth_utils import hash_password
    from backend.models import User

    other = User(
        email="other@example.com",
        full_name="Other",
        hashed_password=hash_password("test-password-123"),
    )
    db.add(other)
    db.commit()
    db.refresh(other)
    _other_row, other_secret = create_api_key(db, other, "other")
    _person(db, 9, email="ada@acme.test", email_status="found")
    created = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "limit": 1},
        headers=_headers(secret),
    )
    search_id = created.json()["search_id"]
    lead_id = created.json()["leads"][0]["id"]
    assert client.get(f"/api/v1/leads/searches/{search_id}", headers=_headers(other_secret)).status_code == 404
    assert client.get(f"/api/v1/leads/{lead_id}", headers=_headers(other_secret)).status_code == 404
    assert user.id != other.id


def test_live_discovery_is_budgeted_and_stores_new_people(client, secret, db, monkeypatch):
    calls = {"n": 0}
    # conftest replaces time.sleep for the discovery runner, which is the time
    # module's sleep. Block on an event so the budget can actually expire.
    gate = threading.Event()

    def slow(*_args, **_kwargs):
        calls["n"] += 1
        gate.wait(3)
        return SearchResponse(outcome=SearchOutcome.EMPTY, hits=[])

    monkeypatch.setattr("backend.services.public_api.discover.search_text", slow)
    monkeypatch.setattr("backend.config.API_SEARCH_BUDGET_SECONDS", 0.35)
    started = time.perf_counter()
    try:
        response = client.post(
            "/api/v1/leads/search",
            json={"job_titles": ["Head of Marketing"], "location": "Berlin"},
            headers=_headers(secret),
        )
    finally:
        gate.set()
    elapsed = time.perf_counter() - started
    assert response.status_code == 200, response.text
    assert calls["n"] >= 1
    assert elapsed < 1.5, elapsed
    payload = response.json()
    assert payload["complete"] is False
    assert payload["discovered"] == 0
    assert payload["budget_ms"] == 350

    def found(*_args, **_kwargs):
        return SearchResponse(
            outcome=SearchOutcome.OK,
            hits=[
                serp_hit(
                    "jane-doe",
                    "Jane Doe",
                    "Head of Marketing",
                    "Acme GmbH",
                    "Head of Marketing at Acme GmbH. Berlin, Germany.",
                )
            ],
        )

    monkeypatch.setattr("backend.services.public_api.discover.search_text", found)
    monkeypatch.setattr("backend.config.API_SEARCH_BUDGET_SECONDS", 6)
    discovered = client.post(
        "/api/v1/leads/search",
        json={"job_titles": ["Head of Marketing"], "location": "Berlin", "limit": 5},
        headers=_headers(secret),
    )
    assert discovered.status_code == 200, discovered.text
    body = discovered.json()
    assert body["discovered"] >= 1
    lead = next(item for item in body["leads"] if item["source"] == "discovery")
    assert lead["email"] is None
    assert lead["email_status"] == "pending"
    stored = db.get(GlobalPerson, lead["id"])
    assert stored is not None
    assert "jane" in (stored.profile_url or "")


def test_rate_limit_returns_429(client, secret, monkeypatch):
    monkeypatch.setattr("backend.config.API_RATE_LIMIT", 2)
    headers = _headers(secret)
    body = {"job_titles": ["Head of Marketing"], "limit": 1}
    assert client.post("/api/v1/leads/search", json=body, headers=headers).status_code == 200
    assert client.post("/api/v1/leads/search", json=body, headers=headers).status_code == 200
    blocked = client.post("/api/v1/leads/search", json=body, headers=headers)
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"]
    assert "Rate limit" in blocked.json()["detail"]


def test_mcp_lists_tools_and_searches_with_the_same_key(client, secret, db):
    person = _person(db, 11, email="ada@acme.test", email_status="verified")
    denied = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert denied.status_code == 401

    init = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
        },
        headers=_headers(secret),
    )
    assert init.status_code == 200, init.text
    assert init.json()["result"]["serverInfo"]["name"] == "mark"
    assert init.json()["result"]["protocolVersion"] == "2025-03-26"

    listed = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers=_headers(secret),
    )
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert names == {"search_leads", "get_search", "get_lead"}

    called = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_leads", "arguments": {"job_titles": ["Head of Marketing"], "limit": 5}},
        },
        headers=_headers(secret),
    )
    assert called.status_code == 200, called.text
    assert called.json()["result"]["isError"] is False
    assert "ada@acme.test" in called.json()["result"]["content"][0]["text"]

    one = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_lead", "arguments": {"lead_id": person.id}},
        },
        headers=_headers(secret),
    )
    assert one.status_code == 200
    assert "ada@acme.test" in one.json()["result"]["content"][0]["text"]

    note = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=_headers(secret),
    )
    assert note.status_code == 202
    assert client.get("/mcp", headers=_headers(secret)).status_code == 405


def test_background_enrichment_writes_the_cache(db):
    person = _person(db, 12, email=None, email_status=None)

    def fake(person_input, **kwargs):
        assert kwargs["use_providers"] is False
        assert person_input.name == person.full_name
        from backend.services.EmailModule.types import EmailResult

        return EmailResult(email="queued@acme.test", status="found", confidence="medium")

    from backend.services import api_email_jobs

    original = api_email_jobs.enrich_person
    api_email_jobs.enrich_person = fake
    try:
        api_email_jobs.handle_api_email_enrichment(
            db,
            JobHandle(
                id=1,
                job_type=JobType.API_EMAIL_ENRICHMENT.value,
                payload={"person_ids": [person.id]},
                attempts=1,
                max_attempts=2,
                trace_id="t",
            ),
        )
    finally:
        api_email_jobs.enrich_person = original
    db.refresh(person)
    assert person.email == "queued@acme.test"
    assert person.email_status == "found"


def test_openapi_lists_the_leads_api(client):
    schema = client.get("/api/openapi.json")
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    assert "/api/v1/leads/search" in paths
    assert "/api/v1/leads/searches/{search_id}" in paths
    assert "/api/v1/leads/{lead_id}" in paths
    assert "/api/account/api-keys" in paths
    index = client.get("/api/v1")
    assert index.status_code == 200
    assert index.json()["mcp"] == "/mcp"
