"""Email pattern fallback: the step after the normal lookup finds nothing.

1. **Company domain** from what we already know: the lead's company domain or
   website, a known alias, a remembered answer, real emails already stored for
   that employer, then one search for the employer's official site.
2. **Company email format** learned from real addresses at that domain: stored
   leads and ``global_people`` first, then the company's own pages (home,
   contact, team, imprint / Impressum, mentions légales), then a search for
   ``"@domain"``. Learned formats are saved per domain and reused.
3. **Verify** with MX + SMTP ``RCPT TO`` (nothing is sent), after a catch-all
   probe with a random address.

Labels:

* ``verified``: the mail server accepted the address and is not catch-all.
* ``likely``: the format is known but the server is catch-all or cannot be
  checked (for example outbound port 25 is blocked where this runs).
* nothing is returned when the server rejects every candidate.

No paid API, no keys.
"""

from __future__ import annotations

import html
import logging
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Protocol

from backend.services.EmailModule import smtp_check
from backend.services.EmailModule.extract import is_plausible_email
from backend.services.EmailModule.patterns import (
    COMMON_PATTERNS,
    candidates_for_name,
    detect_pattern,
    match_name,
    normalize_part,
)
from backend.services.EmailModule.types import (
    Confidence,
    EmailResult,
    EmailStatus,
    Evidence,
    PersonInput,
    Verification,
    VerifyStatus,
    utc_now,
)

logger = logging.getLogger(__name__)

VERIFIED = "verified"
LIKELY = "likely"
#: The person's own address was printed on a page we read while learning the format.
FOUND = "found"
#: Lowest confidence: the domain takes mail but its format is unknown and the
#: server could not be asked, so the most common format was used. Stored with
#: its pattern and source so a verifier can recheck every guessed row later.
GUESSED = "guessed"

#: Results stored on the lead so the UI/export can tell them from found emails.
SOURCE_VERIFIED = "pattern_smtp"
SOURCE_LIKELY = "pattern"
SOURCE_FOUND = "company_website"
SOURCE_GUESSED = "pattern_guess"

PATTERN_TTL_DAYS = 120
COMPANY_DOMAIN_TTL_DAYS = 60
COMPANY_MISS_TTL_DAYS = 14
CATCH_ALL_TTL_DAYS = 30
MAX_SITE_PAGES = int(os.getenv("MARK_PATTERN_SITE_PAGES", "4"))

FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.de", "hotmail.fr",
    "hotmail.co.uk", "live.com", "live.de", "live.fr", "msn.com", "yahoo.com", "yahoo.de",
    "yahoo.fr", "yahoo.co.uk", "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com",
    "gmx.de", "gmx.net", "gmx.at", "gmx.ch", "gmx.com", "web.de", "t-online.de", "freenet.de",
    "posteo.de", "mailbox.org", "protonmail.com", "proton.me", "pm.me", "orange.fr", "wanadoo.fr",
    "free.fr", "sfr.fr", "laposte.net", "neuf.fr", "libero.it", "virgilio.it", "tiscali.it",
    "alice.it", "btinternet.com", "sky.com", "virginmedia.com", "bluewin.ch", "hispeed.ch",
    "telenet.be", "skynet.be", "ziggo.nl", "kpnmail.nl", "planet.nl", "home.nl", "online.no",
    "telia.com", "seznam.cz", "wp.pl", "o2.pl", "onet.pl", "interia.pl", "mail.ru", "yandex.ru",
    "yandex.com", "zoho.com", "gmx.fr", "aim.com", "rocketmail.com", "outlook.de", "outlook.fr",
    "hey.com", "fastmail.com", "tutanota.com", "arcor.de", "email.de", "kabelmail.de",
}

#: Hosts that come up for "<company> official website" but are never the employer.
_NOT_COMPANY_HOSTS = (
    "linkedin.com", "xing.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "youtube.com", "tiktok.com", "wikipedia.org", "wikidata.org", "crunchbase.com",
    "glassdoor.com", "glassdoor.de", "indeed.com", "indeed.de", "stepstone.de", "kununu.com",
    "northdata.de", "northdata.com", "zoominfo.com", "bloomberg.com", "reddit.com", "yelp.com",
    "pagesjaunes.fr", "societe.com", "pappers.fr", "infogreffe.fr", "verif.com", "manageo.fr",
    "dnb.com", "companieshouse.gov.uk", "find-and-update.company-information.service.gov.uk",
    "endole.co.uk", "opencorporates.com", "apollo.io", "rocketreach.co", "lusha.com",
    "signalhire.com", "contactout.com", "trustpilot.com", "google.com", "bing.com", "yandex.ru",
    "yandex.com", "yahoo.com", "amazon.com", "apple.com", "medium.com", "substack.com",
    "wix.com", "wixsite.com", "squarespace.com", "wordpress.com", "blogspot.com", "jimdo.com",
    "gelbeseiten.de", "dasoertliche.de", "11880.com", "cylex.de", "firmenwissen.de",
    "malt.fr", "malt.com", "upwork.com", "fiverr.com", "coachfinder.de", "icf.org",
    "coachfederation.org", "emccglobal.org", "doctolib.fr", "jameda.de", "theorg.com",
    "rocketreach.com", "cbinsights.com", "pitchbook.com", "owler.com", "leadiq.com",
    "kompass.com", "europages.com", "wlw.de", "local.ch", "search.ch", "moneyhouse.ch",
    "firmania.de", "unternehmensregister.de", "handelsregister.de", "bundesanzeiger.de",
)

