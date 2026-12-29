"""Job-title and employer matching shared by query planning and qualification.

Two things went wrong on a "Software Engineer, SQAs" search for one company:

* the second title was typed as a plural acronym ("SQAs") that nobody writes on a
  profile, and the exact-phrase match rejected every "SQA Engineer" or
  "Software Quality Assurance Engineer" even though they are the same job;
* the employer gate asked for the literal text the user typed, so "UWorx Group",
  "Uworx Ltd" and "U Worx" were all different companies.

Everything here is pure string logic so planning and qualification agree on what a
title or an employer means.
"""

from __future__ import annotations

import re
from typing import Iterable

# --------------------------------------------------------------------- titles

#: Seniority words people put in front of a role. ``pattern`` is how the word is
#: written on a profile.
_SENIORITY_PATTERNS: dict[str, str] = {
    "senior": r"(?:senior|sr\.?)",
    "sr": r"(?:senior|sr\.?)",
    "junior": r"(?:junior|jr\.?)",
    "jr": r"(?:junior|jr\.?)",
    "associate": r"associate",
    "lead": r"(?:lead|tech lead)",
    "principal": r"principal",
    "staff": r"staff",
}
_SENIORITY_LABEL = {"sr": "Senior", "jr": "Junior"}

#: Role nouns that are safe to singularise ("Engineers" -> "Engineer").
_PLURAL_ROLE_NOUNS = frozenset(
    {
        "engineers", "developers", "managers", "directors", "analysts", "designers",
        "testers", "consultants", "specialists", "officers", "executives", "recruiters",
        "architects", "administrators", "programmers", "scientists", "leads", "heads",
        "accountants", "advisors", "advisers", "agents", "representatives", "associates",
        "technicians", "strategists", "planners", "coordinators", "supervisors",
    }
)

_ACRONYM_PLURAL = re.compile(r"^[A-Z][A-Z0-9]{1,6}s$")  # "SQAs", "QAs", "CTOs", "PMs"


def _singular(word: str) -> str:
    if _ACRONYM_PLURAL.match(word):
        return word[:-1]
    if word.lower() in _PLURAL_ROLE_NOUNS:
        return word[:-1]
    return word


def normalize_title(raw: str) -> str:
    """Tidy a typed title: collapse spaces and singularise a trailing plural.

    ``"SQAs"`` -> ``"SQA"``, ``"Software  Engineers"`` -> ``"Software Engineer"``.
    Only acronym plurals and known role nouns are touched, so ``"Sales"`` and
    ``"Head of Operations"`` stay as typed.
    """
    text = re.sub(r"\s+", " ", (raw or "").strip())
    if not text:
        return ""
    parts = text.split(" ")
    parts[-1] = _singular(parts[-1])
    return " ".join(parts)


# Role families: the same job under the names profiles actually use.
_QA_WORD_SRC = (
    r"(?<![a-z0-9])(?:s?qa|sqae|sdet|quality assurance|quality engineer|quality analyst|"
    r"test engineer|software tester|tester|test analyst)(?![a-z0-9])"
)
_SWE_WORD_SRC = (
    r"(?<![a-z0-9])(?:software[\s\-_/.]+(?:development[\s\-_/.]+)?(?:engineer|eng|developer|dev|programmer)s?"
    r"|(?:java|python|backend|front[\s-]?end|full[\s-]?stack|mobile)[\s\-_/.]+(?:software[\s\-_/.]+)?(?:engineer|developer)s?"
    r"|swe|sde\s*(?:i{1,3}|[123])?)(?![a-z0-9])"
)
_SDET_PHRASE = re.compile(
    r"(?i)\b(?:sdet|software\s+development\s+engineer\s+in\s+test|"
    r"software\s+developer\s+in\s+test)\b"
)
_QA_WORD = re.compile(_QA_WORD_SRC, re.I)
_SWE_WORD = re.compile(_SWE_WORD_SRC, re.I)

#: How a QA person writes the role. Order is query priority.
_QA_ALIASES = (
    "SQA",
    "QA Engineer",
    "Software Quality Assurance",
    "SDET",
    "Test Engineer",
    "QA",
    "Quality Assurance Engineer",
)
_SWE_ALIASES = ("Software Engineer", "Software Developer")

_QA_MATCH_SRC = (
    r"(?<![a-z0-9])(?:s?qa(?:\s+(?:engineer|analyst|lead|manager|specialist|automation))?"
    r"|qa\s*/\s*[a-z]+|sqae|sdet|software\s+development\s+engineer\s+in\s+test|"
    r"software\s+developer\s+in\s+test|software\s+quality\s+assurance|quality\s+assurance|"
    r"quality\s+engineer|quality\s+analyst|(?:software\s+)?test\s+(?:engineer|analyst|automation)|"
    r"(?:software\s+)?tester|test\s+lead)(?![a-z0-9])"
)
_QA_MATCH = re.compile(_QA_MATCH_SRC, re.I)


