"""Phone number extraction from free-text snippets and HTML."""

from __future__ import annotations

import re

_PHONE_RE = re.compile(r"(\+?\d[\d\s()./\-]{7,}\d)")
#: Year-like or zip-like digit runs that look like phones but are not.
_FALSE_POSITIVE = re.compile(
    r"^(?:20\d{2})+$|^(?:19\d{2})+$|^\d{4,5}$"
)
_IPV4 = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")


def _is_ipv4(raw: str) -> bool:
    text = re.sub(r"\s+", "", raw or "")
    if not _IPV4.fullmatch(text):
        return False
    return all(part.isdigit() and 0 <= int(part) <= 255 for part in text.split("."))


def _is_junk_phone(cleaned: str, digits: str) -> bool:
    """IP addresses and bare identifier strings are not phone numbers."""
    if _is_ipv4(cleaned):
        return True
    compact = re.sub(r"\s+", "", cleaned)
    if _is_ipv4(compact):
        return True
    # IPv6 and other colon-separated addresses.
    if compact.count(":") >= 2 and re.fullmatch(r"[0-9A-Fa-f:]+", compact):
        return True
    # A long digit run with no phone punctuation is an id, not a dialable number.
    # Formatted numbers ("+46 70 123 45 67", "01.23.45.67.89") keep their separators.
    if len(digits) >= 12 and not re.search(r"[+\-().\s/]", cleaned):
        return True
    return False


def normalize_phone(raw: str) -> str | None:
    """Return a cleaned display form, or None if the string is not a usable phone."""
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw).strip()
    digits = re.sub(r"\D", "", cleaned)
    if _is_junk_phone(cleaned, digits):
        return None
    if len(digits) < 10 or len(digits) > 15:
        return None
    if _FALSE_POSITIVE.fullmatch(digits):
        return None
    # LinkedIn activity years strung together (20202021…).
    if digits.startswith("20") and len(digits) <= 12 and re.fullmatch(r"(?:20\d{2})+", digits):
        return None
    return cleaned


def extract_phones(text: str, *, limit: int = 5) -> list[str]:
    """Pull plausible phone numbers from arbitrary text, preserving order."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _PHONE_RE.finditer(text):
        phone = normalize_phone(match.group(1))
        if not phone:
            continue
        key = re.sub(r"\D", "", phone)
        if key in seen:
            continue
        seen.add(key)
        found.append(phone)
        if len(found) >= limit:
            break
    return found