#: Company "names" that are not employers (self-employed coaches and the like).
_NOT_EMPLOYER = re.compile(
    r"(?i)^(self[- ]?employed|freelanc\w*|independent|ind[ée]pendante?|selbst(st)?[äa]ndig\w*|"
    r"freiberuflich\w*|auto[- ]?entrepreneur\w*|entrepreneur\w*|consultant\w*|coach\w*|"
    r"formateur|formatrice|trainer\w*|berater\w*|beraterin|retired|en recherche.*|"
    r"open to work|looking for.*|student|[ée]tudiante?|own business|private practice|"
    r"praxis|cabinet|confidential|stealth.*|various|diverse|n/?a|none|-)$"
)

_COMPANY_STOPWORDS = {
    "gmbh", "mbh", "ag", "kg", "ug", "co", "ohg", "gbr", "ev", "sa", "sas", "sasu", "sarl", "eurl",
    "sl", "srl", "spa", "bv", "nv", "ab", "as", "aps", "oy", "ltd", "limited", "llc", "inc", "plc",
    "corp", "corporation", "company", "group", "groupe", "gruppe", "holding", "the", "and", "und",
    "et", "of", "de", "der", "die", "das", "la", "le", "les", "du", "des", "for", "fur", "fuer",
    "international", "intl", "global", "services", "service", "solutions", "consulting",
    "coaching", "beratung", "conseil", "partners", "partner", "associates", "team", "deutschland",
    "germany", "france", "europe", "uk", "gruppe", "institut", "institute",
}

_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu", "or", "ne", "gv"}

_SITE_PATHS = (
    "", "impressum", "kontakt", "contact", "imprint", "team", "mentions-legales",
    "about", "ueber-uns", "contact-us", "equipe", "about-us", "legal-notice",
)


# ----------------------------------------------------------------------- helpers


def company_key(company: str) -> str:
    try:
        from backend.services.identity import normalize_company

        key = normalize_company(company or "")
    except Exception:
        key = ""
    return (key or re.sub(r"\s+", " ", (company or "").strip().lower()))[:255]


def clean_domain(value: str) -> str:
    host = (value or "").strip().lower()
    host = re.sub(r"^[a-z]+://", "", host)
    host = host.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0]
    host = host.removeprefix("www.").strip(".")
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host or ""):
        return ""
    return host


def is_free_domain(domain: str) -> bool:
    host = clean_domain(domain)
    return not host or host in FREE_MAIL_DOMAINS


def _blocked_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in _NOT_COMPANY_HOSTS)


#: Words that, on their own, describe a field rather than name an employer. A
#: "company" made only of these ("Career", "Life and Leadership", "Finance &
#: Fintech") is snippet noise and would match random domains.
_GENERIC_WORDS = {
    "career", "careers", "karriere", "carriere", "life", "leadership", "business", "services",
    "service", "education", "innovation", "finance", "fintech", "training", "supervision",
    "coaching", "consulting", "management", "marketing", "sales", "hr", "people", "change",
    "transformation", "wellbeing", "health", "mindset", "development", "strategy", "growth",
    "communication", "communications", "mentoring", "therapy", "psychology", "personal",
    "professional", "executive", "leadership", "team", "teams", "organisation", "organization",
    "organizational", "organisational", "learning", "talent", "culture", "performance", "success",
    "work", "worklife", "balance", "mindfulness", "wellness", "systemic", "systemisches",
    "beratung", "entwicklung", "fuhrung", "fuehrung", "personalentwicklung", "unternehmensberatung",
    "conseil", "formation", "accompagnement", "developpement", "bien", "etre", "vie", "carriere",
    "sport", "sports", "media", "digital", "tech", "technology", "art", "arts", "design",
    "research", "science", "sciences", "engineering", "industry", "industrie", "energy", "retail",
    "hospitality", "tourism", "real", "estate", "insurance", "banking", "legal", "law", "medical",
    "healthcare", "pharma", "nonprofit", "ngo", "public", "sector", "government", "network",
    "networks", "community", "academy", "school", "projects", "project", "solutions", "europe",
    "romania", "romania", "france", "germany", "deutschland", "italia", "italy", "spain", "espana",
    "netherlands", "nederland", "belgium", "belgique", "suisse", "schweiz", "switzerland", "austria",
    "osterreich", "oesterreich", "denmark", "danmark", "sweden", "sverige", "norway", "norge",
    "finland", "suomi", "poland", "polska", "portugal", "ireland", "uk", "london", "paris", "berlin",
    "munich", "munchen", "muenchen", "hamburg", "lyon", "global", "international", "world", "online",
    "remote", "freelance", "independent", "self", "employed", "private", "practice", "coach", "coaches",
    "trainer", "consultant", "consultants", "advisor", "advisory", "expert", "experts", "speaker",
    "author", "founder", "owner", "partner", "member", "board", "volunteer", "student", "teacher",
    "counselling", "counseling", "counselor", "counsellor", "numerologie", "numerology",
    "karriereberater", "karriereberatung", "berufsberatung", "personnel", "astrologie", "hypnose",
    "sophrologie", "naturopathie", "yoga", "reiki", "bilan", "competences", "orientation",
    "facilitatrice", "facilitateur", "formatrice", "formateur", "coachin",
    "ohio", "texas", "california", "florida", "york", "illinois", "michigan", "virginia",
    "mentor", "mentors", "facilitator", "moderator", "mediator", "mediation", "therapist", "healer",
}


def usable_employer(company: str) -> bool:
    from backend.services.CompanyModule.finder import is_usable_company

    name = (company or "").strip()
    if not name or _NOT_EMPLOYER.match(name):
        return False
    tokens = company_tokens(name)
    if not tokens or all(t in _GENERIC_WORDS for t in tokens):
        return False
    return is_usable_company(name)


