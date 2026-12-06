"""Company email-pattern detection and candidate generation.

Inferred addresses are never labeled FOUND or VERIFIED here.

Names are transliterated before matching (``Müller`` -> ``mueller`` and
``muller``; ``Thurøe`` -> ``thuroee``/``thuroe``), and a middle name is kept so
formats such as ``first.middle.last`` can be learned and generated.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable

from backend.services.EmailModule.extract import is_plausible_email, name_parts

#: Each format takes (first, middle, last). ``middle`` may be empty.
_PATTERN_FNS: dict[str, Callable[[str, str, str], str]] = {
    "first.last": lambda f, m, l: f"{f}.{l}",
    "first": lambda f, m, l: f,
    "firstlast": lambda f, m, l: f"{f}{l}",
    "flast": lambda f, m, l: f"{f[0]}{l}" if f else "",
    "f.last": lambda f, m, l: f"{f[0]}.{l}" if f else "",
    "firstl": lambda f, m, l: f"{f}{l[0]}" if l else "",
    "first.l": lambda f, m, l: f"{f}.{l[0]}" if l else "",
    "last.first": lambda f, m, l: f"{l}.{f}",
    "lastfirst": lambda f, m, l: f"{l}{f}",
    "first_last": lambda f, m, l: f"{f}_{l}",
    "first-last": lambda f, m, l: f"{f}-{l}",
    "lastf": lambda f, m, l: f"{l}{f[0]}" if f else "",
    "last": lambda f, m, l: l,
    "first.middle.last": lambda f, m, l: f"{f}.{m}.{l}" if m else "",
    "firstmiddlelast": lambda f, m, l: f"{f}{m}{l}" if m else "",
    "f.m.last": lambda f, m, l: f"{f[0]}.{m[0]}.{l}" if (f and m) else "",
}

SUPPORTED_PATTERNS = tuple(_PATTERN_FNS.keys())

#: Formats that need a surname / a middle name to be generated at all.
_NEEDS_LAST = {k for k in _PATTERN_FNS if k != "first"}
_NEEDS_MIDDLE = {"first.middle.last", "firstmiddlelast", "f.m.last"}

#: Tried in this order when a company's format is unknown but a mail server can
#: confirm which one exists. Ordered by how common they are in Europe/US B2B.
COMMON_PATTERNS = ("first.last", "first", "flast", "f.last", "firstlast", "last", "first_last", "firstl")

# German/Nordic spellings first, then the plain-accent-stripped spelling.
_TRANSLIT_PRIMARY = {
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "ø": "oe", "æ": "ae", "å": "aa",
    "œ": "oe", "þ": "th", "ð": "d", "ł": "l", "đ": "d", "ı": "i",
}
_TRANSLIT_SECONDARY = {
    "ä": "a", "ö": "o", "ü": "u", "ß": "ss", "ø": "o", "æ": "ae", "å": "a",
    "œ": "oe", "þ": "th", "ð": "d", "ł": "l", "đ": "d", "ı": "i",
}

_HONORIFICS = {
    "dr", "prof", "mr", "mrs", "ms", "miss", "mag", "dipl", "ing", "phd", "mba", "msc", "bsc",
    "ma", "ba", "jr", "sr", "ii", "iii", "iv", "md", "dds", "cpa", "pmp", "acc", "pcc", "mcc",
    "emcc", "icf", "ceo", "coach", "mme", "m", "herr", "frau", "von", "van", "der", "de", "la",
    "le", "du", "di", "da", "del", "dos", "das", "ten", "ter", "zu",
}
#: Particles we keep attached to the surname when building ``last`` variants.
_PARTICLES = {"von", "van", "der", "de", "la", "le", "du", "di", "da", "del", "dos", "das", "ten", "ter", "zu"}


def _translit(value: str, table: dict[str, str]) -> str:
    out = []
    for ch in (value or "").lower():
        if ch in table:
            out.append(table[ch])
            continue
        decomposed = unicodedata.normalize("NFKD", ch)
        out.append("".join(c for c in decomposed if not unicodedata.combining(c)))
    return "".join(out)


def normalize_part(value: str) -> str:
    """ASCII local-part form of a name piece. ``Müller`` -> ``mueller``."""
    return re.sub(r"[^a-z]", "", _translit(value or "", _TRANSLIT_PRIMARY))


def part_variants(value: str) -> list[str]:
    """Every ASCII spelling we accept for one name piece, most likely first."""
    out: list[str] = []
    for table in (_TRANSLIT_PRIMARY, _TRANSLIT_SECONDARY):
        cleaned = re.sub(r"[^a-z]", "", _translit(value or "", table))
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def name_tokens(name: str) -> list[str]:
    """Raw (still accented) name words with titles, credentials and noise removed."""
    text = (name or "").strip()
    # "Jane Doe, MBA" / "Jane Doe | Coach" / "Jane Doe - ICF" -> "Jane Doe"
    text = re.split(r"\s*[,|•·/(]\s*|\s+[-–—]\s+", text, maxsplit=1)[0]
    words = [w for w in re.split(r"\s+", text) if w]
    tokens: list[str] = []
    for word in words:
        bare = word.strip(".'\"`’")
        if not bare or any(ch.isdigit() for ch in bare):
            continue
        key = normalize_part(bare)
        if not key:
            continue
        if key in _HONORIFICS and key not in _PARTICLES:
            continue
        if key in _PARTICLES:
            tokens.append(bare)
            continue
        if len(key) == 1 and tokens:  # middle initial "J."
            tokens.append(bare)
            continue
        tokens.append(bare)
    # Drop leading particles ("de Jong" -> keep both, but never as first name).
    while tokens and normalize_part(tokens[0]) in _PARTICLES and len(tokens) > 2:
        tokens.pop(0)
    return tokens


def split_full_name(name: str) -> tuple[str, str, str]:
    """(first, middle, last) normalized. Particles join the surname (``vanderberg``)."""
    tokens = name_tokens(name)
    if not tokens:
        first, last = name_parts(name)
        return normalize_part(first), "", normalize_part(last)
    if len(tokens) == 1:
        return normalize_part(tokens[0]), "", ""
    first = normalize_part(tokens[0])
    rest = tokens[1:]
    # Surname with particles: everything from the first particle onwards.
    cut = len(rest) - 1
    for i, tok in enumerate(rest[:-1]):
        if normalize_part(tok) in _PARTICLES:
            cut = i
            break
    last = "".join(normalize_part(t) for t in rest[cut:])
    middle = "".join(normalize_part(t) for t in rest[:cut])
    return first, middle, last


def split_name(name: str) -> tuple[str, str]:
    first, _middle, last = split_full_name(name)
    return first, last


def name_variants(name: str) -> list[tuple[str, str, str]]:
    """(first, middle, last) spellings to try, most likely first.

    Covers transliteration (ü -> ue / u), hyphenated or double surnames
    (``Gonzales Elissalde`` -> ``elissalde``, ``gonzaleselissalde``, ``gonzales``)
    and a three-word name read as first + middle + last.
    """
    tokens = name_tokens(name)
    out: list[tuple[str, str, str]] = []

    def add(f: str, m: str, l: str) -> None:
        key = (f, m, l)
        if f and key not in out:
            out.append(key)

    if not tokens:
        f, l = name_parts(name)
        add(normalize_part(f), "", normalize_part(l))
        return out
    first_raw = tokens[0]
    firsts: list[str] = []
    if "-" in first_raw.strip("-"):
        pieces = [p for p in first_raw.split("-") if p]
        for table_idx in (0, 1):
            spelled = [(part_variants(p) or [""])[min(table_idx, len(part_variants(p)) - 1)] for p in pieces]
            for cand in ("-".join(spelled), "".join(spelled)):
                if cand and cand not in firsts:
                    firsts.append(cand)
    for cand in part_variants(first_raw.split("-")[0]) or [normalize_part(first_raw)]:
        if cand not in firsts:
            firsts.append(cand)
    if len(tokens) == 1:
        for f in firsts:
            add(f, "", "")
        return out
    rest = tokens[1:]
    base_f, base_m, base_l = split_full_name(name)
    lasts: list[tuple[str, str]] = []  # (middle, last)
    lasts.append((base_m, base_l))
    last_raw = rest[-1]
    for v in part_variants(last_raw.replace("-", "")):
        lasts.append(("".join(normalize_part(t) for t in rest[:-1]), v))
    if "-" in last_raw:
        for piece in last_raw.split("-"):
            for v in part_variants(piece):
                lasts.append(("", v))
    if len(rest) >= 2:
        joined = "".join(normalize_part(t) for t in rest)
        lasts.append(("", joined))
        for v in part_variants(rest[0]):
            lasts.append(("", v))
    for f in firsts:
        for m, l in lasts:
            add(f, m, l)
            add(f, "", l)
    return out


def _norm_keep_hyphen(value: str) -> str:
    """Like :func:`normalize_part` but keeps inner hyphens (``hans-peter``)."""
    cleaned = re.sub(r"[^a-z-]", "", _translit(value or "", _TRANSLIT_PRIMARY))
    return re.sub(r"-+", "-", cleaned).strip("-")


def email_local_domain(email: str) -> tuple[str, str]:
    value = (email or "").strip().lower()
    if "@" not in value:
        return "", ""
    local, domain = value.split("@", 1)
    return re.sub(r"[^a-z0-9._-]", "", local), domain


def _render(pattern: str, first: str, middle: str, last: str) -> str:
    fn = _PATTERN_FNS.get(pattern)
    if not fn or not first:
        return ""
    if pattern in _NEEDS_LAST and not last:
        return ""
    if pattern in _NEEDS_MIDDLE and not middle:
        return ""
    try:
        return fn(first, middle, last)
    except Exception:
        return ""


def match_pattern(email: str, first: str, last: str, middle: str = "") -> str | None:
    local, _domain = email_local_domain(email)
    first = _norm_keep_hyphen(first)
    last = _norm_keep_hyphen(last)
    middle = _norm_keep_hyphen(middle)
    if not local or not first:
        return None
    for key in _PATTERN_FNS:
        rendered = _render(key, first, middle, last)
        # "first" alone and "last" alone are only trusted when the name is long
        # enough that a coincidence is unlikely.
        if key in {"first", "last"} and len(rendered) < 3:
            continue
        if rendered and rendered == local:
            return key
    return None


def match_name(email: str, name: str) -> str | None:
    """Format that turns ``name`` into ``email``'s local part, trying spellings."""
    for f, m, l in name_variants(name):
        key = match_pattern(email, f, l, m)
        if key:
            return key
    return None


