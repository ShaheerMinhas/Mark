"""Query plan generation.

Builds a bounded, deduplicated set of public-search queries from the user's prompt
and filters by varying one dimension at a time (job title, title synonym,
seniority, industry term, geography, named company, prompt keyword). Varying a
single dimension per query keeps the set diverse; a shared budget plus hashing
keeps it from degenerating into hundreds of near-identical searches.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from backend.lead_finder import (
    _as_list,
    _canonical_job_titles,
    _location_query_terms,
    _query_job_titles,
    _sector_terms,
    _US_SEARCH_CITIES,
    _US_SEARCH_REGIONS,
    _wants_usa,
)
from backend.services.discovery.titles import (
    company_variants,
    employer_search_names,
    title_aliases,
    title_family,
)

PROFILE_SITE = "site:linkedin.com/in"

#: Default ceiling on queries per search. With 12-wide parallel clients this is
#: the main lever on discovery breadth. ~1000 qualified leads need a few thousand
#: candidates, which needs this many distinct searches; results stream to the UI
#: as they land, so the longer run is not a blocking wait.
DEFAULT_MAX_QUERIES = 320

#: Seniority variants, used to widen a role without changing its function.
SENIORITY_PREFIXES = (
    "Head of",
    "VP",
    "Director of",
    "Senior",
    "Lead",
    "Chief",
    "Global Head of",
)

#: Suffix forms that express the same role differently on LinkedIn.
ROLE_SUFFIXES = ("Manager", "Director", "Lead", "Specialist", "Head")

#: Related vocabulary per sector. The industry dimension previously only fired
#: when the user typed several industries themselves, so a single-industry search
#: never explored the words the target companies actually describe themselves with.
INDUSTRY_TERMS: dict[str, tuple[str, ...]] = {
    "logistics": ("freight", "shipping", "supply chain", "3PL", "transport", "warehousing", "distribution"),
    "freight": ("logistics", "shipping", "forwarding", "haulage", "supply chain"),
    "supply chain": ("logistics", "procurement", "sourcing", "operations"),
    "software": ("SaaS", "technology", "platform", "cloud", "IT"),
    "saas": ("software", "cloud", "platform", "B2B software"),
    "technology": ("software", "SaaS", "IT", "digital"),
    "fintech": ("finance", "payments", "banking", "financial services"),
    "finance": ("fintech", "banking", "investment", "financial services"),
    "banking": ("finance", "financial services", "fintech"),
    "insurance": ("insurtech", "underwriting", "financial services"),
    "healthcare": ("medical", "health", "clinical", "hospital", "life sciences"),
    "pharma": ("pharmaceutical", "biotech", "life sciences", "medical"),
    "biotech": ("life sciences", "pharmaceutical", "research"),
    "manufacturing": ("industrial", "production", "factory", "engineering", "OEM"),
    "industrial": ("manufacturing", "engineering", "machinery", "production"),
    "automotive": ("vehicles", "mobility", "OEM", "automotive supplier"),
    "retail": ("ecommerce", "consumer goods", "FMCG", "merchandising"),
    "ecommerce": ("retail", "online retail", "D2C", "marketplace"),
    "fmcg": ("consumer goods", "retail", "food and beverage"),
    "food": ("beverage", "FMCG", "food production", "hospitality"),
    "construction": ("building", "contracting", "infrastructure", "engineering"),
    "real estate": ("property", "construction", "facilities"),
    "energy": ("renewable", "utilities", "power", "oil and gas", "solar"),
    "renewable": ("energy", "solar", "wind", "cleantech", "clean energy"),
    "solar": (
        "solar energy",
        "photovoltaic",
        "PV",
        "renewable",
        "cleantech",
        "clean energy",
        "solar power",
        "solar panel",
        "inverter",
        "EPCs",
    ),
    "solar energy": (
        "solar",
        "photovoltaic",
        "PV",
        "renewable",
        "cleantech",
        "solar power",
        "solar panel",
    ),
    "photovoltaic": ("solar", "PV", "solar energy", "renewable"),
    "cleantech": ("clean energy", "renewable", "solar", "wind", "climate tech"),
    "clean energy": ("renewable", "solar", "wind", "cleantech", "green energy"),
    "telecom": ("telecommunications", "networking", "connectivity", "mobile"),
    "education": ("edtech", "training", "learning", "university"),
    "marketing": ("advertising", "media", "digital agency", "communications"),
    "advertising": ("marketing", "media", "agency", "brand"),
    "consulting": ("advisory", "professional services", "strategy"),
    "legal": ("law firm", "legal services", "compliance"),
    "recruitment": ("staffing", "talent acquisition", "HR services"),
    "hospitality": ("hotel", "travel", "tourism", "restaurant"),
    "gaming": ("games", "esports", "interactive entertainment"),
    "agriculture": ("agritech", "farming", "food production"),
    "mining": ("metals", "minerals", "resources"),
    "aerospace": ("aviation", "defence", "space"),
    "maritime": ("shipping", "ports", "marine", "offshore"),
}

#: Major business cities per country, so a country-level search can fan out. The
#: US is handled separately by ``_US_SEARCH_REGIONS``.
#: US aliases that must expand to states/cities. ``_location_query_terms`` collapses
#: these to ``USA`` / ``United States``, so without this list a USA search never
#: fans out the way Sweden → Stockholm does.
_US_LOCATION_ALIASES = frozenset(
    {
        "united states",
        "united states of america",
        "usa",
        "u.s.",
        "u.s.a.",
        "u.s.a",
        "us",
        "america",
        "north america",
    }
)

COUNTRY_CITIES: dict[str, tuple[str, ...]] = {
    # States first (LinkedIn indexes them well), then major metros.
    "united states": tuple(
        dict.fromkeys((*_US_SEARCH_REGIONS, *_US_SEARCH_CITIES))
    ),
    "sweden": ("Stockholm", "Gothenburg", "Malmö", "Uppsala", "Linköping", "Västerås", "Örebro", "Lund"),
    "norway": ("Oslo", "Bergen", "Trondheim", "Stavanger", "Drammen", "Kristiansand"),
    "denmark": ("Copenhagen", "Aarhus", "Odense", "Aalborg"),
    "finland": ("Helsinki", "Espoo", "Tampere", "Turku", "Oulu"),
    "iceland": ("Reykjavik",),
    "germany": (
        "Berlin", "Munich", "Hamburg", "Frankfurt", "Cologne", "Stuttgart", "Düsseldorf",
        "Leipzig", "Hanover", "Nuremberg", "Dresden", "Bremen", "Dortmund", "Essen", "Bonn",
        "Mannheim", "Karlsruhe", "Münster", "Wiesbaden", "Freiburg", "Augsburg", "Heidelberg",
        "Mainz", "Potsdam", "Kiel", "Aachen", "Bielefeld", "Regensburg", "Würzburg", "Ulm",
        "Kassel", "Braunschweig", "Erfurt", "Rostock", "Lübeck", "Osnabrück", "Saarbrücken",
        "Göttingen", "Magdeburg", "Darmstadt",
    ),
    "united kingdom": (
        "London", "Manchester", "Birmingham", "Leeds", "Edinburgh", "Bristol", "Glasgow",
        "Liverpool", "Newcastle", "Sheffield", "Nottingham", "Cambridge", "Oxford", "Brighton",
        "Cardiff", "Belfast", "Reading",
    ),
    "england": ("London", "Manchester", "Birmingham", "Leeds", "Bristol", "Liverpool", "Brighton"),
    "scotland": ("Edinburgh", "Glasgow", "Aberdeen", "Dundee"),
    "ireland": ("Dublin", "Cork", "Galway", "Limerick"),
    "netherlands": ("Amsterdam", "Rotterdam", "The Hague", "Utrecht", "Eindhoven", "Groningen", "Haarlem", "Arnhem"),
    "belgium": ("Brussels", "Antwerp", "Ghent", "Leuven", "Liège", "Bruges"),
    "france": (
        "Paris", "Lyon", "Marseille", "Toulouse", "Lille", "Bordeaux", "Nantes", "Nice",
        "Strasbourg", "Montpellier", "Rennes", "Grenoble", "Aix-en-Provence", "Toulon",
        "Annecy", "Tours", "Rouen", "Dijon", "Angers", "Clermont-Ferrand",
        "Reims", "Metz", "Nancy", "Caen", "Orléans", "Le Mans", "Brest", "Limoges", "Avignon",
        "Perpignan", "Besançon", "La Rochelle", "Pau", "Nîmes", "Poitiers", "Versailles",
        "Boulogne-Billancourt", "Neuilly-sur-Seine", "La Défense",
    ),
    "spain": ("Madrid", "Barcelona", "Valencia", "Seville", "Bilbao", "Málaga", "Zaragoza", "Palma"),
    "portugal": ("Lisbon", "Porto", "Braga", "Faro"),
    "italy": ("Milan", "Rome", "Turin", "Bologna", "Naples", "Florence", "Verona", "Padua"),
    "switzerland": ("Zurich", "Geneva", "Basel", "Bern", "Lausanne", "Lucerne", "Zug"),
    "austria": ("Vienna", "Graz", "Linz", "Salzburg", "Innsbruck"),
    "poland": ("Warsaw", "Krakow", "Wroclaw", "Poznan", "Gdansk", "Lodz", "Katowice"),
    "czechia": ("Prague", "Brno", "Ostrava"),
    "romania": ("Bucharest", "Cluj-Napoca", "Timisoara", "Iasi"),
    "hungary": ("Budapest", "Debrecen"),
    "greece": ("Athens", "Thessaloniki"),
    "croatia": ("Zagreb", "Split"),
    "bulgaria": ("Sofia", "Plovdiv"),
    "slovakia": ("Bratislava", "Kosice"),
    "slovenia": ("Ljubljana",),
    "estonia": ("Tallinn", "Tartu"),
    "latvia": ("Riga",),
    "lithuania": ("Vilnius", "Kaunas"),
    "malta": ("Valletta",),
    "cyprus": ("Nicosia", "Limassol"),
    "turkey": ("Istanbul", "Ankara", "Izmir"),
    "canada": ("Toronto", "Vancouver", "Montreal", "Calgary", "Ottawa"),
    "mexico": ("Mexico City", "Monterrey", "Guadalajara"),
    "brazil": ("São Paulo", "Rio de Janeiro", "Belo Horizonte", "Curitiba"),
    "australia": ("Sydney", "Melbourne", "Brisbane", "Perth", "Adelaide"),
    "new zealand": ("Auckland", "Wellington", "Christchurch"),
    "india": ("Bangalore", "Mumbai", "Delhi", "Hyderabad", "Pune", "Chennai", "Gurgaon"),
    "pakistan": (
        "Karachi",
        "Lahore",
        "Islamabad",
        "Faisalabad",
        "Rawalpindi",
        "Multan",
        "Peshawar",
        "Gujranwala",
    ),
    "singapore": ("Singapore",),
    "malaysia": ("Kuala Lumpur", "Penang", "Johor Bahru"),
    "indonesia": ("Jakarta", "Surabaya", "Bandung"),
    "japan": ("Tokyo", "Osaka", "Nagoya", "Yokohama"),
    "china": ("Shanghai", "Beijing", "Shenzhen", "Guangzhou", "Hangzhou"),
    "south korea": ("Seoul", "Busan"),
    "israel": ("Tel Aviv", "Jerusalem", "Haifa"),
    "united arab emirates": ("Dubai", "Abu Dhabi", "Sharjah"),
    "uae": ("Dubai", "Abu Dhabi"),
    "saudi arabia": ("Riyadh", "Jeddah", "Dammam"),
    "south africa": ("Johannesburg", "Cape Town", "Durban", "Pretoria"),
    "nigeria": ("Lagos", "Abuja"),
    "kenya": ("Nairobi", "Mombasa"),
    "egypt": ("Cairo", "Alexandria"),
    "luxembourg": ("Luxembourg",),
}

#: A region fans out across countries, then those countries' business cities.
#: Round-robin so a Europe search is not only the first country's capital.
REGIONS: dict[str, tuple[str, ...]] = {
    "europe": (
        "united kingdom",
        "ireland",
        "france",
        "germany",
        "netherlands",
        "belgium",
        "luxembourg",
        "spain",
        "portugal",
        "italy",
        "switzerland",
        "austria",
        "sweden",
        "norway",
        "denmark",
        "finland",
        "poland",
        "czechia",
        "romania",
        "hungary",
        "greece",
        "croatia",
        "bulgaria",
        "slovakia",
        "slovenia",
        "estonia",
        "latvia",
        "lithuania",
        "malta",
        "cyprus",
    ),
    "nordics": ("sweden", "norway", "denmark", "finland", "iceland"),
    "scandinavia": ("sweden", "norway", "denmark"),
    "dach": ("germany", "austria", "switzerland"),
    "benelux": ("belgium", "netherlands", "luxembourg"),
    "western europe": (
        "united kingdom",
        "ireland",
        "france",
        "germany",
        "netherlands",
        "belgium",
        "luxembourg",
        "switzerland",
        "austria",
    ),
    "southern europe": ("spain", "portugal", "italy", "greece"),
}

_REGION_ALIASES = {
    "eu": "europe",
    "european": "europe",
    "europe": "europe",
    "nordic": "nordics",
    "nordics": "nordics",
    "nordic region": "nordics",
    "scandinavia": "scandinavia",
    "scandinavian": "scandinavia",
    "dach": "dach",
    "benelux": "benelux",
    "western europe": "western europe",
    "southern europe": "southern europe",
}

#: Language and synonym forms for roles people actually list. Suffix expansion
#: ("Life Manager") does not find a coach in another language.
ROLE_FAMILIES: dict[str, tuple[str, ...]] = {
    "coach": (
        "Coach",
        "Life Coach",
        "Career Coach",
        "Executive Coach",
        "Business Coach",
        "Mindset Coach",
        "Confidence Coach",
        "Leadership Coach",
        "Lebensberater",
        "Coach de vie",
        "Coach de carrière",
        "Coach professionnel",
        "Coach ejecutivo",
        "Loopbaancoach",
        "Coach di vita",
        "Life Coaching",
    ),
    "cto": (
        "CTO",
        "Chief Technology Officer",
        "Chief Technical Officer",
        "VP Engineering",
        "Head of Engineering",
    ),
    "cio": (
        "CIO",
        "Chief Information Officer",
        "Head of IT",
        "IT Director",
        "Director of IT",
    ),
    "it director": (
        "IT Director",
        "Director of IT",
        "Head of IT",
        "IT-Leiter",
        "Directeur informatique",
        "CIO",
    ),
    "head of it": (
        "Head of IT",
        "IT Director",
        "Director of IT",
        "IT-Leiter",
        "CIO",
    ),
}

#: When the user names no geography, fan out across major business markets so a
#: single-industry search is not stuck on a couple of dozen title variants.
GLOBAL_MARKETS: tuple[str, ...] = (
    "United States",
    "California",
    "Texas",
    "New York",
    "Germany",
    "United Kingdom",
    "Netherlands",
    "India",
    "Australia",
    "Canada",
    "France",
    "Spain",
    "UAE",
    "Singapore",
    "Sweden",
    "Brazil",
    "Japan",
    "China",
)

#: Demonyms the prompt may use instead of the country name ("Swedish logistics").
_DEMONYMS: dict[str, str] = {
    "swedish": "sweden", "norwegian": "norway", "danish": "denmark",
    "finnish": "finland", "icelandic": "iceland", "german": "germany",
    "british": "united kingdom", "english": "england", "scottish": "scotland",
    "irish": "ireland", "dutch": "netherlands", "belgian": "belgium",
    "french": "france", "spanish": "spain", "portuguese": "portugal",
    "italian": "italy", "swiss": "switzerland", "austrian": "austria",
    "polish": "poland", "czech": "czechia", "romanian": "romania",
    "hungarian": "hungary", "greek": "greece", "turkish": "turkey",
    "american": "united states",
    "canadian": "canada", "mexican": "mexico", "brazilian": "brazil",
    "australian": "australia", "indian": "india", "pakistani": "pakistan",
    "singaporean": "singapore", "malaysian": "malaysia", "indonesian": "indonesia",
    "japanese": "japan", "chinese": "china", "korean": "south korea",
    "israeli": "israel", "emirati": "united arab emirates",
    "saudi": "saudi arabia", "nigerian": "nigeria", "kenyan": "kenya",
    "egyptian": "egypt",
}


def expand_industry(term: str) -> list[str]:
    """Related sector vocabulary for one industry, or [] when unknown.

    Longer keys win: ``solar energy`` must not collapse to the generic ``energy``
    bag, or solar searches lose their specialist vocabulary.
    """
    key = re.sub(r"\s+", " ", (term or "").strip().lower())
    if not key:
        return []
    if key in INDUSTRY_TERMS:
        return list(INDUSTRY_TERMS[key])
    # Prefer the longest contained industry key ("solar energy" over "energy").
    matches = [
        known
        for known in INDUSTRY_TERMS
        if re.search(rf"\b{re.escape(known)}\b", key)
    ]
    if not matches:
        return []
    known = max(matches, key=len)
    return list(INDUSTRY_TERMS[known])


def _resolve_country(term: str, prompt: str = "") -> str:
    """Map a location string (or a demonym in the prompt) to a COUNTRY_CITIES key."""
    key = re.sub(r"\s+", " ", (term or "").strip().lower()).strip(" ,.")
    if key in _US_LOCATION_ALIASES:
        return "united states"
    if key in COUNTRY_CITIES:
        return key
    if key in _DEMONYMS:
        return _DEMONYMS[key]
    # "United States of America" / multi-word aliases after stripping punctuation.
    for alias in sorted(_US_LOCATION_ALIASES, key=len, reverse=True):
        if alias in key:
            return "united states"
    for word in _WORD.findall(prompt or ""):
        lowered = word.lower()
        if lowered in _US_LOCATION_ALIASES:
            return "united states"
        mapped = _DEMONYMS.get(lowered) or (
            lowered if lowered in COUNTRY_CITIES else ""
        )
        if mapped:
            return mapped
    return ""


def _place_key(term: str) -> str:
    return re.sub(r"\s+", " ", (term or "").strip().lower()).strip(" ,.")


def region_key(term: str) -> str:
    """Return a REGIONS key when ``term`` itself names a region, else ""."""
    key = _place_key(term)
    if not key:
        return ""
    if key in REGIONS:
        return key
    return _REGION_ALIASES.get(key, "")


def region_countries(term: str) -> list[str]:
    """Country names covered by a region, or [] when ``term`` is not a region."""
    region = region_key(term)
    if not region:
        return []
    return [country.title() if country != "united kingdom" else "United Kingdom" for country in REGIONS[region]]


def _cities_for_region(region: str, *, exclude: str = "") -> list[str]:
    """Round-robin cities so one country does not consume the whole plan."""
    columns = [list(COUNTRY_CITIES.get(country, ())) for country in REGIONS.get(region, ())]
    out: list[str] = []
    seen: set[str] = set()
    skip = _place_key(exclude)
    depth = max((len(column) for column in columns), default=0)
    for index in range(depth):
        for column in columns:
            if index >= len(column):
                continue
            city = column[index]
            key = city.lower()
            if not key or key == skip or key in seen:
                continue
            seen.add(key)
            out.append(city)
            if len(out) >= 48:
                return out
    return out


def _region_in_text(text: str) -> str:
    blob = _place_key(text)
    if not blob:
        return ""
    for alias, region in sorted(_REGION_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", blob):
            return region
    return ""


def expand_geography(term: str, prompt: str = "") -> list[str]:
    """Cities for a country or a region, or [] when the place is unknown.

    A region named in the prompt is used only when ``term`` is empty, so a
    Stockholm search is not replaced by every European city.
    """
    key = _place_key(term)
    region = region_key(term)
    if not region and not key:
        region = _region_in_text(prompt)
    if region:
        return _cities_for_region(region, exclude=key)
    country = _resolve_country(term, prompt)
    if not country:
        return []
    cities = COUNTRY_CITIES.get(country, ())
    # Drop the place the user already asked for.
    return [city for city in cities if city.lower() != key]


def expand_roles(title: str) -> list[str]:
    """Language and synonym forms for a role, not mechanical suffix variants."""
    key = re.sub(r"\s+", " ", (title or "").strip().lower())
    if not key:
        return []
    if key in ROLE_FAMILIES:
        family = ROLE_FAMILIES[key]
    elif "coach" in key:
        family = ROLE_FAMILIES["coach"]
    else:
        family = ()
        for known, variants in ROLE_FAMILIES.items():
            if known in key or key in known:
                family = variants
                break
    return [item for item in family if item.lower() != key]


#: Named employers (esp. universities) that LinkedIn indexes under several strings.
#: Expanding these multiplies discovery hits without loosening qualification.
COMPANY_ALIASES: dict[str, tuple[str, ...]] = {
    "nust": (
        "NUST",
        "National University of Sciences and Technology",
        "NUST Islamabad",
        "NUST SMME",
        "NUST SEECS",
        "NUST CEME",
        "NUST SCEE",
        "NUST NBS",
    ),
    "fast": (
        "FAST",
        "FAST NUCES",
        "NUCES",
        "National University of Computer and Emerging Sciences",
        "FAST Islamabad",
        "FAST Lahore",
    ),
    "lums": (
        "LUMS",
        "Lahore University of Management Sciences",
        "LUMS Lahore",
    ),
    "uet": (
        "UET",
        "UET Lahore",
        "University of Engineering and Technology",
        "UET Taxila",
    ),
    "umt": (
        "UMT",
        "University of Management and Technology",
        "UMT Lahore",
    ),
    "ucp": (
        "UCP",
        "University of Central Punjab",
        "UCP Lahore",
    ),
    "comsats": (
        "COMSATS",
        "COMSATS University",
        "COMSATS University Islamabad",
        "CUI",
        "COMSATS Lahore",
    ),
    "uaf": (
        "UAF",
        "University of Agriculture Faisalabad",
        "University of Agriculture, Faisalabad",
    ),
    "gcuf": (
        "GCUF",
        "Government College University Faisalabad",
    ),
    "punjab university": (
        "University of the Punjab",
        "Punjab University",
        "PU Lahore",
    ),
    "qau": (
        "QAU",
        "Quaid-i-Azam University",
        "Quaid i Azam University Islamabad",
    ),
    "bahria university": (
        "Bahria University",
        "Bahria University Islamabad",
        "Bahria University Lahore",
    ),
    "national university of sciences and technology": (
        "NUST",
        "NUST Islamabad",
        "NUST SMME",
        "NUST SEECS",
    ),
    "fast nuces": (
        "FAST",
        "NUCES",
        "National University of Computer and Emerging Sciences",
    ),
    "lahore university of management sciences": ("LUMS",),
    "university of engineering and technology": ("UET", "UET Lahore", "UET Taxila"),
    "university of management and technology": ("UMT", "UMT Lahore"),
    "university of central punjab": ("UCP",),
    "comsats university": ("COMSATS", "CUI", "COMSATS University Islamabad"),
    "university of agriculture faisalabad": ("UAF",),
    "government college university faisalabad": ("GCUF",),
    "university of the punjab": ("Punjab University", "PU Lahore"),
    "quaid-i-azam university": ("QAU",),
}


def expand_company(term: str) -> list[str]:
    """Alternate employer spellings for a named company filter."""
    key = re.sub(r"\s+", " ", (term or "").strip().lower()).strip(" ,.")
    if not key:
        return []
    aliases = COMPANY_ALIASES.get(key)
    if not aliases:
        return []
    return [alias for alias in aliases if alias.lower() != key]


_WORD = re.compile(r"[A-Za-z][A-Za-z&/+-]{2,}")
_PROMPT_STOPWORDS = {
    "and", "the", "for", "who", "are", "with", "that", "this", "from", "find",
    "list", "people", "person", "companies", "company", "contacts", "leads",
    "working", "work", "based", "looking", "want", "need", "all", "any", "top",
    "small", "medium", "large", "active", "online", "near", "around", "their",
    "our", "get", "give", "show", "more", "than", "into", "over", "about",
    "employees", "employee", "staff", "workers", "members", "team",
}


@dataclass(frozen=True)
class QuerySpec:
    text: str
    dimension: str
    page: int = 1
    priority: int = 0
    #: The user-typed title this query is for. Lets a plan (and a test) check that
    #: every title got its share. Not part of the query's identity.
    title: str = ""

    @property
    def hash(self) -> str:
        normalized = re.sub(r"\s+", " ", self.text.strip().lower())
        return hashlib.sha256(f"{normalized}|{self.page}".encode()).hexdigest()[:32]


def _quote(value: str) -> str:
    cleaned = re.sub(r'["\\]', "", (value or "").strip())
    return f'"{cleaned}"' if cleaned else ""


def _compose(*parts: str) -> str:
    return " ".join(part for part in (PROFILE_SITE, *parts) if part).strip()


def _title_synonyms(title: str) -> list[str]:
    """Expand a role into recognisable variants without inventing new functions."""
    base = (title or "").strip()
    if not base:
        return []
    out: list[str] = []
    stem = base
    for suffix in ROLE_SUFFIXES:
        stem = re.sub(rf"\s*\b{suffix}\b\s*$", "", stem, flags=re.I).strip()
    if not stem:
        return []
    for suffix in ROLE_SUFFIXES:
        candidate = f"{stem} {suffix}".strip()
        if candidate.lower() != base.lower():
            out.append(candidate)
    for prefix in SENIORITY_PREFIXES:
        candidate = f"{prefix} {stem}".strip()
        if candidate.lower() != base.lower():
            out.append(candidate)
    return out


def _stem(word: str) -> str:
    """Crude singular form, so "managers" counts as covered by "Manager"."""
    lowered = word.lower()
    for suffix in ("ies", "es", "s"):
        if len(lowered) > len(suffix) + 2 and lowered.endswith(suffix):
            return lowered[: -len(suffix)]
    return lowered


def prompt_keywords(prompt: str, *, exclude: Iterable[str] = ()) -> list[str]:
    """Content words from the prompt not already covered by a structured filter."""
    covered = {_stem(token) for item in exclude for token in _WORD.findall(item or "")}
    out: list[str] = []
    seen: set[str] = set()
    for word in _WORD.findall(prompt or ""):
        lowered = word.lower()
        stem = _stem(word)
        # Stopwords are listed in their natural form, so check the word as written
        # as well as its stem.
        if lowered in _PROMPT_STOPWORDS or stem in _PROMPT_STOPWORDS:
            continue
        if stem in covered or stem in seen or len(stem) < 4:
            continue
        seen.add(stem)
        out.append(word)
    return out


def _extend_unique(base: Sequence[str], extra: Iterable[str]) -> list[str]:
    """``base`` plus any of ``extra`` not already present, case-insensitively."""
    out = list(base)
    seen = {item.strip().lower() for item in out}
    for item in extra:
        key = (item or "").strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _dedupe(specs: Sequence[QuerySpec], limit: int) -> list[QuerySpec]:
    out: list[QuerySpec] = []
    seen: set[str] = set()
    ordered = sorted(enumerate(specs), key=lambda pair: (pair[1].priority, pair[0]))
    for _, spec in ordered:
        if not spec.text or spec.text == PROFILE_SITE:
            continue
        if spec.hash in seen:
            continue
        seen.add(spec.hash)
        out.append(spec)
        if len(out) >= limit:
            break
    return out


#: Bigger coaching markets get more of a region plan per round.
_LARGE_COACH_MARKETS = frozenset(
    {"united kingdom", "germany", "france", "netherlands", "spain", "italy", "switzerland",
     "belgium", "sweden", "ireland", "poland", "austria", "denmark", "portugal"}
)


def _country_label(country: str) -> str:
    return "United Kingdom" if country == "united kingdom" else country.title()


#: Sub-national places LinkedIn shows in profile locations ("Bavaria, Germany").
COUNTRY_SUBREGIONS: dict[str, tuple[str, ...]] = {
    "germany": ("Bavaria", "North Rhine-Westphalia", "Baden-Württemberg", "Hesse", "Lower Saxony",
                "Bayern", "Nordrhein-Westfalen", "Hessen", "Niedersachsen", "Sachsen", "Rheinland-Pfalz",
                "Schleswig-Holstein"),
    "france": ("Île-de-France", "Auvergne-Rhône-Alpes", "Provence-Alpes-Côte d'Azur", "Occitanie",
               "Nouvelle-Aquitaine", "Hauts-de-France", "Grand Est", "Bretagne", "Pays de la Loire",
               "Normandie"),
    "united kingdom": ("England", "Scotland", "Wales", "Greater London", "Surrey", "Kent", "Yorkshire"),
    "spain": ("Comunidad de Madrid", "Cataluña", "Catalonia", "Andalucía", "Comunidad Valenciana"),
    "italy": ("Lombardia", "Lazio", "Piemonte", "Emilia-Romagna", "Veneto", "Toscana"),
    "netherlands": ("North Holland", "South Holland", "Noord-Brabant", "Gelderland"),
    "switzerland": ("Canton of Zurich", "Vaud", "Geneva"),
    "belgium": ("Flanders", "Wallonia", "Brussels Region"),
    "austria": ("Upper Austria", "Lower Austria", "Styria", "Tyrol"),
}


#: How profiles write a country in its own language (and common English variants).
COUNTRY_LOCAL_NAMES: dict[str, tuple[str, ...]] = {
    "germany": ("Deutschland", "Allemagne", "Alemania", "Germania"),
    "france": ("Frankreich", "Francia"),
    "united kingdom": ("UK", "Great Britain", "England", "Scotland", "Wales", "Northern Ireland", "Royaume-Uni"),
    "ireland": ("Éire", "Irland"),
    "netherlands": ("Nederland", "Holland", "The Netherlands", "Niederlande", "Pays-Bas"),
    "belgium": ("België", "Belgique", "Belgien"),
    "spain": ("España", "Spanien", "Espagne", "Catalunya"),
    "portugal": ("Portugal",),
    "italy": ("Italia", "Italien", "Italie"),
    "switzerland": ("Schweiz", "Suisse", "Svizzera", "Suiza"),
    "austria": ("Österreich", "Autriche"),
    "sweden": ("Sverige", "Schweden", "Suède"),
    "norway": ("Norge", "Norwegen", "Norvège"),
    "denmark": ("Danmark", "Dänemark"),
    "finland": ("Suomi", "Finnland"),
    "poland": ("Polska", "Polen", "Pologne"),
    "czechia": ("Czech Republic", "Česko", "Tschechien"),
    "romania": ("România", "Rumänien"),
    "hungary": ("Magyarország", "Ungarn"),
    "greece": ("Ελλάδα", "Griechenland", "Hellas"),
    "croatia": ("Hrvatska", "Kroatien"),
    "bulgaria": ("България", "Bulgarien"),
    "slovakia": ("Slovensko", "Slowakei"),
    "slovenia": ("Slovenija", "Slowenien"),
    "estonia": ("Eesti", "Estland"),
    "latvia": ("Latvija", "Lettland"),
    "lithuania": ("Lietuva", "Litauen"),
    "luxembourg": ("Luxemburg",),
    "iceland": ("Ísland", "Island"),
    "malta": ("Malta",),
    "cyprus": ("Κύπρος", "Zypern"),
}

#: Local spellings of big cities, as profiles write them.
CITY_LOCAL_NAMES: dict[str, tuple[str, ...]] = {
    "germany": ("München", "Köln", "Nürnberg", "Hannover", "Frankfurt am Main", "Düsseldorf", "Ruhrgebiet"),
    "austria": ("Wien",),
    "switzerland": ("Zürich", "Genève", "Genf", "Luzern", "Bâle", "Berne"),
    "italy": ("Milano", "Roma", "Torino", "Napoli", "Firenze", "Padova", "Venezia"),
    "spain": ("Sevilla", "Málaga", "València"),
    "portugal": ("Lisboa",),
    "czechia": ("Praha",),
    "poland": ("Warszawa", "Kraków", "Wrocław", "Poznań", "Gdańsk", "Łódź"),
    "belgium": ("Bruxelles", "Brussel", "Antwerpen", "Gent", "Luik", "Brugge"),
    "netherlands": ("Den Haag", "'s-Gravenhage", "Randstad"),
    "denmark": ("København", "Århus"),
    "sweden": ("Göteborg",),
    "greece": ("Athina", "Αθήνα"),
    "romania": ("București",),
    "france": ("Région de Paris", "Grand Paris"),
}


def scope_countries(term: str, prompt: str = "") -> list[str]:
    """COUNTRY_CITIES keys covered by a location (a region, or one country)."""
    region = region_key(term) or ("" if (term or "").strip() else _region_in_text(prompt))
    if region:
        return list(REGIONS.get(region, ()))
    country = _resolve_country(term, "")
    return [country] if country else []


def place_tokens(term: str, prompt: str = "") -> list[str]:
    """Every place name that counts as inside ``term``: the countries of a region
    or the country itself, local spellings, sub-regions and business cities."""
    out: list[str] = [part for part in _as_list(term)]
    for country in scope_countries(term, prompt):
        out.append(_country_label(country))
        out.extend(COUNTRY_LOCAL_NAMES.get(country, ()))
        out.extend(COUNTRY_SUBREGIONS.get(country, ()))
        out.extend(COUNTRY_CITIES.get(country, ()))
        out.extend(CITY_LOCAL_NAMES.get(country, ()))
    seen: set[str] = set()
    unique: list[str] = []
    for place in out:
        key = (place or "").strip().lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(place)
    return unique


def home_countries(requested: str) -> list[str]:
    """Lower-case countries that contain a city named in ``requested``.

    "Lahore" is in Pakistan, so a profile that says "Lahore, Pakistan" is in the
    place that was asked for, not in a different country.
    """
    wanted = {part.strip().lower() for part in _as_list(requested)}
    if not wanted:
        return []
    out: list[str] = []
    for country, cities in COUNTRY_CITIES.items():
        if country in wanted:
            continue
        if wanted & {city.lower() for city in cities}:
            out.append(country)
            out.extend(name.lower() for name in COUNTRY_LOCAL_NAMES.get(country, ()))
    return out


def known_places() -> list[str]:
    """Every country, local country name, sub-region and city this module knows."""
    out: list[str] = []
    for country, cities in COUNTRY_CITIES.items():
        out.append(country)
        out.extend(cities)
        out.extend(COUNTRY_LOCAL_NAMES.get(country, ()))
        out.extend(COUNTRY_SUBREGIONS.get(country, ()))
        out.extend(CITY_LOCAL_NAMES.get(country, ()))
    return out


def _coach_country_queries(
    country: str, kinds: list[str], *, label: str = "", city_depth: int = 2
) -> list[QuerySpec]:
    """Coach queries for one country, best first.

    Round 0 asks the main wording against the country and every city; later
    rounds rotate the remaining English and local wording across the same
    places, so truncating the list keeps breadth across cities.
    """
    from backend.services.discovery.coach_terms import COACH_TYPES, local_terms

    label = label or _country_label(country)
    english_main = [COACH_TYPES[k][0] for k in kinds if k in COACH_TYPES]
    english_more = [term for k in kinds for term in COACH_TYPES.get(k, ())[1:]]
    local = local_terms(kinds, country)
    # Alternate English and local wording: E0, L0, E1, L1, ... then the rest.
    terms: list[str] = []
    for index in range(max(len(english_main), len(local))):
        if index < len(english_main):
            terms.append(english_main[index])
        if index < len(local):
            terms.append(local[index])
    terms = _extend_unique(terms, english_more)
    if not terms:
        terms = ["Coach"]
    cities = list(COUNTRY_CITIES.get(country, ()))
    subregions = list(COUNTRY_SUBREGIONS.get(country, ()))

    ranked: list[tuple[int, int, QuerySpec]] = []
    for r, term in enumerate(terms):
        ranked.append((r, 0, QuerySpec(_compose(_quote(term), _quote(label)), "role_language" if term in local else "title")))
    for ci, city in enumerate(cities):
        for r in range(min(city_depth, len(terms))):
            term = terms[(ci + r) % len(terms)] if r else terms[ci % min(len(terms), 2)]
            ranked.append((r, ci + 1, QuerySpec(_compose(_quote(term), _quote(city)), "geography")))
    for si, place in enumerate(subregions):
        term = terms[si % len(terms)]
        ranked.append((1, len(cities) + si + 1, QuerySpec(_compose(_quote(term), _quote(place)), "geography")))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [spec for _, _, spec in ranked]


def build_coach_plan(prompt: str, filters: dict[str, Any], *, budget: int) -> list[QuerySpec]:
    """A coach search across a region or a country.

    Volume comes from breadth: each engine returns a handful of profiles per
    query, so hundreds of leads need a few hundred distinct (coach kind x place
    x local wording) queries rather than seniority variants of "Coach".
    Returns [] when the place is not a known region or country.
    """
    from backend.services.discovery.coach_terms import coach_kinds

    location = str(filters.get("location") or "")
    titles = _query_job_titles(_as_list(filters.get("job_titles")), prompt) or _canonical_job_titles(
        _as_list(filters.get("job_titles")), prompt
    )
    kinds = coach_kinds(titles, prompt)
    region = region_key(location) or ("" if location.strip() else _region_in_text(prompt))
    if region:
        countries = list(REGIONS.get(region, ()))
        per_country = [_coach_country_queries(c, kinds, city_depth=3) for c in countries]
        head = [
            QuerySpec(_compose(_quote(t), _quote(location.strip() or region.title())), "title", priority=0)
            for t in titles[:2]
        ]
        ordered: list[QuerySpec] = list(head)
        cursors = [0] * len(countries)
        while any(cursors[i] < len(per_country[i]) for i in range(len(countries))):
            for i, country in enumerate(countries):
                take = 2 if country in _LARGE_COACH_MARKETS else 1
                for _ in range(take):
                    if cursors[i] < len(per_country[i]):
                        ordered.append(per_country[i][cursors[i]])
                        cursors[i] += 1
        # Keep the round-robin order: priorities would regroup by query kind.
        ordered = [QuerySpec(spec.text, spec.dimension, page=spec.page, priority=0) for spec in ordered]
        return _dedupe(ordered, budget)
    country = _resolve_country(location, prompt)
    if not country or country == "united states":
        return []
    label = location.strip() if location.strip().lower() == country else _country_label(country)
    # One country can afford every city several times over.
    specs = _coach_country_queries(country, kinds, label=label, city_depth=6)
    for title in titles[:3]:
        specs.insert(0, QuerySpec(_compose(_quote(title), _quote(label)), "title"))
    return _dedupe(specs, budget)


def _coach_budget(filters: dict[str, Any], max_queries: int) -> int:
    """A coach plan gets ~0.6 queries per wanted lead (300 for a 500 search)."""
    if max_queries != DEFAULT_MAX_QUERIES:
        return max_queries
    try:
        wanted = int((filters or {}).get("max_results") or 500)
    except (TypeError, ValueError):
        wanted = 500
    return max(60, min(max_queries, wanted * 3 // 5))


def build_query_plan(
    prompt: str,
    filters: dict[str, Any] | None = None,
    *,
    max_queries: int = DEFAULT_MAX_QUERIES,
) -> list[QuerySpec]:
    """Return the ordered, deduplicated queries to run for this search."""
    f = filters or {}
    from backend.services.discovery.coach_terms import is_coach_search

    if is_coach_search(_as_list(f.get("job_titles")), prompt) and not str(f.get("company") or "").strip():
        coach_specs = build_coach_plan(prompt, f, budget=_coach_budget(f, max_queries))
        if coach_specs:
            return coach_specs
    location = str(f.get("location") or "")
    industry = str(f.get("industry") or "")
    company = str(f.get("company") or "")
    job_titles = _as_list(f.get("job_titles"))

    titles = _query_job_titles(job_titles, prompt) or _canonical_job_titles(job_titles, prompt)
    sectors = [s for s in _sector_terms(prompt, industry, company) if s]
    locations = [loc for loc in _location_query_terms(location, prompt) if loc]
    companies = _as_list(company)
    for named in list(companies):
        companies = _extend_unique(companies, employer_search_names(named))
    keywords = prompt_keywords(prompt, exclude=[*titles, *sectors, *locations, *companies])

    primary_sector = sectors[0] if sectors else ""
    primary_location = locations[0] if locations else ""

    # A named employer decides who qualifies (the gate rejects anyone whose profile
    # does not mention it), so every query has to carry it. Spending the budget on
    # "Technology Lahore" found hundreds of people the gate then threw away.
    if companies and titles:
        company_specs = _company_plan(
            titles=titles,
            typed_companies=_as_list(company),
            company_aliases=companies,
            locations=locations,
            industries=_as_list(industry),
            keywords=keywords,
        )
        if company_specs:
            return _dedupe(company_specs, _query_budget(f, max_queries))

    # Widen the sector and geography lists before building the dimensions below.
    # Both dimensions slice from index 1 onward, so without this a search naming a
    # single industry and a single country produces title variations only.
    #
    # Expand from the *raw* location filter, not the collapsed ``USA`` /
    # ``United States`` tokens — otherwise "United States of America" never
    # fans out into California / Texas / Austin the way Sweden → Stockholm does.
    sectors = _extend_unique(sectors, expand_industry(primary_sector or industry))
    # Each place is expanded on its own: "London, Berlin" stays two cities, and
    # "Europe" becomes a round-robin of European cities. A region named only in
    # the prompt is picked up when the location field is blank.
    place_sources = _as_list(location) or ([primary_location] if primary_location else [""])
    for place in place_sources:
        locations = _extend_unique(locations, expand_geography(place, prompt))
    # Named universities / employers often appear under several LinkedIn strings.
    for named in list(companies):
        companies = _extend_unique(companies, expand_company(named))
    # Industry-only searches used to stop after ~20 title/sector variants. Fan out
    # across major markets so the candidate pool can actually reach hundreds.
    if not locations and not location.strip():
        locations = list(GLOBAL_MARKETS)
    specs: list[QuerySpec] = []

    # Dimension 1 — the requested titles against the primary sector/geography.
    for title in titles[:6]:
        specs.append(
            QuerySpec(
                _compose(_quote(title), primary_sector, _quote(primary_location)),
                "title",
                priority=0,
            )
        )

    # Dimension 2 — title synonyms, seniority, and real language variants.
    role_variants: list[str] = []
    for title in titles[:4]:
        for synonym in _title_synonyms(title)[:8]:
            specs.append(
                QuerySpec(
                    _compose(_quote(synonym), primary_sector, _quote(primary_location)),
                    "title_synonym",
                    priority=1,
                )
            )
        role_variants = _extend_unique(role_variants, expand_roles(title))
    for variant in role_variants[:14]:
        specs.append(
            QuerySpec(
                _compose(_quote(variant), primary_sector, _quote(primary_location)),
                "title_synonym",
                priority=1,
            )
        )

    # Dimension 3 — alternative industry/sector terminology.
    for sector in sectors[1:12]:
        for title in titles[:4]:
            specs.append(
                QuerySpec(
                    _compose(_quote(title), sector, _quote(primary_location)),
                    "industry_term",
                    priority=2,
                )
            )

    # Dimension 4 — additional geographies, named by the user, expanded from a
    # country or region into its cities, or the global market sweep above.
    # 36 places is what turns "Europe" into a plan the size of the December runs.
    for loc in locations[:36]:
        if loc.lower() == (primary_location or "").lower():
            continue
        for title in titles[:3]:
            specs.append(
                QuerySpec(
                    _compose(_quote(title), primary_sector, _quote(loc)),
                    "geography",
                    priority=2,
                )
            )
        # Cross a couple of industry synonyms into each market for volume.
        for sector in sectors[1:4]:
            for title in titles[:2]:
                specs.append(
                    QuerySpec(
                        _compose(_quote(title), sector, _quote(loc)),
                        "geography",
                        priority=3,
                    )
                )
        # A few language variants per city, after the user's own wording.
        for variant in role_variants[:4]:
            specs.append(
                QuerySpec(
                    _compose(_quote(variant), _quote(loc)),
                    "role_language",
                    priority=3,
                )
            )

    # Dimension 5 — named companies the user supplied (plus aliases).
    # Cross each employer into a few cities when geography is known so a
    # "NUST + Pakistan" search actually hits Islamabad / Rawalpindi campuses.
    company_locs = locations[:8] or ([primary_location] if primary_location else [""])
    for named in companies[:12]:
        for title in titles[:3]:
            specs.append(
                QuerySpec(_compose(_quote(title), _quote(named)), "company", priority=1)
            )
            for loc in company_locs[:6]:
                if not loc:
                    continue
                specs.append(
                    QuerySpec(
                        _compose(_quote(title), _quote(named), _quote(loc)),
                        "company",
                        priority=1,
                    )
                )

    # Dimension 6 — prompt keywords not covered by a structured filter.
    for keyword in keywords[:6]:
        for title in titles[:3]:
            specs.append(
                QuerySpec(
                    _compose(_quote(title), keyword, _quote(primary_location)),
                    "keyword",
                    priority=3,
                )
            )

    # Dimension 7 — a US regional sweep when the user asked for the US, or when
    # they named no geography at all (global industry searches lean on the US index).
    if titles and (_wants_usa(location, prompt) or not location.strip()):
        for index, region in enumerate(_US_SEARCH_REGIONS[:10]):
            specs.append(
                QuerySpec(
                    _compose(
                        _quote(titles[index % min(3, len(titles))]), primary_sector, region
                    ),
                    "geography",
                    priority=4,
                )
            )

    if not specs and titles:
        specs.append(QuerySpec(_compose(_quote(titles[0])), "title"))

    return _dedupe(specs, _query_budget(f, max_queries))


def _interleave(groups: Sequence[Sequence[QuerySpec]]) -> list[QuerySpec]:
    """Round-robin across titles so none is starved when the budget cuts the plan."""
    out: list[QuerySpec] = []
    longest = max((len(group) for group in groups), default=0)
    for index in range(longest):
        for group in groups:
            if index < len(group):
                out.append(group[index])
    return out


#: Seniority prefixes worth a query for a role the user typed bare.
_COMPANY_PLAN_SENIORITY = ("Senior", "Associate", "Lead")


def _title_query_forms(title: str) -> list[str]:
    """Names to search for one typed title: as typed, then the other names for the
    same job, then seniority forms. Typed form first."""
    forms = title_aliases(title)
    if title_family(title) == "swe" and forms:
        base = forms[0]
        if not re.match(r"(?i)^(senior|sr\.?|junior|jr\.?|associate|lead|principal|staff)\b", base):
            forms = _extend_unique(forms, [f"{prefix} {base}" for prefix in _COMPANY_PLAN_SENIORITY])
    elif not title_family(title):
        forms = _extend_unique(forms, expand_roles(title))
        forms = _extend_unique(forms, [f"{prefix} {title}" for prefix in ("Senior", "Lead")])
    return forms


def _company_plan(
    *,
    titles: Sequence[str],
    typed_companies: Sequence[str],
    company_aliases: Sequence[str],
    locations: Sequence[str],
    industries: Sequence[str],
    keywords: Sequence[str],
) -> list[QuerySpec]:
    """Queries for a search that names an employer: the company is in every one.

    Breadth comes from the title (its other names and seniority forms), the
    company's spellings ("UWorx", "UWorx Group", "UWorx Ltd") and nearby places,
    never from dropping the company. Within each tier the user's titles alternate
    so each gets the same share of the budget.
    """
    typed = [c for c in typed_companies if (c or "").strip()]
    expanded_typed: list[str] = []
    for named in typed[:3]:
        expanded_typed = _extend_unique(expanded_typed, employer_search_names(named) or [named])
    forms: list[str] = []
    for named in expanded_typed[:3]:
        forms = _extend_unique(forms, company_variants(named))
    forms = _extend_unique(forms, [c for c in company_aliases if c not in expanded_typed])
    if not forms:
        return []
    place = locations[0] if locations else ""
    places = [place] if place else []
    places_all = [*places, ""] if place else [""]
    titles = list(titles[:6])
    variants = {title: _title_query_forms(title) for title in titles}

    def spec(text_title: str, company: str, loc: str, dimension: str, priority: int, owner: str,
             extra: str = "") -> QuerySpec:
        return QuerySpec(
            _compose(_quote(text_title), _quote(company), extra, _quote(loc)),
            dimension,
            priority=priority,
            title=owner,
        )

    specs: list[QuerySpec] = []

    # Tier 0: each typed title with the company, with and without the place.
    specs.extend(
        _interleave(
            [[spec(t, forms[0], loc, "title", 0, t) for loc in places_all] for t in titles]
        )
    )

    # Tier 1: the other names for each title, still with the company.
    specs.extend(
        _interleave(
            [
                [
                    spec(alias, forms[0], loc, "title_synonym", 1, t)
                    for alias in variants[t][1:]
                    for loc in places_all
                ]
                for t in titles
            ]
        )
    )

    # Tier 2: the company's other spellings against the typed title and its first
    # few aliases.
    specs.extend(
        _interleave(
            [
                [
                    spec(alias, form, loc, "company", 2, t)
                    for form in forms[1:4]
                    for alias in variants[t][:3]
                    for loc in places_all
                ]
                for t in titles
            ]
        )
    )

    # Tier 3: nearby places, the user's industry words, and prompt keywords, each
    # still next to the company.
    extras: list[list[QuerySpec]] = []
    for t in titles:
        group: list[QuerySpec] = []
        for loc in [x for x in locations[1:5] if x]:
            group.append(spec(t, forms[0], loc, "geography", 3, t))
        for industry_term in [x for x in industries if x][:2]:
            group.append(spec(t, forms[0], place, "industry_term", 3, t, extra=industry_term))
        for keyword in list(keywords)[:3]:
            group.append(spec(t, forms[0], place, "keyword", 3, t, extra=keyword))
        extras.append(group)
    specs.extend(_interleave(extras))
    return specs


def _query_budget(filters: dict[str, Any], max_queries: int) -> int:
    """Size the plan to the lead target without collapsing a real search.

    Callers that pass an explicit ``max_queries`` are unchanged. A 500-person
    search needs on the order of the 1 December runs (~150–200 queries). Pacing
    keeps that from exhausting the free engines; shrinking the plan to a couple
    of dozen queries is what made later searches come back empty.
    """
    if max_queries != DEFAULT_MAX_QUERIES:
        return max_queries
    raw = (filters or {}).get("max_results")
    if raw in (None, ""):
        return max_queries
    try:
        wanted = int(raw)
    except (TypeError, ValueError):
        return max_queries
    return max(36, min(max_queries, max(36, wanted // 3)))


def second_page(spec: QuerySpec) -> QuerySpec:
    """A follow-up page for a query that filled its first page."""
    return QuerySpec(
        spec.text, spec.dimension, page=spec.page + 1, priority=spec.priority + 5, title=spec.title
    )
