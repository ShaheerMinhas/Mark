"""Combine several SERP hits for the same person.

Discovery stores one candidate per LinkedIn profile. Later hits for that profile
used to be dropped, so a thin first title ("Amina Rahman - UWorx Group") hid a
later hit that named the role, employer, and city. Blindly replacing the first
hit is also wrong: a later snippet can drop the current employer or location and
let a former employee through.

Merging keeps the strongest current-employer and location evidence from hits that
belong to this person, and ignores glued text from someone else's profile.
"""

from __future__ import annotations

import re
from typing import Any

from backend.services.discovery.extract import ExtractedCandidate
from backend.services.identity import normalize_name

LOCATION_CONFLICT = "conflict"

_CERTIFICATION = re.compile(
    r"(?i)(?:\bistqb\b|\bcsm\b|\bpmp\b|\bcertification\b|\bcertificate\b|"
    r"\b(?:aws|google|microsoft|istqb)\s+certified\b|"
    r"^(?:istqb\s*)?(?:®\s*)?certified$|"
    r"\bcertified\s*$)"
)
_OTHER_PERSON = re.compile(
    r"(?:(?<=\.\s)|(?<=\n)|(?<=·\s)|(?<=LinkedIn\s))"
    r"([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'’\-]+\s+[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'’.\-]+)"
    r"\s+-\s+"
)
_ROLEISH = re.compile(
    r"(?i)\b(engineer|developer|manager|director|analyst|consultant|officer|"
    r"specialist|architect|designer|intern|founder)\b"
)


def looks_like_certification(value: str) -> bool:
    text = re.sub(r"\s+", " ", value or "").strip()
    if not text:
        return False
    if re.search(r"(?i)\b(llc|ltd|inc|limited|plc|gmbh)\b", text):
        return False
    return bool(_CERTIFICATION.search(text))


def names_compatible(existing: str, incoming: str) -> bool:
    """True when the later hit is the same person, or does not name anyone else."""
    left = normalize_name(existing)
    right = normalize_name(incoming)
    if not left or not right:
        return True
    if left == right:
        return True
    left_parts, right_parts = left.split(), right.split()
    return bool(left_parts and right_parts and left_parts[0] == right_parts[0] and left_parts[-1] == right_parts[-1])


def trim_other_people(text: str, person: str) -> str:
    """Drop a glued second profile from a title or snippet."""
    blob = re.sub(r"\s+", " ", text or "").strip()
    if not blob:
        return ""
    linkedin_cut = re.split(r"\|?\s*LinkedIn(?=\s|[A-ZÀ-ÖØ-Þ]|$)", blob, maxsplit=1, flags=re.I)
    if len(linkedin_cut) == 2 and linkedin_cut[1].strip():
        blob = linkedin_cut[0].strip(" ·|-–,")
    own = normalize_name(person)
    for match in _OTHER_PERSON.finditer(blob):
        other_raw = match.group(1)
        other = normalize_name(other_raw)
        if _ROLEISH.search(other_raw):
            continue
        if other and own and other != own and not names_compatible(person, other_raw):
            return blob[: match.start()].strip(" ·|-–,")
    return blob


def _employer_strength(title: str, role: str, company: str) -> int:
    if not company or looks_like_certification(company):
        return 0
    headline = title or ""
    if role and company and company.lower() in headline.lower():
        return 3
    if company.lower() in headline.lower():
        return 2
    if role:
        return 2
    return 1


def _locations_compatible(left: str, right: str) -> bool:
    a = re.sub(r"\s+", " ", left or "").strip().lower()
    b = re.sub(r"\s+", " ", right or "").strip().lower()
    if not a or not b or a == b:
        return True
    if a in b or b in a:
        return True
    a_tokens = set(re.findall(r"[a-z]+", a))
    b_tokens = set(re.findall(r"[a-z]+", b))
    shared = a_tokens & b_tokens
    # "Lahore" and "Lahore District" share the city; "Lahore" and "Pakistan"
    # share nothing, but a city plus its country is still one place.
    if shared - {"pakistan", "district", "punjab"}:
        return True
    countries = {"pakistan", "united", "states", "kingdom"}
    if (a_tokens <= countries or b_tokens <= countries) and (a_tokens & countries or b_tokens & countries):
        home = {"lahore", "karachi", "islamabad", "faisalabad", "rawalpindi", "multan", "peshawar"}
        if (a_tokens | b_tokens) & home and "pakistan" in (a_tokens | b_tokens):
            return True
    return False


def _pick_role(current: str, incoming: str) -> str:
    if current and incoming:
        return current if len(current) >= len(incoming) else incoming
    return current or incoming