def generate_from_pattern(
    pattern: str, first: str, last: str, domain: str, middle: str = ""
) -> str | None:
    first = _norm_keep_hyphen(first)
    last = _norm_keep_hyphen(last)
    middle = _norm_keep_hyphen(middle)
    domain = (domain or "").strip().lower().removeprefix("www.")
    if not domain:
        return None
    local = _render(pattern, first, middle, last)
    if not local:
        return None
    email = f"{local}@{domain}"
    return email if is_plausible_email(email) else None


def candidates_for_name(name: str, domain: str, pattern: str, *, limit: int = 4) -> list[str]:
    """Addresses ``pattern`` gives for ``name`` across its spellings, best first."""
    out: list[str] = []
    for f, m, l in name_variants(name):
        email = generate_from_pattern(pattern, f, l, domain, middle=m)
        if email and email not in out:
            out.append(email)
        if len(out) >= limit:
            break
    return out


def detect_pattern(examples: list[tuple[str, str]]) -> tuple[str | None, float, int]:
    """examples: list of (full_name, email). Returns (pattern, confidence 0-1, sample_count)."""
    votes: Counter[str] = Counter()
    seen: set[str] = set()
    for name, email in examples:
        if not is_plausible_email(email or ""):
            continue
        key_email = (email or "").lower()
        if key_email in seen:
            continue
        key = match_name(email, name)
        if key:
            seen.add(key_email)
            votes[key] += 1
    if not votes:
        return None, 0.0, 0
    pattern, count = votes.most_common(1)[0]
    total = sum(votes.values())
    agreement = count / max(total, 1)
    if count >= 3 and agreement >= 0.67:
        confidence = min(0.95, 0.55 + 0.1 * count)
    elif count >= 2 and agreement >= 0.5:
        confidence = 0.7
    else:
        confidence = 0.35
    if len(votes) > 1:
        confidence *= 0.75
    return pattern, round(confidence, 2), count


def generate_candidates(
    name: str,
    domain: str,
    patterns: list[tuple[str, float]],
) -> list[dict[str, object]]:
    first, middle, last = split_full_name(name)
    out: list[dict[str, object]] = []
    seen: set[str] = set()
    ranked = sorted(patterns, key=lambda item: item[1], reverse=True)
    for pattern, confidence in ranked:
        email = generate_from_pattern(pattern, first, last, domain, middle=middle)
        if not email or email in seen:
            continue
        seen.add(email)
        out.append(
            {
                "email": email,
                "status": "inferred",
                "pattern": pattern,
                "pattern_confidence": confidence,
            }
        )
    return out