def _split_seniority(title: str) -> tuple[str, str]:
    """``("senior", "Software Engineer")`` for ``"Senior Software Engineer"``."""
    words = title.split(" ")
    if len(words) > 1:
        head = words[0].rstrip(".").lower()
        if head in _SENIORITY_PATTERNS:
            return head, " ".join(words[1:])
    return "", title


def title_family(title: str) -> str:
    """``"qa"``, ``"swe"`` or ``""`` for a title with no known family."""
    base = _split_seniority(normalize_title(title))[1]
    if _QA_WORD.search(base):
        return "qa"
    if _SWE_WORD.search(base) and not _QA_WORD.search(base):
        return "swe"
    return ""


def title_aliases(title: str) -> list[str]:
    """The title as typed first, then the other names for the same role.

    A seniority word the user typed stays on every alias ("Senior SQA" ->
    "Senior QA Engineer"). Roles with no known family return only themselves.
    """
    typed = normalize_title(title)
    if not typed:
        return []
    out = [typed]
    family = title_family(typed)
    senior, base = _split_seniority(typed)
    prefix = f"{_SENIORITY_LABEL.get(senior, senior.title())} " if senior else ""
    pool: tuple[str, ...] = ()
    if family == "qa":
        pool = _QA_ALIASES
    elif family == "swe":
        pool = _SWE_ALIASES
    for alias in pool:
        candidate = f"{prefix}{alias}"
        if candidate.lower() not in {item.lower() for item in out}:
            out.append(candidate)
    return out


_TOKEN_FORMS = {
    "engineer": r"eng(?:ineer)?s?\.?",
    "engineers": r"eng(?:ineer)?s?\.?",
    "developer": r"(?:developer|dev)s?\.?",
    "manager": r"(?:manager|mgr)s?\.?",
}


def _generic_pattern(title: str) -> re.Pattern[str]:
    tokens = [t for t in re.split(r"[^A-Za-z0-9+#&]+", title) if t]
    parts = []
    for token in tokens:
        parts.append(_TOKEN_FORMS.get(token.lower(), re.escape(token) + (r"s?" if token is tokens[-1] else "")))
    body = r"[\s\-_/.,]*".join(parts) if len(parts) > 1 else parts[0]
    # Words must be separated; "SoftwareEngineer" is not the same as a spaced title.
    body = body.replace(r"[\s\-_/.,]*", r"[\s\-_/.,]+")
    return re.compile(rf"(?i)(?<![a-z0-9]){body}(?![a-z0-9])")


_PATTERN_CACHE: dict[str, tuple[re.Pattern[str], ...]] = {}


def _patterns(title: str) -> tuple[re.Pattern[str], ...]:
    key = (title or "").strip().lower()
    cached = _PATTERN_CACHE.get(key)
    if cached is not None:
        return cached
    typed = normalize_title(title)
    senior, base = _split_seniority(typed)
    family = title_family(typed)
    pats: list[re.Pattern[str]] = []
    if family == "qa":
        core = _QA_MATCH_SRC
    elif family == "swe":
        core = _SWE_WORD_SRC
    else:
        core = ""
    if core:
        if senior:
            lead = _SENIORITY_PATTERNS[senior]
            pats.append(re.compile(rf"(?<![a-z0-9]){lead}[\s\-_/.,]+(?:{core})", re.I))
        else:
            pats.append(re.compile(core, re.I))
    else:
        pats.append(_generic_pattern(typed))
    result = tuple(pats)
    _PATTERN_CACHE[key] = result
    return result


def title_matches(text: str, title: str) -> bool:
    """True when ``text`` names the role ``title``, under any of its common spellings."""
    if not text or not (title or "").strip():
        return False
    return any(pat.search(text) for pat in _patterns(title))


def matching_title(text: str, titles: Iterable[str]) -> str:
    """The first of ``titles`` that ``text`` satisfies, or ``""``."""
    for title in titles:
        if title_matches(text, title):
            return title
    return ""


# ------------------------------------------------------------------ employers

_LEGAL_WORDS = frozenset(
    {
        "ltd", "limited", "llc", "llp", "inc", "incorporated", "corp", "corporation",
        "plc", "gmbh", "pvt", "private", "pte", "co", "company", "pty", "sa", "ag",
        "bv", "srl", "pllc",
    }
)
#: One spelling per legal ending, so "Systems Limited" equals "Systems Ltd".
_LEGAL_CANON = {
    "limited": "ltd", "incorporated": "inc", "corporation": "corp",
    "company": "co", "private": "pvt",
}
#: Words that, on their own, name no company.
_GENERIC_WORDS = frozenset(
    {
        "group", "systems", "solutions", "technologies", "technology", "tech", "global",
        "international", "services", "software", "digital", "labs", "the", "and", "of",
        "holdings", "consulting", "networks", "studio", "studios", "team", "online",
    }
)