def registrable_label(domain: str) -> str:
    parts = clean_domain(domain).split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL:
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else (parts[0] if parts else "")


def registrable_domain(domain: str) -> str:
    """``app.smartguide.app`` -> ``smartguide.app``; ``mail.uworx.co.uk`` -> ``uworx.co.uk``."""
    parts = clean_domain(domain).split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else ""


def company_tokens(company: str) -> list[str]:
    words = re.findall(r"[^\W_]+", company or "", flags=re.UNICODE)
    out = []
    for word in words:
        norm = normalize_part(word)
        if norm and norm not in _COMPANY_STOPWORDS:
            out.append(norm)
    return out


def domain_matches_company(domain: str, company: str) -> bool:
    """True when the domain plausibly belongs to the employer name."""
    label = re.sub(r"[^a-z0-9]", "", registrable_label(domain))
    if len(label) < 2:
        return False
    tokens = company_tokens(company)
    if not tokens:
        return False
    joined = "".join(tokens)
    if label == joined or (len(label) >= 4 and (label in joined or joined in label)):
        return True
    if any(len(t) >= 4 and t in label for t in tokens):
        return True
    if len(tokens[0]) >= 2 and label == tokens[0]:
        return True
    initials = "".join(t[0] for t in tokens)
    if len(initials) >= 2 and (label == initials or label.startswith(initials) and len(label) <= len(initials) + 3):
        return True
    if len(tokens) == 1 and len(tokens[0]) >= 3 and label.startswith(tokens[0]):
        return True
    return False


_UP = "A-ZÀ-ÖØ-ÞŁ"
_LO = "a-zà-öø-ÿłß'’"
_CAP_WORD = re.compile(rf"\b(?:von|van|de|der|den|du|la|le|di|da|ten|zu|[{_UP}][{_LO}]+(?:-[{_UP}]?[{_LO}]+)*)\b")


def _name_candidates(window: str) -> list[str]:
    """Consecutive capitalized words (2-3 long) in a text window, nearest last."""
    words = [m.group(0) for m in _CAP_WORD.finditer(window) if m.group(0).lower() not in _NOT_NAME_WORDS]
    out: list[str] = []
    for size in (2, 3):
        for i in range(len(words) - size, -1, -1):
            out.append(" ".join(words[i : i + size]))
    return out


_NOT_NAME_WORDS = {
    "mail", "email", "e-mail", "kontakt", "contact", "telefon", "tel", "fax", "phone", "mobil",
    "mobile", "geschäftsführer", "geschäftsführerin", "inhaber", "inhaberin", "vertreten", "durch",
    "impressum", "imprint", "adresse", "address", "directeur", "directrice", "président",
    "présidente", "gérant", "gérante", "responsable", "publication", "ceo", "founder", "gründer",
    "gründerin", "ansprechpartner", "ansprechpartnerin", "team", "managing", "director", "web",
    "website", "internet", "www", "herr", "frau", "dr", "prof", "mme", "monsieur", "madame",
}


_OBFUSCATED_AT = re.compile(r"\s*(?:\[|\(|\{)\s*(?:at|ät|@)\s*(?:\]|\)|\})\s*|\s+(?:at|ät)\s+(?=[a-z0-9-]+\s*(?:\[|\(|\{)?\s*(?:dot|punkt|point|\.)\s*)", re.I)
_OBFUSCATED_DOT = re.compile(r"\s*(?:\[|\(|\{)\s*(?:dot|punkt|point)\s*(?:\]|\)|\})\s*", re.I)


def page_text(raw: str) -> str:
    """Visible text with mailto targets and ``name [at] firma [dot] de`` folded in."""
    text = raw or ""
    text = re.sub(r"(?i)href=[\"']mailto:([^\"'?]+)[^\"']*[\"']", lambda m: f"> {m.group(1)} <", text)
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = _OBFUSCATED_AT.sub("@", text)
    text = _OBFUSCATED_DOT.sub(".", text)
    return re.sub(r"\s+", " ", text)


def examples_from_text(text: str, domain: str) -> tuple[list[tuple[str, str]], list[str]]:
    """(name, email) pairs at ``domain`` with a matching name nearby, plus all addresses."""
    if not text or not domain:
        return [], []
    pattern = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)*" + re.escape(domain) + r"\b", re.I)
    pairs: list[tuple[str, str]] = []
    emails: list[str] = []
    for match in pattern.finditer(text):
        email = match.group(0).strip(".").lower()
        if email.split("@", 1)[1] != domain or not is_plausible_email(email):
            continue
        if email not in emails:
            emails.append(email)
        window = text[max(0, match.start() - 220) : match.end() + 80]
        for cand in _name_candidates(window):
            if match_name(email, cand):
                pairs.append((cand, email))
                break
    return pairs, emails


_ROLE_WORDS = {
    "info", "contact", "kontakt", "office", "hello", "hallo", "bonjour", "team", "sales", "support",
    "service", "press", "presse", "media", "jobs", "career", "careers", "karriere", "hr", "admin",
    "billing", "invoice", "rechnung", "accounting", "buchhaltung", "marketing", "events", "post",
    "mail", "webmaster", "privacy", "datenschutz", "legal", "compliance", "investor", "investors",
    "ir", "news", "newsletter", "noreply", "no", "reply", "help", "booking", "reservation",
    "bewerbung", "recrutement", "accueil", "direction", "secretariat", "sekretariat", "zentrale",
}


