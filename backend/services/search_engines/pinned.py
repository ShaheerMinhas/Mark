"""Interactive search through the pinned fetch.

Live discovery asks Yahoo JP first for LinkedIn profile queries (that index
still returns usable ``ol > li`` results) and only tries DuckDuckGo HTML when
Yahoo is empty. DuckDuckGo currently answers with a bot-challenge page, so a
cooldown keeps us from burning every parallel worker on it. Result pages are
never opened. Tests inject nothing here; callers patch ``safe_fetch``.
"""

from __future__ import annotations

import os
import re
import threading
import time
from html import unescape
from urllib.parse import quote_plus, unquote, urlparse

from backend.services.discovery_engine.ssrf import SsrfError, pinned_opener

DDG_HOST = "html.duckduckgo.com"
YAHOO_HOST = "search.yahoo.co.jp"
_TAG = re.compile(r"<[^>]+>")
_DDG_LINK = re.compile(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)
_DDG_SNIP = re.compile(r'class="result__snippet"[^>]*>(.*?)</(?:a|td|span|div)>', re.I | re.S)
#: DuckDuckGo serves this modal instead of results when it thinks the client is a bot.
_DDG_CHALLENGE = re.compile(r"anomaly-modal|anomaly\.js|challenge-form", re.I)
#: Yahoo JP unavailable / soft-block page ("the page cannot be displayed").
_YAHOO_UNAVAILABLE = re.compile(
    r"現在表示できません|このページは表示できません|Service Unavailable|Access Denied",
    re.I,
)
#: Chunked-transfer leftovers some openers leave at the start of the body.
_CHUNK_PREFIX = re.compile(r"(?m)^[0-9a-fA-F]+\r?\n")

#: How long to skip DuckDuckGo after a challenge / timeout. Parallel discovery
#: used to stampede DDG, time out, and mark half the query plan as failed.
_DDG_COOLDOWN_SECONDS = 30 * 60
_YAHOO_COOLDOWN_SECONDS = 15 * 60
#: Cap concurrent SERP fetches so 12 discovery workers do not all hit Yahoo at once.
_FETCH_SLOTS = max(1, min(6, int(os.getenv("MARK_PINNED_FETCH_SLOTS", "4"))))
_ROBOTS_TTL_SECONDS = 6 * 60 * 60

_lock = threading.Lock()
_robots_cache: dict[tuple[str, str], tuple[float, bool]] = {}
_ddg_skip_until = 0.0
_yahoo_skip_until = 0.0
_fetch_sema = threading.Semaphore(_FETCH_SLOTS)


def _disabled() -> bool:
    return os.environ.get("MARK_DISABLE_CONTACT_NETWORK") == "1"


def _fetch(url: str, host: str, *, timeout: float = 12.0) -> bytes:
    if _disabled():
        raise SsrfError("search fetch is disabled in this process")
    from backend.services.discovery_engine.ssrf import safe_fetch

    with _fetch_sema:
        return safe_fetch(
            url,
            opener=pinned_opener,
            allowed_hosts={host},
            timeout=timeout,
            max_bytes=300_000,
        )


_robots_inflight: dict[tuple[str, str], threading.Event] = {}


def _robots_allow(host: str, path: str) -> bool:
    key = (host, path)
    now = time.monotonic()
    with _lock:
        cached = _robots_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        waiter = _robots_inflight.get(key)
        if waiter is None:
            waiter = threading.Event()
            _robots_inflight[key] = waiter
            leader = True
        else:
            leader = False
    if not leader:
        waiter.wait(timeout=8)
        with _lock:
            cached = _robots_cache.get(key)
            return bool(cached and cached[1])
    try:
        try:
            body = _fetch(f"https://{host}/robots.txt", host, timeout=5.0)
        except (SsrfError, TimeoutError, OSError):
            allowed = False
        else:
            text = body.decode("utf-8", errors="replace").lower()
            if not text.strip():
                allowed = False
            elif "disallow: /" in text and f"allow: {path}" not in text and "allow: /" not in text:
                allowed = False
            else:
                allowed = True
        with _lock:
            _robots_cache[key] = (time.monotonic() + _ROBOTS_TTL_SECONDS, allowed)
        return allowed
    finally:
        with _lock:
            _robots_inflight.pop(key, None)
        waiter.set()


def _result_url(href: str) -> str:
    raw = unescape(href or "").strip()
    if "uddg=" in raw:
        raw = unquote(raw.split("uddg=", 1)[1].split("&", 1)[0])
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    return raw


def _decode_page(raw: bytes) -> str:
    text = (raw or b"").decode("utf-8", errors="replace")
    # Some openers leave HTTP/1.1 chunk sizes in the body ("1f74\\r\\n…").
    if _CHUNK_PREFIX.match(text):
        text = _CHUNK_PREFIX.sub("", text)
        text = text.replace("\r\n0\r\n\r\n", "").replace("\n0\n\n", "")
    return text


def _note_ddg_challenge() -> None:
    global _ddg_skip_until
    with _lock:
        _ddg_skip_until = time.monotonic() + _DDG_COOLDOWN_SECONDS


def _note_yahoo_unavailable() -> None:
    global _yahoo_skip_until
    with _lock:
        _yahoo_skip_until = time.monotonic() + _YAHOO_COOLDOWN_SECONDS


def _ddg_allowed() -> bool:
    with _lock:
        return time.monotonic() >= _ddg_skip_until