def _pick_company(
    current: str,
    incoming: str,
    *,
    current_strength: int,
    incoming_strength: int,
) -> tuple[str, int]:
    if looks_like_certification(current):
        current, current_strength = "", 0
    if looks_like_certification(incoming):
        incoming, incoming_strength = "", 0
    if " · " in current:
        return current, current_strength
    if not current:
        return incoming, incoming_strength
    if not incoming:
        return current, current_strength
    from backend.services.discovery.titles import company_matches

    if company_matches(current, incoming) or company_matches(incoming, current):
        richer = current if len(current) >= len(incoming) else incoming
        return richer, max(current_strength, incoming_strength)
    if incoming_strength > current_strength:
        return incoming, incoming_strength
    if current_strength > incoming_strength:
        return current, current_strength
    # Two equally strong headlines name different current employers. Keep both
    # so qualification can reject a named-company search instead of guessing.
    if current_strength >= 2 and incoming_strength >= 2:
        left, right = sorted((current, incoming), key=str.lower)
        return f"{left} · {right}", current_strength
    return current, current_strength


def _pick_location(current: str, incoming: str, source: str) -> tuple[str, str]:
    if source == LOCATION_CONFLICT:
        return current, LOCATION_CONFLICT
    if not current:
        return incoming, "stated" if incoming else ""
    if not incoming:
        return current, source or "stated"
    if _locations_compatible(current, incoming):
        richer = current if len(current) >= len(incoming) else incoming
        return richer, source or "stated"
    joined = f"{current} · {incoming}"
    return joined, LOCATION_CONFLICT


def _join_unique(*parts: str, limit: int = 2000) -> str:
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        text = re.sub(r"\s+", " ", part or "").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return " · ".join(out)[:limit]


def merge_extracted(base: ExtractedCandidate, incoming: ExtractedCandidate) -> ExtractedCandidate:
    """Return one candidate that keeps the best evidence from both hits."""
    if not names_compatible(base.name, incoming.name):
        return base
    name = base.name or incoming.name
    incoming_title = trim_other_people(incoming.serp_title, name)
    incoming_snippet = trim_other_people(incoming.raw_snippet, name)
    base_title = trim_other_people(base.serp_title, name)
    base_snippet = trim_other_people(base.raw_snippet, name)
    role = _pick_role(base.title, incoming.title)
    company, _strength = _pick_company(
        base.company,
        incoming.company,
        current_strength=_employer_strength(base_title, base.title, base.company),
        incoming_strength=_employer_strength(incoming_title, incoming.title, incoming.company),
    )
    location, source = _pick_location(
        base.location,
        incoming.location,
        base.location_source or "",
    )
    if incoming.location_source == LOCATION_CONFLICT:
        location, source = _pick_location(location, incoming.location, LOCATION_CONFLICT)
    return ExtractedCandidate(
        identity_key=base.identity_key or incoming.identity_key,
        name=name,
        title=role,
        company=company,
        location=location,
        linkedin_url=base.linkedin_url or incoming.linkedin_url,
        source_url=base.source_url or incoming.source_url,
        raw_snippet=_join_unique(base_snippet, incoming_snippet),
        serp_title=_join_unique(base_title, incoming_title),
        location_source=source or incoming.location_source or base.location_source,
    )


def apply_merge_to_row(row: Any, incoming: ExtractedCandidate) -> bool:
    """Update a stored candidate from a later hit. Returns True when anything changed."""
    if not names_compatible(row.name or "", incoming.name or ""):
        return False
    merged = merge_extracted(
        ExtractedCandidate(
            identity_key=row.identity_key,
            name=row.name or "",
            title=row.title or "",
            company=row.company or "",
            location=row.location or "",
            linkedin_url=row.linkedin_url or "",
            source_url=row.source_url or "",
            raw_snippet=row.raw_snippet or "",
            serp_title=getattr(row, "serp_title", None) or "",
            location_source=getattr(row, "location_source", None) or "",
        ),
        incoming,
    )
    changed = (
        (row.title or "") != merged.title
        or (row.company or "") != merged.company
        or (row.location or "") != merged.location
        or (row.raw_snippet or "") != merged.raw_snippet
        or (getattr(row, "serp_title", None) or "") != merged.serp_title
        or (getattr(row, "location_source", None) or "") != (merged.location_source or "")
    )
    row.title = merged.title[:255] or None
    row.company = merged.company[:255] or None
    row.location = merged.location[:255] or None
    row.location_source = (merged.location_source or "")[:32] or None
    row.raw_snippet = merged.raw_snippet or None
    row.serp_title = merged.serp_title or None
    return changed