def pattern_from_shapes(emails: list[str]) -> tuple[str | None, int]:
    """Format from unnamed addresses when at least two agree on a two-word shape.

    ``philippe.balducchi@`` and ``julie.kitcher@`` -> ``first.last``. Single-word
    locals are ambiguous (``first`` vs ``flast``) and never count.
    """
    shapes: Counter[str] = Counter()
    for email in emails:
        local = (email or "").split("@", 1)[0].lower()
        for sep, fmt in ((".", "first.last"), ("_", "first_last"), ("-", "first-last")):
            parts = local.split(sep)
            if (
                len(parts) == 2
                and all(re.fullmatch(r"[a-z]{2,}", p) for p in parts)
                and not any(p in _ROLE_WORDS for p in parts)
            ):
                shapes[fmt] += 1
                break
    if not shapes:
        return None, 0
    fmt, count = shapes.most_common(1)[0]
    if count >= 2 and count == sum(shapes.values()):
        return fmt, count
    return None, 0


# ------------------------------------------------------------------------- store


class FallbackStore(Protocol):
    def get_company_domain(self, key: str) -> tuple[str, datetime] | None: ...
    def save_company_domain(self, key: str, company: str, domain: str, source: str) -> None: ...
    def known_company_emails(self, company: str) -> list[str]: ...
    def domain_examples(self, domain: str) -> list[tuple[str, str]]: ...
    def get_pattern(self, domain: str) -> dict[str, Any] | None: ...
    def save_pattern(self, domain: str, **fields: Any) -> None: ...


class MemoryFallbackStore:
    """In-process store for tests and offline runs."""

    def __init__(self, people: list[tuple[str, str, str]] | None = None) -> None:
        # people: (name, company, email) already known (found, not inferred)
        self.people = list(people or [])
        self.company_domains: dict[str, tuple[str, datetime, str]] = {}
        self.patterns: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def get_company_domain(self, key: str):
        hit = self.company_domains.get(key)
        return (hit[0], hit[1]) if hit else None

    def save_company_domain(self, key: str, company: str, domain: str, source: str) -> None:
        with self.lock:
            self.company_domains[key] = (domain, datetime.utcnow(), source)

    def known_company_emails(self, company: str) -> list[str]:
        key = company_key(company)
        return [e for _n, c, e in self.people if e and company_key(c) == key]

    def domain_examples(self, domain: str) -> list[tuple[str, str]]:
        return [(n, e) for n, _c, e in self.people if e and e.lower().endswith("@" + domain)]

    def get_pattern(self, domain: str):
        row = self.patterns.get(domain)
        return dict(row) if row else None

    def save_pattern(self, domain: str, **fields: Any) -> None:
        with self.lock:
            row = self.patterns.setdefault(domain, {"domain": domain})
            row.update({k: v for k, v in fields.items() if v is not None or k == "catch_all"})
            row["last_observed_at"] = datetime.utcnow()


_NOT_REAL = {EmailStatus.INFERRED.value, EmailStatus.INVALID.value, EmailStatus.NOT_FOUND.value}


class SqlFallbackStore:
    """Reads leads + ``global_people``; writes ``domain_email_patterns`` and
    ``company_email_domains``. One short session per call so worker threads
    never share a session."""

    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        if session_factory is None:
            from backend.database import SessionLocal

            session_factory = SessionLocal
        self.session_factory = session_factory

    def _run(self, fn, default=None):
        db = self.session_factory()
        try:
            return fn(db)
        except Exception:
            logger.debug("pattern fallback store call failed", exc_info=True)
            try:
                db.rollback()
            except Exception:
                pass
            return default
        finally:
            db.close()

    def get_company_domain(self, key: str):
        from backend.models import CompanyEmailDomain

        def fn(db):
            row = db.query(CompanyEmailDomain).filter(CompanyEmailDomain.company_key == key).first()
            return (row.domain or "", row.checked_at or datetime.utcnow()) if row else None

        return self._run(fn)

    def save_company_domain(self, key: str, company: str, domain: str, source: str) -> None:
        from backend.models import CompanyEmailDomain

        def fn(db):
            row = db.query(CompanyEmailDomain).filter(CompanyEmailDomain.company_key == key).first()
            if row is None:
                row = CompanyEmailDomain(company_key=key)
                db.add(row)
            row.company_name = (company or "")[:255]
            row.domain = domain or ""
            row.source = source[:32]
            row.checked_at = datetime.utcnow()
            db.commit()

        self._run(fn)

    def known_company_emails(self, company: str) -> list[str]:
        from backend.models import GlobalPerson, LeadRecord

        key = company_key(company)
        raw = (company or "").strip()

        def fn(db):
            out: list[str] = []
            rows = (
                db.query(LeadRecord.email, LeadRecord.email_status)
                .filter(LeadRecord.company_name == raw, LeadRecord.email.isnot(None))
                .limit(50)
                .all()
            )
            out += [e for e, s in rows if e and (s or "") not in _NOT_REAL]
            rows = (
                db.query(GlobalPerson.email, GlobalPerson.email_status)
                .filter(GlobalPerson.company_name_normalized == key, GlobalPerson.email.isnot(None))
                .limit(50)
                .all()
            )
            out += [e for e, s in rows if e and (s or "") not in _NOT_REAL]
            return out

        return self._run(fn, default=[]) or []

    def domain_examples(self, domain: str) -> list[tuple[str, str]]:
        from backend.models import GlobalPerson, LeadRecord

        suffix = "%@" + domain

        def fn(db):
            out: list[tuple[str, str]] = []
            rows = (
                db.query(LeadRecord.name, LeadRecord.email, LeadRecord.email_status)
                .filter(LeadRecord.email.ilike(suffix))
                .limit(40)
                .all()
            )
            out += [(n, e) for n, e, s in rows if n and e and (s or "") not in _NOT_REAL]
            rows = (
                db.query(GlobalPerson.full_name, GlobalPerson.email, GlobalPerson.email_status)
                .filter(GlobalPerson.email.ilike(suffix))
                .limit(40)
                .all()
            )
            out += [(n, e) for n, e, s in rows if n and e and (s or "") not in _NOT_REAL]
            return out

        return self._run(fn, default=[]) or []

    def get_pattern(self, domain: str):
        from backend.models import DomainEmailPattern

        def fn(db):
            row = db.query(DomainEmailPattern).filter(DomainEmailPattern.domain == domain).first()
            if not row:
                return None
            return {
                "domain": row.domain,
                "pattern": row.pattern,
                "confidence": row.confidence,
                "sample_count": row.sample_count,
                "supporting_emails": list(row.supporting_emails or []),
                "last_observed_at": row.last_observed_at,
                "source": row.source,
                "mx_host": row.mx_host,
                "catch_all": row.catch_all,
                "smtp_status": row.smtp_status,
                "smtp_checked_at": row.smtp_checked_at,
            }

        return self._run(fn)

    def save_pattern(self, domain: str, **fields: Any) -> None:
        from backend.models import DomainEmailPattern

        def fn(db):
            row = db.query(DomainEmailPattern).filter(DomainEmailPattern.domain == domain).first()
            if row is None:
                row = DomainEmailPattern(domain=domain, pattern=fields.get("pattern") or "", sample_count=0)
                db.add(row)
            for key, value in fields.items():
                if not hasattr(row, key):
                    continue
                if value is None and key != "catch_all":
                    continue
                setattr(row, key, value)
            if row.pattern is None:
                row.pattern = ""
            row.last_observed_at = datetime.utcnow()
            db.commit()

        self._run(fn)


