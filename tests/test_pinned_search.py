"""Pinned SERP parsers and routing. No network — HTML fixtures only."""

from __future__ import annotations

import pytest

from backend.services.search_engines.pinned import (
    parse_duckduckgo,
    parse_yahoo,
    pinned_search,
    reset_pinned_state_for_tests,
)

YAHOO_LIST = """
<html><body>
<ol>
<li>
  <a href="https://www.linkedin.com/in/brandon-larsen-91a845b1">Brandon Larsen - Marketing Manager</a>
  <div>Brandon Larsen. Regional Field marketing manager at Horizon Solar Power. California.</div>
  <em>https://www.linkedin.com</em>
</li>
<li>
  <a href="https://www.linkedin.com/in/fabian-alva/en">Fabian Alva - Marketing Manager - LinkedIn</a>
  <div>Marketing Manager. Hounen Solar America Inc. California, United States.</div>
</li>
<li>
  <a href="https://search.yahoo.co.jp/search?p=noise">Noise</a>
  <div>Should be skipped</div>
</li>
</ol>
</body></html>
"""

YAHOO_CARDS = """
<html><body>
<div class="sw-CardBase">
  <h3><a href="https://www.linkedin.com/in/ada-example">Ada Example - Head of Marketing</a></h3>
  <div class="sw-Card__summary">Head of Marketing at SolarCo · Austin, Texas</div>
</div>
</body></html>
"""

DDG_OK = """
<html><body>
<a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fin%2Fada">Ada Example</a>
<a class="result__snippet">Head of Marketing at SolarCo</a>
</body></html>
"""

DDG_CHALLENGE = """
<html><body>
<form id="challenge-form" action="//duckduckgo.com/anomaly.js"></form>
<div class="anomaly-modal__mask">Please verify you are human</div>
</body></html>
"""


def test_yahoo_simplified_list_layout():
    hits = parse_yahoo(YAHOO_LIST)
    assert [h["href"] for h in hits] == [
        "https://www.linkedin.com/in/brandon-larsen-91a845b1",
        "https://www.linkedin.com/in/fabian-alva/en",
    ]
    assert "Horizon Solar" in hits[0]["body"]
    assert "Hounen Solar" in hits[1]["body"]


def test_yahoo_legacy_card_layout_still_works():
    hits = parse_yahoo(YAHOO_CARDS)
    assert hits[0]["href"] == "https://www.linkedin.com/in/ada-example"
    assert "SolarCo" in hits[0]["body"]


def test_duckduckgo_challenge_is_treated_as_empty():
    assert parse_duckduckgo(DDG_CHALLENGE) == []


def test_duckduckgo_unwraps_redirect_links():
    hits = parse_duckduckgo(DDG_OK)
    assert hits[0]["href"] == "https://www.linkedin.com/in/ada"
    assert hits[0]["title"] == "Ada Example"


@pytest.fixture(autouse=True)
def _reset_pinned(monkeypatch):
    monkeypatch.delenv("MARK_DISABLE_CONTACT_NETWORK", raising=False)
    reset_pinned_state_for_tests()
    yield
    reset_pinned_state_for_tests()


def test_linkedin_queries_prefer_yahoo(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url: str, host: str, *, timeout: float = 12.0) -> bytes:
        calls.append(host)
        if host.endswith("robots.txt") or url.endswith("/robots.txt"):
            return b"User-agent: *\nAllow: /\n"
        if "yahoo" in host:
            return YAHOO_LIST.encode()
        return DDG_CHALLENGE.encode()

    monkeypatch.setattr("backend.services.search_engines.pinned._fetch", fake_fetch)
    monkeypatch.setattr(
        "backend.services.search_engines.pinned._robots_allow", lambda host, path: True
    )
    hits = pinned_search(
        'site:linkedin.com/in "Marketing Manager" Solar California',
        max_results=5,
        page=1,
    )
    assert hits and "linkedin.com/in/brandon" in hits[0]["href"]
    assert calls and calls[0] == "search.yahoo.co.jp"
    assert "html.duckduckgo.com" not in calls


def test_yahoo_unavailable_page_is_empty_and_cools_down(monkeypatch):
    calls: list[str] = []
    unavailable = (
        "<HTML><HEAD><TITLE>Yahoo! JAPAN - ご覧になろうとしているページは現在表示できません。</TITLE></HEAD>"
        "<BODY><p>Service Unavailable</p></BODY></HTML>"
    )

    def fake_fetch(url: str, host: str, *, timeout: float = 12.0) -> bytes:
        calls.append(host)
        return unavailable.encode()

    monkeypatch.setattr("backend.services.search_engines.pinned._fetch", fake_fetch)
    monkeypatch.setattr(
        "backend.services.search_engines.pinned._robots_allow", lambda host, path: True
    )
    assert (
        pinned_search('site:linkedin.com/in "CTO" Australia', max_results=5, page=1) == []
    )
    assert calls.count("search.yahoo.co.jp") == 1
    calls.clear()
    assert (
        pinned_search('site:linkedin.com/in "CTO" Australia', max_results=5, page=1) == []
    )
    assert "search.yahoo.co.jp" not in calls


def test_ddg_challenge_skips_later_ddg_attempts(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url: str, host: str, *, timeout: float = 12.0) -> bytes:
        calls.append(host)
        if "yahoo" in host:
            return b"<html></html>"
        return DDG_CHALLENGE.encode()

    monkeypatch.setattr("backend.services.search_engines.pinned._fetch", fake_fetch)
    monkeypatch.setattr(
        "backend.services.search_engines.pinned._robots_allow", lambda host, path: True
    )
    assert pinned_search("acme corp website", max_results=3, page=1) == []
    assert calls.count("html.duckduckgo.com") == 1
    calls.clear()
    assert pinned_search("another corp website", max_results=3, page=1) == []
    assert "html.duckduckgo.com" not in calls