def _tokens(text: str) -> list[str]:
    raw = re.findall(r"[a-z0-9]+", (text or "").lower().replace("&", " and "))
    return [_LEGAL_CANON.get(t, t) for t in raw]


#: Public suffixes whose second label is not the employer ("uworx.co.uk").
_SECOND_LEVEL_SUFFIX = frozenset(
    {"co", "com", "org", "net", "ac", "gov", "edu", "ltd", "plc", "me", "or", "ne"}
)
_DOMAIN_FILTER = re.compile(
    r"^(?:https?://)?(?:www\.)?([a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$",
    re.I,
)


def domain_employer_label(value: str) -> str:
    """``uworx.co.uk`` / ``https://www.northwind.example`` -> ``uworx`` / ``northwind``."""
    raw = re.sub(r"\s+", "", (value or "").strip().lower())
    if not raw or not _DOMAIN_FILTER.match(raw):
        return ""
    host = re.sub(r"^https?://", "", raw)
    host = host.split("/")[0].split("@")[-1].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL_SUFFIX and len(parts[-1]) == 2:
        label = parts[-3]
    elif len(parts) >= 2:
        label = parts[-2]
    else:
        label = parts[0] if parts else ""
    label = re.sub(r"[^a-z0-9]", "", label)
    return label if len(label) >= 2 else ""


def employer_search_names(name: str) -> list[str]:
    """The typed employer, plus the name implied by a domain filter."""
    typed = re.sub(r"\s+", " ", (name or "").strip())
    if not typed:
        return []
    out = [typed]
    label = domain_employer_label(typed)
    if label and label not in {typed.lower(), typed.lower().replace(" ", "")}:
        pretty = label.upper() if len(label) <= 3 else label[:1].upper() + label[1:]
        if pretty.lower() not in {item.lower() for item in out}:
            out.append(pretty)
    return out


def company_core(name: str) -> list[str]:
    """Tokens that identify an employer, without its legal ending or "Group".

    ``"UWorx Group"`` and ``"Uworx Ltd"`` both reduce to ``["uworx"]``. When what
    is left names nothing by itself (``"Systems Limited"``), the legal ending
    stays, so ``"Netsol Systems"`` is not mistaken for it. A domain filter such as
    ``uworx.co.uk`` reduces to the employer label, not ``["uworx", "uk"]``.
    """
    label = domain_employer_label(name)
    if label:
        return [label]
    tokens = _tokens(name)
    core = [t for t in tokens if t not in _LEGAL_WORDS and t not in _LEGAL_CANON.values() and t != "group"]
    if core and not all(t in _GENERIC_WORDS for t in core):
        return core
    return tokens or core


def company_variants(name: str) -> list[str]:
    """Spellings worth searching for one employer: as typed, then the bare name
    with the endings profiles tend to add."""
    typed = re.sub(r"\s+", " ", (name or "").strip())
    if not typed:
        return []
    label = domain_employer_label(typed)
    if label:
        pretty = label.upper() if len(label) <= 3 else label[:1].upper() + label[1:]
        out: list[str] = []
        for item in (pretty, typed, f"{pretty} Group", f"{pretty} Ltd"):
            if item and item.lower() not in {x.lower() for x in out}:
                out.append(item)
        return out
    raw_tokens = typed.split(" ")
    kept = [t for t in raw_tokens if t.lower().strip(".,") not in _LEGAL_WORDS and t.lower() != "group"]
    bare = " ".join(kept) if kept else typed
    out = []
    for item in (typed, bare, f"{bare} Group", f"{bare} Ltd"):
        if item and item.lower() not in {x.lower() for x in out}:
            out.append(item)
    return out


def company_matches(text: str, company: str) -> bool:
    """True when ``text`` mentions the same employer as ``company``.

    Case, spacing, punctuation and legal endings do not matter ("UWorx Group",
    "Uworx Ltd", "U Worx", "uworx.co.uk"). A different company never matches: the
    distinguishing words have to appear, whole, and in order.
    """
    core = company_core(company)
    if not core:
        return False
    hay = _tokens(text)
    if not hay:
        return False
    n = len(core)
    for i in range(len(hay) - n + 1):
        if hay[i : i + n] == core:
            return True
    # "U Worx" / "U-Worx" for "UWorx": the same letters split across tokens.
    squeezed = "".join(core)
    if len(squeezed) >= 4:
        for width in (2, 3):
            for i in range(len(hay) - width + 1):
                if "".join(hay[i : i + width]) == squeezed:
                    return True
    return False


def mentions_company(text: str, companies: Iterable[str]) -> bool:
    return any(company_matches(text, company) for company in companies if (company or "").strip())