# ----------------------------------------------------------------------- outcome


@dataclass
class FallbackOutcome:
    email: str | None = None
    label: str | None = None  # verified | likely | None
    domain: str = ""
    domain_source: str = ""
    pattern: str = ""
    pattern_source: str = ""
    pattern_samples: int = 0
    pattern_confidence: float = 0.0
    smtp: str = ""  # accepted | rejected | catch_all | unclear | unavailable | no_mx | skipped
    mx_host: str = ""
    source_url: str = ""
    #: Addresses at the domain seen on its pages / in search while learning.
    addresses_seen: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    elapsed: float = 0.0

    def to_email_result(self) -> EmailResult:
        result = EmailResult(domain=self.domain, discovered_at=utc_now())
        if not self.email:
            result.status = EmailStatus.NOT_FOUND.value
            result.notes = "pattern fallback: " + "; ".join(self.notes)
            return result
        now = utc_now()
        result.email = self.email
        result.pattern = self.pattern
        result.pattern_confidence = self.pattern_confidence or None
        evidence = [
            Evidence(
                type="PATTERN",
                observed_at=now,
                detail=(
                    f"{self.pattern or 'common format'} from {self.pattern_source or 'mail server'}"
                    f" (samples={self.pattern_samples}); domain from {self.domain_source}"
                ),
            )
        ]
        if self.label == FOUND:
            result.status = EmailStatus.FOUND.value
            result.confidence = Confidence.HIGH.value
            result.source = SOURCE_FOUND
            result.source_url = self.source_url
            result.pattern = ""
            result.evidence = [
                Evidence(type="PUBLIC_WEB", url=self.source_url, observed_at=now,
                         detail="address printed on a page read by the pattern step")
            ]
            result.notes = "pattern fallback: found on page"
            return result
        if self.label == GUESSED:
            result.status = EmailStatus.INFERRED.value
            result.confidence = Confidence.LOW.value
            result.source = SOURCE_GUESSED
            result.verification = Verification(
                status=VerifyStatus.UNKNOWN.value,
                checked_at=now,
                provider="smtp",
                mx=self.mx_host or "ok",
                detail="guessed: company format unknown; "
                + {
                    "unavailable": "mailbox check could not run here (outbound port 25 blocked)",
                    "catch_all": "domain accepts every address (catch-all)",
                    "unclear": "mail server gave no clear answer",
                }.get(self.smtp, self.smtp or "not checked"),
            )
            result.last_verified_at = now
            result.evidence = [
                Evidence(
                    type="PATTERN_GUESS",
                    observed_at=now,
                    detail=f"{self.pattern} guessed ({'; '.join(self.notes) or 'no format evidence'}); "
                    f"domain from {self.domain_source}; recheck when a verifier is available",
                )
            ]
            result.notes = "pattern fallback: guessed; " + "; ".join(self.notes)
            return result
        if self.label == VERIFIED:
            result.status = EmailStatus.VERIFIED.value
            result.confidence = Confidence.HIGH.value
            result.source = SOURCE_VERIFIED
            verification = Verification(
                status=VerifyStatus.VALID.value,
                checked_at=now,
                provider="smtp",
                mx=self.mx_host or "ok",
                detail="RCPT TO accepted; domain rejects unknown mailboxes",
            )
            evidence.append(Evidence(type="SMTP", observed_at=now, provider="smtp", detail=verification.detail))
        else:
            result.status = EmailStatus.INFERRED.value
            result.confidence = (
                Confidence.MEDIUM.value
                if self.pattern_samples >= 2 and self.pattern_source != "address shape"
                else Confidence.LOW.value
            )
            result.source = SOURCE_LIKELY
            vstatus = VerifyStatus.ACCEPT_ALL.value if self.smtp == "catch_all" else VerifyStatus.UNKNOWN.value
            detail = {
                "catch_all": "domain accepts every address (catch-all)",
                "unavailable": "mailbox check could not run here (outbound port 25 blocked)",
                "unclear": "mail server gave no clear answer",
            }.get(self.smtp, self.smtp or "not checked")
            verification = Verification(
                status=vstatus, checked_at=now, provider="smtp", mx=self.mx_host or "ok", detail=detail
            )
        result.verification = verification
        result.last_verified_at = now
        result.evidence = evidence
        result.notes = f"pattern fallback: {self.label}; " + "; ".join(self.notes)
        return result