def _yahoo_allowed() -> bool:
    with _lock:
        return time.monotonic() >= _yahoo_skip_until


def parse_duckduckgo(page: str) -> list[dict[str, str]]:
    if _DDG_CHALLENGE.search(page or ""):
        _note_ddg_challenge()
        return []
    snippets = [re.sub(r"\s+", " ", _TAG.sub(" ", unescape(item))).strip() for item in _DDG_SNIP.findall(page or "")]
    hits = []
    for index, (href, inner) in enumerate(_DDG_LINK.findall(page or "")):
        url = _result_url(href)
        title = re.sub(r"\s+", " ", _TAG.sub(" ", unescape(inner))).strip()
        if not url or not title:
            continue
        body = snippets[index] if index < len(snippets) else ""
        hits.append({"title": title, "href": url, "body": body})
    return hits


def _yahoo_from_cards(tree) -> list[dict[str, str]]:
    """Legacy sw-CardBase layout (still seen on some Yahoo JP responses)."""
    hits = []
    for card in tree.xpath("//div[contains(@class, 'sw-CardBase') and .//h3]"):
        title = re.sub(r"\s+", " ", " ".join(card.xpath(".//h3//text()"))).strip()
        hrefs = card.xpath(".//a[.//h3]/@href") or card.xpath(".//a/@href")
        href = _result_url(hrefs[0] if hrefs else "")
        if not title or not href or YAHOO_HOST in href:
            continue
        body = re.sub(
            r"\s+",
            " ",
            " ".join(card.xpath(".//*[contains(@class, 'sw-Card__summary')]//text()")),
        ).strip()
        hits.append({"title": title, "href": href, "body": body})
    return hits


def _yahoo_from_list(tree) -> list[dict[str, str]]:
    """Current Yahoo JP simplified SERP: ``ol > li > a`` plus a sibling ``div`` snippet."""
    hits = []
    seen: set[str] = set()
    for item in tree.xpath("//ol/li[.//a[@href]]"):
        anchors = item.xpath("./a[@href] | .//a[@href]")
        if not anchors:
            continue
        href = _result_url(anchors[0].get("href") or "")
        title = re.sub(r"\s+", " ", " ".join(anchors[0].xpath(".//text()"))).strip()
        if not href or not title or YAHOO_HOST in href or href in seen:
            continue
        # Prefer the first non-empty div under the list item as the snippet.
        body = ""
        for node in item.xpath("./div | .//div"):
            text = re.sub(r"\s+", " ", " ".join(node.xpath(".//text()"))).strip()
            if text and text != title:
                body = text
                break
        seen.add(href)
        hits.append({"title": title, "href": href, "body": body})
    return hits


def parse_yahoo(page: str) -> list[dict[str, str]]:
    if _YAHOO_UNAVAILABLE.search(page or ""):
        _note_yahoo_unavailable()
        return []
    from lxml import html

    try:
        tree = html.fromstring(page or "")
    except Exception:
        return []
    hits = _yahoo_from_cards(tree)
    if hits:
        return hits
    return _yahoo_from_list(tree)


def _search_yahoo(query: str, *, page: int) -> list[dict[str, str]]:
    if not _yahoo_allowed() or not _robots_allow(YAHOO_HOST, "/search"):
        return []
    start = max(1, (max(page, 1) - 1) * 10 + 1)
    try:
        return parse_yahoo(
            _decode_page(
                _fetch(
                    f"https://{YAHOO_HOST}/search?p={quote_plus(query)}&b={start}",
                    YAHOO_HOST,
                    timeout=12.0,
                )
            )
        )
    except (SsrfError, TimeoutError, OSError):
        _note_yahoo_unavailable()
        return []


def _search_duckduckgo(query: str) -> list[dict[str, str]]:
    if not _ddg_allowed() or not _robots_allow(DDG_HOST, "/html"):
        return []
    try:
        return parse_duckduckgo(
            _decode_page(
                _fetch(
                    f"https://{DDG_HOST}/html/?q={quote_plus(query)}",
                    DDG_HOST,
                    timeout=8.0,
                )
            )
        )
    except (SsrfError, TimeoutError, OSError):
        # Treat transport failures the same as a challenge: stop parallel workers
        # from all hammering a dead DDG endpoint for the rest of the search.
        _note_ddg_challenge()
        return []


def pinned_search(query: str, *, max_results: int, page: int) -> list[dict[str, str]]:
    """One or two pinned SERP requests. Result URLs are returned, not fetched."""
    if _disabled() or not (query or "").strip():
        return []

    # LinkedIn discovery is what customer searches need. Yahoo JP currently
    # answers those queries; DuckDuckGo usually serves a challenge first.
    prefer_yahoo = "site:linkedin.com" in query.lower() or "linkedin.com/in" in query.lower()
    hits: list[dict[str, str]] = []
    if prefer_yahoo:
        hits = _search_yahoo(query, page=page)
        if not hits:
            hits = _search_duckduckgo(query)
    else:
        hits = _search_duckduckgo(query)
        if not hits:
            hits = _search_yahoo(query, page=page)
    return hits[:max_results]


def reset_pinned_state_for_tests() -> None:
    """Clear cooldown / robots cache between unit tests."""
    global _ddg_skip_until, _yahoo_skip_until
    with _lock:
        _robots_cache.clear()
        _robots_inflight.clear()
        _ddg_skip_until = 0.0
        _yahoo_skip_until = 0.0
