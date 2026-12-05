"""Coach vocabulary: the kinds of non-physical coaches, and how each is written
in the languages LinkedIn profiles across Europe actually use.

Discovery uses this to build a coach plan (type x place x local wording), and
qualification uses the same words so a "Karrierecoach" found by a German query
is not rejected for not saying "Career Coach".
"""

from __future__ import annotations

import re
from typing import Iterable

#: Coach kinds, most requested first. The key is matched against the job title.
COACH_TYPES: dict[str, tuple[str, ...]] = {
    "career": ("Career Coach", "Career Coaching", "Job Coach", "Outplacement Coach"),
    "executive": ("Executive Coach", "Leadership Coach", "Executive Coaching", "CEO Coach"),
    "life": ("Life Coach", "Life Coaching", "Personal Development Coach"),
    "business": ("Business Coach", "Business Coaching", "Entrepreneur Coach"),
    "leadership": ("Leadership Coach", "Team Coach", "Management Coach"),
    "mindset": ("Mindset Coach", "Confidence Coach", "Transformational Coach"),
    "performance": ("Performance Coach", "High Performance Coach"),
    "relationship": ("Relationship Coach", "Dating Coach"),
    "wellbeing": ("Wellbeing Coach", "Stress Coach", "Resilience Coach"),
    "certified": ("Certified Coach", "ICF Coach", "Professional Coach", "Systemic Coach", "NLP Coach"),
}

#: Local wording per coach kind and country. English forms are searched too.
LOCAL_TERMS: dict[str, dict[str, tuple[str, ...]]] = {
    "career": {
        "germany": ("Karrierecoach", "Karriereberater", "Berufscoach", "Laufbahnberater",
                    "Bewerbungscoach", "Jobcoach", "Karriere Coach", "berufliche Neuorientierung"),
        "austria": ("Karrierecoach", "Karriereberater", "Berufscoach", "Laufbahnberater"),
        "switzerland": ("Karrierecoach", "Laufbahnberater", "Laufbahnberatung", "coach carrière"),
        "france": ("coach carrière", "coach en reconversion", "bilan de compétences",
                   "coach en évolution professionnelle", "conseiller en évolution professionnelle"),
        "belgium": ("loopbaancoach", "coach carrière", "loopbaanbegeleider"),
        "netherlands": ("loopbaancoach", "loopbaanadviseur", "jobcoach", "loopbaanbegeleider"),
        "spain": ("coach de carrera", "orientador laboral", "coach profesional de carrera"),
        "italy": ("coach di carriera", "career counselor", "orientatore"),
        "portugal": ("coach de carreira",),
        "sweden": ("karriärcoach", "studie- och yrkesvägledare"),
        "denmark": ("karrierecoach", "karriererådgiver"),
        "norway": ("karrierecoach", "karriereveileder"),
        "finland": ("uravalmentaja", "urakoutsi"),
        "poland": ("coach kariery", "doradca zawodowy"),
        "czechia": ("kariérní kouč",),
    },
    "executive": {
        "germany": ("Führungskräftecoach", "Executive Coach", "Coach für Führungskräfte", "Leadership Coach"),
        "austria": ("Führungskräftecoach", "Executive Coach"),
        "switzerland": ("Führungskräftecoach", "coach de dirigeants"),
        "france": ("coach de dirigeants", "coach exécutif", "coach en leadership", "coach de managers",
                   "coach d'équipe", "coach professionnel certifié"),
        "belgium": ("coach de dirigeants", "leiderschapscoach"),
        "netherlands": ("leiderschapscoach", "executive coach", "teamcoach"),
        "spain": ("coach ejecutivo", "coach de liderazgo"),
        "italy": ("coach aziendale", "executive coach"),
        "portugal": ("coach executivo",),
        "sweden": ("ledarskapscoach", "chefscoach"),
        "denmark": ("ledercoach", "lederudvikling"),
        "norway": ("ledercoach", "lederutvikling"),
        "finland": ("johdon coach",),
        "poland": ("coach biznesu", "coach menedżerski"),
    },
    "life": {
        "germany": ("Lebensberater", "Lebenscoach", "Persönlichkeitscoach", "Life Coach"),
        "austria": ("Lebensberater", "Lebens- und Sozialberater", "Lebenscoach"),
        "switzerland": ("Lebenscoach", "coach de vie"),
        "france": ("coach de vie", "coach en développement personnel"),
        "belgium": ("coach de vie", "levenscoach"),
        "netherlands": ("levenscoach", "coach persoonlijke ontwikkeling"),
        "spain": ("coach de vida", "coach personal"),
        "italy": ("coach di vita", "life coach"),
        "portugal": ("coach de vida",),
        "sweden": ("livscoach",),
        "denmark": ("livscoach",),
        "norway": ("livscoach",),
        "poland": ("life coach",),
    },
    "business": {
        "germany": ("Business Coach", "Unternehmenscoach", "Wirtschaftscoach"),
        "austria": ("Business Coach", "Unternehmensberater Coach"),
        "france": ("coach d'affaires", "coach business", "coach en entreprise", "coach entrepreneurs"),
        "belgium": ("business coach", "ondernemerscoach"),
        "netherlands": ("ondernemerscoach", "business coach"),
        "spain": ("coach empresarial", "coach de negocios"),
        "italy": ("business coach", "coach aziendale"),
        "portugal": ("coach empresarial",),
        "sweden": ("affärscoach",),
        "poland": ("coach biznesu",),
    },
    "certified": {
        "germany": ("Systemischer Coach", "zertifizierter Coach", "Coach (DBVC)"),
        "austria": ("Systemischer Coach", "Coach"),
        "switzerland": ("Coach BSO", "Systemischer Coach"),
        "france": ("coach professionnel", "coach certifié", "coach RNCP"),
        "belgium": ("coach professionnel",),
        "netherlands": ("coach", "NOBCO coach"),
        "spain": ("coach profesional", "coach certificado"),
        "italy": ("coach professionista", "coach certificato"),
        "portugal": ("coach profissional",),
        "sweden": ("certifierad coach",),
        "denmark": ("certificeret coach",),
        "norway": ("sertifisert coach",),
        "poland": ("coach ICF",),
    },
}