# ------------------------------------------------------------------------ finder


def _fresh(when: Any, days: int) -> bool:
    if not isinstance(when, datetime):
        return False
    return datetime.utcnow() - when < timedelta(days=days)


def guess_format(person_name: str, domain: str) -> tuple[str, str]:
    """(format, reason) to use when nothing about the company's format is known.

    ``first`` only when the domain itself carries the person's name (a strong
    sign of a one-person practice, e.g. ``pia-coaching.dk`` for Pia Thurøe);
    otherwise ``first.last``, the most common business format.
    """
    from backend.services.EmailModule.patterns import name_variants

    label = re.sub(r"[^a-z]", "", registrable_label(domain))
    variants = name_variants(person_name)
    if label and variants:
        firsts = {f.replace("-", "") for f, _m, _l in variants if len(f) >= 3}
        lasts = {l for _f, _m, l in variants if len(l) >= 4}
        if any(l in label for l in lasts) or any(label.startswith(f) or label.endswith(f) for f in firsts):
            return "first", "domain carries the person's name (one-person practice)"
    return "first.last", "most common business format"


SearchFn = Callable[[str, int], list[dict[str, Any]]]
FetchFn = Callable[[str], str]


#: A hung engine call must not hold an email worker for minutes. The pattern
#: step gives up on one search after this many seconds and moves on.
SEARCH_DEADLINE = float(os.getenv("MARK_PATTERN_SEARCH_DEADLINE", "40"))
_search_pool = None
_search_pool_lock = threading.Lock()


FETCH_DEADLINE = float(os.getenv("MARK_PATTERN_FETCH_DEADLINE", "20"))


def _with_deadline(fn: Callable[..., Any], deadline: float, default: Any, *args: Any, **kwargs: Any) -> Any:
    """Run ``fn`` but stop waiting after ``deadline`` seconds (the call is abandoned)."""
    from concurrent.futures import ThreadPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    global _search_pool
    with _search_pool_lock:
        if _search_pool is None:
            _search_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="pattern-net")
    future = _search_pool.submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=deadline)
    except FutureTimeout:
        logger.info("pattern fallback call over %.0fs, skipped: %s", deadline, getattr(fn, "__name__", fn))
        return default


def _default_search(query: str, max_results: int) -> list[dict[str, Any]]:
    from backend.services.ddg import ddg_text

    return _with_deadline(ddg_text, SEARCH_DEADLINE, [], query, max_results=max_results)


def _default_fetch(url: str) -> str:
    from backend.services.EmailModule.robots import fetch_public_page

    return fetch_public_page(url)


