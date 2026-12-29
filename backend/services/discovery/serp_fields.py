"""Structured fields engines put under a LinkedIn result, and location inference.

Yahoo.com renders Location / Occupation / Works For in a fact list beside the
description. Yandex and Yahoo JP often inline the same data as ``Locatie:`` or
``Ervaring:`` in the snippet. The SERP parsers fold those into the hit; this
module turns the text into location, company and role, and infers a country
only when none was stated.
"""

from __future__ import annotations

import re
from typing import Any

from backend.services.CompanyModule.extract import extract_profile_geo

LOCATION_STATED = "stated"
LOCATION_INFERRED_COMPANY = "inferred_company"
LOCATION_INFERRED_SEARCH = "inferred_search"

#: English display name for a COUNTRY_CITIES / COUNTRY_LOCAL_NAMES key.
_ENGLISH_LABEL = {
    "united kingdom": "United Kingdom",
    "united states": "United States",
    "czechia": "Czechia",
}

LOCATION_LABELS = (
    "Location", "Locatie", "Standort", "Localisation", "Localización", "Localizzazione",
    "Località", "Lieu", "Ort", "Ubicación", "Ubicazione", "Based in", "Based",
    "Plaats", "Sitz", "Sijainti", "الموقع",
)
COMPANY_LABELS = (
    "Works For", "Works at", "Ervaring", "Experience", "Erfahrung", "Expérience",
    "Employeur", "Arbeitgeber", "Arbeitet bei", "Travaille pour", "Empresa", "Azienda",
    "Werkgever",
)
ROLE_LABELS = (
    "Occupation", "Functie", "Beruf", "Poste", "Titre", "Función", "Ruolo", "Rol",
    "Current title", "Title",
)
_SKIP_FACT_LABELS = {"Followers", "Connections", "Connecties", "Abonnés", "Follower", "Likes"}

_LABEL_ALT = "|".join(re.escape(l) for l in (*LOCATION_LABELS, *COMPANY_LABELS, *ROLE_LABELS, *_SKIP_FACT_LABELS))
_LABELED_LINE = re.compile(
    rf"(?i)(?<![\w])({_LABEL_ALT})\s*[:\-–]\s*([^·|\n]{{2,80}})"
)


def _country_aliases() -> dict[str, str]:
    """Lower-case native or English name -> canonical country key."""
    from backend.services.discovery.queries import COUNTRY_LOCAL_NAMES, _country_label, scope_countries

    aliases: dict[str, str] = {}
    # Every known European (and US) country key, plus its local spellings.
    for key, locals_ in COUNTRY_LOCAL_NAMES.items():
        aliases[key] = key
        aliases[_country_label(key).lower()] = key
        for name in locals_:
            aliases[name.lower()] = key
    aliases["the netherlands"] = "netherlands"
    aliases["holland"] = "netherlands"
    aliases["usa"] = "united states"
    aliases["uk"] = "united kingdom"
    aliases["great britain"] = "united kingdom"
    aliases["england"] = "united kingdom"
    return aliases


def english_country(key: str) -> str:
    if key in _ENGLISH_LABEL:
        return _ENGLISH_LABEL[key]
    return key.replace("-", " ").title() if key else ""


def normalize_location(value: str) -> str:
    """Keep the city/region as written; spell the country in English when we know it.

    ``Haarlem, Noord-Holland, Nederland`` -> ``Haarlem, Noord-Holland, Netherlands``.
    Matching also uses native names (via ``place_tokens``), so this is for display
    and for extractors that only list English country names.
    """
    text = re.sub(r"\s+", " ", value or "").strip(" .;:-")
    if not text:
        return ""
    aliases = _country_aliases()
    # Replace a country name at the end of a comma-separated place, or a bare country.
    parts = [p.strip() for p in text.split(",")]
    if parts:
        last = parts[-1]
        # "Netherlands." or "Nederland "
        last_key = re.sub(r"[.]$", "", last).strip().lower()
        if last_key in aliases:
            parts[-1] = english_country(aliases[last_key])
            text = ", ".join(p for p in parts if p)
    return text