#: Words that mark a profile as one coach kind, in any of the languages above.
#: A profile needs a coach word *and* one of these to count as that kind.
TYPE_CUES: dict[str, tuple[str, ...]] = {
    "career": ("career", "karriere", "karriär", "beruf", "bewerbung", "laufbahn", "job",
               "outplacement", "carrière", "carriere", "reconversion", "évolution professionnelle",
               "bilan de compétences", "loopbaan", "carrera", "carriera", "carreira", "orientador",
               "orientatore", "kariery", "zawodow", "uravalmenn", "neuorientierung", "employability"),
    "executive": ("executive", "exécutif", "executif", "dirigeant", "leadership", "führung",
                  "leader", "management", "manager", "ceo", "c-level", "ejecutivo", "executivo",
                  "liderazgo", "leiderschap", "ledarskap", "chef", "leder", "johdon", "menedżer",
                  "board", "senior leaders", "top management"),
    "life": ("life", "lebens", "de vie", "de vida", "di vita", "levens", "livs",
             "personal development", "persönlichkeit", "développement personnel", "persoonlijke"),
    "business": ("business", "unternehm", "entrepreneur", "affaires", "entreprise", "empresa",
                 "negocio", "aziendal", "ondernemer", "affärs", "biznes", "founder", "startup"),
}

#: Profession words that are not literally "coach" but name the same job.
NON_COACH_WORDS: dict[str, tuple[str, ...]] = {
    "career": ("karriereberater", "laufbahnberater", "laufbahnberatung", "loopbaanadviseur",
               "loopbaanbegeleider", "conseiller en évolution professionnelle", "orientador laboral",
               "doradca zawodowy", "karriereveileder", "karriererådgiver", "uravalmentaja",
               "career counselor", "career counsellor", "career consultant", "career advisor"),
    "life": ("lebensberater", "lebens- und sozialberater"),
}

_COACH_WORD = re.compile(r"(?i)(coach|kouč|koutsi|valmentaja)")


def is_coach_search(titles: Iterable[str], prompt: str = "") -> bool:
    blob = " ".join(t or "" for t in titles).lower()
    if "coach" in blob:
        return True
    return not blob.strip() and "coach" in (prompt or "").lower()


def coach_kinds(titles: Iterable[str], prompt: str = "") -> list[str]:
    """Coach kinds asked for. A plain "Coach" means every non-physical kind,
    with the kinds named in the prompt first."""
    title_blob = " ".join(t or "" for t in titles).lower()
    named_in_titles = [k for k in COACH_TYPES if re.search(rf"\b{k}", title_blob)]
    if named_in_titles:
        return named_in_titles
    prompt_l = (prompt or "").lower()
    named = [k for k in COACH_TYPES if re.search(rf"\b{k}\b", prompt_l)]
    return named + [k for k in COACH_TYPES if k not in named]


def english_terms(kinds: Iterable[str]) -> list[str]:
    out: list[str] = []
    for kind in kinds:
        for term in COACH_TYPES.get(kind, ()):
            if term not in out:
                out.append(term)
    return out


def local_terms(kinds: Iterable[str], country: str) -> list[str]:
    """Local wording for these kinds in one country (lower-case country key).

    Round-robin across kinds, so the first few terms cover every kind asked for
    rather than every way of saying the first one.
    """
    key = (country or "").strip().lower()
    columns: list[tuple[str, ...]] = []
    for kind in kinds:
        source = kind if kind in LOCAL_TERMS else "certified"
        column = LOCAL_TERMS.get(source, {}).get(key, ())
        if column and column not in columns:
            columns.append(column)
    out: list[str] = []
    seen: set[str] = set()
    for index in range(max((len(c) for c in columns), default=0)):
        for column in columns:
            if index < len(column) and column[index].lower() not in seen:
                seen.add(column[index].lower())
                out.append(column[index])
    return out


def title_matches_coach(text: str, titles: Iterable[str], prompt: str = "") -> bool:
    """True when ``text`` (headline / title / snippet head) names the coach asked for.

    A plain "Coach" accepts any coach, including compounds such as
    "Karrierecoach" or "Lebenscoach". A kind ("Career Coach") needs a coach word
    plus a cue for that kind in any supported language, or a local profession
    word for it ("Laufbahnberater").
    """
    hay = (text or "").lower()
    if not hay:
        return False
    title_blob = " ".join(t or "" for t in titles).lower()
    kinds = [k for k in COACH_TYPES if re.search(rf"\b{k}", title_blob)]
    if not kinds:
        if _COACH_WORD.search(hay):
            return True
        return any(word in hay for words in NON_COACH_WORDS.values() for word in words)
    for kind in kinds:
        if any(word in hay for word in NON_COACH_WORDS.get(kind, ())):
            return True
        if any(term.lower() in hay for term in COACH_TYPES[kind]):
            return True
        if any(term.lower() in hay for terms in LOCAL_TERMS.get(kind, {}).values() for term in terms):
            return True
        if _COACH_WORD.search(hay) and any(cue in hay for cue in TYPE_CUES.get(kind, ())):
            return True
    return False