class PatternFallback:
    def __init__(
        self,
        store: FallbackStore | None = None,
        *,
        search: SearchFn | None = None,
        fetch: FetchFn | None = None,
        mx_lookup: Callable[[str], list[str]] | None = None,
        smtp_available: Callable[[], bool] | None = None,
        probe: Callable[[list[str], list[str]], smtp_check.ProbeResult] | None = None,
        check_domain: Callable[[str, list[str]], smtp_check.DomainCheck] | None = None,
    ) -> None:
        self.store = store or SqlFallbackStore()
        self.search = search or _default_search
        raw_fetch = fetch or _default_fetch
        self.fetch = lambda url: _with_deadline(raw_fetch, FETCH_DEADLINE, "", url)
        self.mx_lookup = mx_lookup or smtp_check.resolve_mx
        self.smtp_available = smtp_available or smtp_check.port25_available
        self.probe = probe or smtp_check.probe
        self.check_domain = check_domain or smtp_check.check_domain
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._learned: dict[str, tuple[float, dict[str, Any]]] = {}
        self._catch_all: dict[str, tuple[float, smtp_check.DomainCheck]] = {}

    def _lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = threading.Lock()
            return lock

    # ---------------------------------------------------------------- domain

    def resolve_domain(self, person: PersonInput) -> tuple[str, str]:
        for raw, source in ((person.company_domain, "lead"), (person.company_website, "lead website")):
            host = clean_domain(raw or "")
            if host and not is_free_domain(host) and not _blocked_host(host):
                return host, source
        company = (person.company_name or "").strip()
        if not usable_employer(company):
            return "", "no usable employer"
        from backend.services.EmailModule.domain import resolve_known_domain

        known = resolve_known_domain(company)
        if known:
            return known, "known employer"
        key = company_key(company)
        with self._lock("company:" + key):
            cached = self.store.get_company_domain(key)
            if cached:
                domain, when = cached
                if domain and _fresh(when, COMPANY_DOMAIN_TTL_DAYS):
                    return domain, "remembered"
                if not domain and _fresh(when, COMPANY_MISS_TTL_DAYS):
                    return "", "remembered miss"
            votes = Counter(
                e.rsplit("@", 1)[1].lower()
                for e in self.store.known_company_emails(company)
                if "@" in e
                and not is_free_domain(e.rsplit("@", 1)[1])
                and domain_matches_company(e.rsplit("@", 1)[1], company)
            )
            if votes:
                domain = votes.most_common(1)[0][0]
                self.store.save_company_domain(key, company, domain, "known emails")
                return domain, "known emails"
            domain = self._search_domain(company)
            self.store.save_company_domain(key, company, domain, "search" if domain else "miss")
            return domain, ("search" if domain else "not found")

    def _search_domain(self, company: str) -> str:
        from urllib.parse import urlparse

        for query in (f'"{company}" official website',):
            try:
                hits = self.search(query, 8) or []
            except Exception:
                hits = []
            for hit in hits:
                url = (hit.get("href") or hit.get("link") or hit.get("url") or "").strip()
                host = clean_domain(urlparse(url).netloc if "://" in url else url)
                if not host or _blocked_host(host) or is_free_domain(host):
                    continue
                if domain_matches_company(host, company):
                    return registrable_domain(host) or host
            if hits:
                break  # the engine answered; a second query rarely helps
        return ""

    # --------------------------------------------------------------- pattern

    def learn_pattern(self, domain: str) -> dict[str, Any]:
        """{"pattern","confidence","samples","source"}; pattern may be ""."""
        now = time.monotonic()
        hit = self._learned.get(domain)
        if hit and now - hit[0] < 3600:
            return hit[1]
        with self._lock("domain:" + domain):
            hit = self._learned.get(domain)
            if hit and time.monotonic() - hit[0] < 3600:
                return hit[1]
            info = self._learn_pattern_locked(domain)
            self._learned[domain] = (time.monotonic(), info)
            return info

    def _learn_pattern_locked(self, domain: str) -> dict[str, Any]:
        row = self.store.get_pattern(domain) or {}
        if row.get("pattern") and _fresh(row.get("last_observed_at"), PATTERN_TTL_DAYS):
            return {
                "pattern": row["pattern"],
                "confidence": float(row.get("confidence") or 0),
                "samples": int(row.get("sample_count") or 0),
                "source": row.get("source") or "saved",
                "row": row,
            }
        examples = list(self.store.domain_examples(domain))
        source = "known leads" if examples else ""
        seen: dict[str, str] = {}
        pattern, confidence, count = detect_pattern(examples)
        if not pattern:
            site_examples, site_emails = self._site_examples(domain)
            for email, url in site_emails.items():
                seen.setdefault(email, url)
            if site_examples:
                examples += site_examples
                source = "company website"
                pattern, confidence, count = detect_pattern(examples)
        if not pattern:
            search_examples, search_emails = self._search_examples(domain)
            for email, url in search_emails.items():
                seen.setdefault(email, url)
            if search_examples:
                examples += search_examples
                source = "web search"
                pattern, confidence, count = detect_pattern(examples)
        if not pattern:
            shaped, shape_count = pattern_from_shapes(list(seen))
            if shaped:
                pattern, confidence, count = shaped, 0.3, shape_count
                source = "address shape"
                examples += [("", e) for e in seen]
        if pattern:
            supporting = sorted({e.lower() for _n, e in examples})[:10]
            self.store.save_pattern(
                domain,
                pattern=pattern,
                confidence=confidence,
                sample_count=count,
                supporting_emails=supporting,
                source=source[:32],
            )
        return {
            "pattern": pattern or "",
            "confidence": confidence,
            "samples": count,
            "source": source,
            "row": row,
            "emails": seen,
        }

    def _site_examples(self, domain: str) -> tuple[list[tuple[str, str]], dict[str, str]]:
        pairs: list[tuple[str, str]] = []
        seen: dict[str, str] = {}
        fetched = 0
        for path in _SITE_PATHS:
            if fetched >= MAX_SITE_PAGES:
                break
            url = f"https://{domain}/{path}"
            try:
                raw = self.fetch(url)
            except Exception:
                raw = ""
            if not raw and path == "":
                try:
                    raw = self.fetch(f"https://www.{domain}/")
                except Exception:
                    raw = ""
                if not raw:
                    break  # site unreachable or robots says no: stop here
            fetched += 1
            if not raw:
                continue
            found, emails = examples_from_text(page_text(raw), domain)
            pairs += found
            for email in emails:
                seen.setdefault(email, url)
            if len({e for _n, e in pairs}) >= 2:
                break
        return pairs, seen

    def _search_examples(self, domain: str) -> tuple[list[tuple[str, str]], dict[str, str]]:
        pairs: list[tuple[str, str]] = []
        seen: dict[str, str] = {}
        try:
            hits = self.search(f'"@{domain}"', 10) or []
        except Exception:
            hits = []
        for hit in hits:
            blob = " ".join(
                str(hit.get(k) or "") for k in ("title", "body", "snippet")
            )
            found, emails = examples_from_text(page_text(blob), domain)
            pairs += found
            for email in emails:
                seen.setdefault(email, str(hit.get("href") or hit.get("link") or hit.get("url") or ""))
        return pairs, seen

    # ---------------------------------------------------------------- verify

    def _domain_check(self, domain: str, mx: list[str], row: dict[str, Any]) -> smtp_check.DomainCheck:
        if row.get("smtp_checked_at") and _fresh(row.get("smtp_checked_at"), CATCH_ALL_TTL_DAYS) and row.get("catch_all") is not None:
            return smtp_check.DomainCheck(mx, True, bool(row["catch_all"]), "saved")
        hit = self._catch_all.get(domain)
        if hit and time.monotonic() - hit[0] < 3600:
            return hit[1]
        with self._lock("smtp:" + domain):
            hit = self._catch_all.get(domain)
            if hit and time.monotonic() - hit[0] < 3600:
                return hit[1]
            check = self.check_domain(domain, mx)
            self._catch_all[domain] = (time.monotonic(), check)
            if check.reachable and check.catch_all is not None:
                self.store.save_pattern(
                    domain,
                    mx_host=(mx[0] if mx else None),
                    catch_all=check.catch_all,
                    smtp_status="catch_all" if check.catch_all else "rejects_unknown",
                    smtp_checked_at=datetime.utcnow(),
                )
            return check

    def _guess(self, person: PersonInput, domain: str, out: FallbackOutcome) -> None:
        _guess_into(person, domain, out)

    # ------------------------------------------------------------------ main

    def find(self, person: PersonInput) -> FallbackOutcome:
        started = time.monotonic()
        out = FallbackOutcome()
        try:
            self._find(person, out)
        except Exception as exc:  # never break the enrichment loop
            logger.warning("pattern fallback failed for lead %s", person.lead_id, exc_info=True)
            out.email, out.label = None, None
            out.notes.append(f"error {type(exc).__name__}")
        out.elapsed = round(time.monotonic() - started, 2)
        return out

    def _find(self, person: PersonInput, out: FallbackOutcome) -> None:
        if not (person.name or "").strip():
            out.notes.append("no name")
            return
        domain, dsource = self.resolve_domain(person)
        out.domain, out.domain_source = domain, dsource
        if not domain:
            out.notes.append(f"no company domain ({dsource})")
            return
        mx = self.mx_lookup(domain)
        if not mx:
            out.smtp = "no_mx"
            out.notes.append("domain has no mail server")
            return
        out.mx_host = mx[0]
        info = self.learn_pattern(domain)
        pattern = info.get("pattern") or ""
        out.pattern, out.pattern_source = pattern, info.get("source") or ""
        out.pattern_samples = int(info.get("samples") or 0)
        out.pattern_confidence = float(info.get("confidence") or 0)
        row = info.get("row") or {}
        out.addresses_seen = sorted(info.get("emails") or {})[:10]

        for email, url in (info.get("emails") or {}).items():
            if match_name(email, person.name):
                out.email, out.label, out.smtp = email, FOUND, "skipped"
                out.source_url = url
                out.notes.append("address published on " + ("the company website" if domain in url else "the web"))
                return

        primary = candidates_for_name(person.name, domain, pattern, limit=3) if pattern else []
        if pattern and not primary:
            out.notes.append(f"format {pattern} needs a part of the name we do not have")

        if not self.smtp_available():
            out.smtp = "unavailable"
            if primary:
                out.email, out.label = primary[0], LIKELY
            else:
                self._guess(person, domain, out)
            return

        check = self._domain_check(domain, mx, row)
        if check.catch_all is True:
            out.smtp = "catch_all"
            if primary:
                out.email, out.label = primary[0], LIKELY
            else:
                self._guess(person, domain, out)
            return
        if check.catch_all is None:
            out.smtp = "unclear"
            out.notes.append(check.detail)
            if primary:
                out.email, out.label = primary[0], LIKELY
            else:
                self._guess(person, domain, out)
            return

        # Server rejects unknown mailboxes: ask it about our candidates.
        tries: list[tuple[str, str]] = [(pattern, e) for e in primary]
        for fmt in COMMON_PATTERNS:
            if fmt == pattern:
                continue
            for email in candidates_for_name(person.name, domain, fmt, limit=1):
                if all(email != e for _f, e in tries):
                    tries.append((fmt, email))
        tries = tries[: smtp_check.MAX_RCPT_PER_SESSION]
        res = self.probe(mx, [e for _f, e in tries])
        if not res.connected:
            out.smtp = "unclear"
            out.notes.append(res.error or "could not connect")
            if primary:
                out.email, out.label = primary[0], LIKELY
            else:
                self._guess(person, domain, out)
            return
        accepted = [(f, e) for f, e in tries if res.verdict(e) == smtp_check.ACCEPT]
        if accepted:
            fmt, email = accepted[0]
            out.email, out.label, out.smtp = email, VERIFIED, "accepted"
            learned = match_name(email, person.name) or fmt
            if learned != pattern:
                out.notes.append(f"server confirmed format {learned}")
                out.pattern, out.pattern_source = learned, "mail server"
                samples = 1 if not pattern else max(1, out.pattern_samples)
                self.store.save_pattern(
                    domain, pattern=learned, confidence=0.6, sample_count=samples, source="mail server"
                )
                self._learned.pop(domain, None)
            return
        unclear = [e for _f, e in tries if res.verdict(e) == smtp_check.UNKNOWN]
        if unclear and primary and primary[0] in unclear:
            out.smtp = "unclear"
            out.email, out.label = primary[0], LIKELY
            return
        if unclear and not primary and len(unclear) == len(tries):
            out.smtp = "unclear"
            self._guess(person, domain, out)
            return
        out.smtp = "rejected"
        out.notes.append(f"server rejected {len(tries)} candidate(s)")


def _guess_into(person: PersonInput, domain: str, out: FallbackOutcome) -> None:
    fmt, reason = guess_format(person.name, domain)
    emails = candidates_for_name(person.name, domain, fmt, limit=1)
    if not emails and fmt != "first":
        fmt, reason = "first", "only a first name is known"
        emails = candidates_for_name(person.name, domain, fmt, limit=1)
    if not emails:
        out.notes.append("format unknown and the name is too short to guess")
        return
    out.email, out.label = emails[0], GUESSED
    out.pattern, out.pattern_source, out.pattern_samples, out.pattern_confidence = fmt, "guess", 0, 0.1
    out.notes.append(reason)


# ----------------------------------------------------------------- module entry


_default: PatternFallback | None = None
_default_lock = threading.Lock()


def fallback_enabled() -> bool:
    if os.environ.get("MARK_EMAIL_PATTERN_FALLBACK", "1").lower() in {"0", "false", "no", "off"}:
        return False
    return not smtp_check.network_disabled()


def default_fallback() -> PatternFallback:
    global _default
    with _default_lock:
        if _default is None:
            _default = PatternFallback()
        return _default


def find_pattern_email(person: PersonInput) -> FallbackOutcome:
    return default_fallback().find(person)