def extract_labeled_fields(text: str) -> dict[str, str]:
    """Pull Location / Works For / Occupation (and local-language aliases) out of text."""
    out: dict[str, str] = {}
    if not text:
        return out
    loc_l = {l.lower() for l in LOCATION_LABELS}
    co_l = {l.lower() for l in COMPANY_LABELS}
    role_l = {l.lower() for l in ROLE_LABELS}
    skip_l = {l.lower() for l in _SKIP_FACT_LABELS}
    for match in _LABELED_LINE.finditer(text):
        label = match.group(1).strip().lower()
        raw = re.sub(r"\s+", " ", match.group(2)).strip(" .;:-")
        raw = re.split(r"\s+\d+\s+(?:connecties|connections|followers|abonnés)\b", raw, maxsplit=1, flags=re.I)[0].strip()
        if not raw or label in skip_l:
            continue
        if label in loc_l and "location" not in out:
            # Prefer the dedicated geo extractor so "Hogeschool Haarlem" is not a place.
            geo = extract_profile_geo(f"Location: {raw}") or normalize_location(raw)
            if geo:
                out["location"] = geo
        elif label in co_l and "company" not in out:
            # "Ervaring: CGI Nederland" is an employer; "Experience: Senior Engineer at X" may be a role.
            cleaned = raw.split(" - ")[0].strip()
            if 1 < len(cleaned) <= 80:
                out["company"] = cleaned
        elif label in role_l and "role" not in out:
            if 2 < len(raw) <= 80:
                out["role"] = raw
    return out


_EVENT_PLACE = re.compile(
    r"(?i)\b(?:exhibit(?:ing|ion|s)?|conference|summit|expo|webinar|"
    r"retail technology show|excel london)\b"
)


def without_event_places(text: str) -> str:
    """Drop sentences that name a venue, not the person's own city."""
    parts = re.split(r"(?<=[.!?])\s+", text or "")
    kept = [part for part in parts if part and not _EVENT_PLACE.search(part)]
    return " ".join(kept)


def location_from_text(text: str) -> str:
    """Stated location from a snippet or a fact list, with the country name in English."""
    text = without_event_places(text)
    fields = extract_labeled_fields(text)
    if fields.get("location"):
        return normalize_location(fields["location"])
    geo = normalize_location(extract_profile_geo(text or ""))
    if geo:
        return geo
    match = re.search(
        r"\b([A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÿ'’.\-]+(?:\s+[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÿ'’.\-]+){0,2})"
        r"(?:,\s*[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÿ'’.\-]+(?:\s+[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÿ'’.\-]+){0,2})?,\s*"
        r"(Finland|Sweden|Norway|Denmark|Germany|France|Pakistan|India|Canada|"
        r"United Kingdom|United States|Netherlands)\b",
        text or "",
    )
    if match:
        return normalize_location(f"{match.group(1)}, {match.group(2)}")
    return ""


def infer_country_from_company(company: str) -> str:
    """``CGI Nederland`` / ``Renault Trucks France`` -> ``Netherlands`` / ``France``.

    Only a country (or local country name) as a word in the employer is used,
    never a city — ``TU Delft …`` does not become the Netherlands.
    """
    if not (company or "").strip():
        return ""
    aliases = _country_aliases()
    # Longest names first so "United Kingdom" wins over "Kingdom".
    names = sorted(aliases, key=len, reverse=True)
    hay = f" {(company or '')} "
    for name in names:
        if len(name) < 4 and name not in {"usa", "uk"}:
            continue
        if re.search(rf"(?i)(?<![A-Za-zÀ-ÿ]){re.escape(name)}(?![A-Za-zÀ-ÿ])", hay):
            return english_country(aliases[name])
    return ""


def infer_search_country(requested: str) -> str:
    """When the search is for a single country, that country's English name; else empty."""
    from backend.services.discovery.queries import _country_label, _resolve_country, region_key, scope_countries

    term = (requested or "").strip()
    if not term or region_key(term):
        return ""
    countries = scope_countries(term, "")
    if len(countries) != 1:
        # A city like "Haarlem" resolves to the Netherlands; that's still one country.
        key = _resolve_country(term, "")
        if key:
            return _country_label(key)
        return ""
    return _country_label(countries[0])


def fill_unstated_location(
    *,
    location: str,
    company: str,
    requested: str = "",
) -> tuple[str, str]:
    """Return (location, source). A stated location is never replaced."""
    if (location or "").strip():
        return location.strip(), LOCATION_STATED
    from_company = infer_country_from_company(company)
    if from_company:
        return from_company, LOCATION_INFERRED_COMPANY
    from_search = infer_search_country(requested)
    if from_search:
        return from_search, LOCATION_INFERRED_SEARCH
    return "", ""


def append_facts_to_body(body: str, facts: dict[str, str]) -> str:
    """Fold structured facts into the snippet so later extractors can see them."""
    bits = [body.strip()] if (body or "").strip() else []
    if facts.get("location"):
        bits.append(f"Location: {facts['location']}")
    if facts.get("company"):
        bits.append(f"Works For: {facts['company']}")
    if facts.get("role"):
        bits.append(f"Occupation: {facts['role']}")
    return " · ".join(bits)


def facts_from_yahoo_list(items: list[str]) -> dict[str, str]:
    """``['Location: Haarlem…', 'Followers: 359', …]`` from a ``ul.compInfo``."""
    return extract_labeled_fields("\n".join(items))
