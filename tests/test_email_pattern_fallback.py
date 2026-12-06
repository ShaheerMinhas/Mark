"""Email pattern fallback: domain -> format -> mail-server check. No network."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.models import (
    CompanyEmailDomain,
    DomainEmailPattern,
    EnrichmentStatus,
    LeadRecord,
    SearchJob,
    SearchJobStatus,
)
from backend.services.EmailModule import smtp_check
from backend.services.EmailModule.pattern_fallback import (
    GUESSED,
    LIKELY,
    VERIFIED,
    FallbackOutcome,
    MemoryFallbackStore,
    PatternFallback,
    SqlFallbackStore,
    domain_matches_company,
    examples_from_text,
    page_text,
    usable_employer,
)
from backend.services.EmailModule.patterns import (
    candidates_for_name,
    detect_pattern,
    match_name,
    split_full_name,
)
from backend.services.EmailModule.types import EmailStatus, PersonInput


# --------------------------------------------------------------- names/formats


def test_first_middle_last_is_learned_from_owner_example():
    assert split_full_name("Muhammad Shaheer Minhas") == ("muhammad", "shaheer", "minhas")
    assert match_name("Muhammad.shaheer.minhas@uworx.co.uk", "Muhammad Shaheer Minhas") == "first.middle.last"
    assert candidates_for_name("Ali Raza Khan", "uworx.co.uk", "first.middle.last")[0] == "ali.raza.khan@uworx.co.uk"


@pytest.mark.parametrize(
    "email,name,expected",
    [
        ("juergen.mueller@x.de", "Jürgen Müller", "first.last"),
        ("jurgen.muller@x.de", "Jürgen Müller", "first.last"),
        ("jmueller@x.de", "Dr. Jürgen Müller, MBA", "flast"),
        ("j.mueller@x.de", "Jürgen Müller", "f.last"),
        ("francois@x.fr", "François Lefèvre", "first"),
        ("lefevre.francois@x.fr", "François Lefèvre", "last.first"),
        ("anna_lind@x.se", "Anna Lind", "first_last"),
        ("annalind@x.se", "Anna Lind", "firstlast"),
        ("annal@x.se", "Anna Lind", "firstl"),
        ("pia.thuroee@x.dk", "Pia Thurøe", "first.last"),
        ("pia.thuroe@x.dk", "Pia Thurøe", "first.last"),
        ("anne.elissalde@x.fr", "Anne Gonzales-Elissalde", "first.last"),
        ("s.vanderberg@x.nl", "Sanne van der Berg", "f.last"),
    ],
)
def test_formats_and_transliteration(email, name, expected):
    assert match_name(email, name) == expected


def test_detect_pattern_majority_with_accents():
    examples = [
        ("Jürgen Müller", "juergen.mueller@acme.de"),
        ("Søren Kjær", "soeren.kjaer@acme.de"),
        ("Anna Lind", "anna.lind@acme.de"),
    ]
    pattern, confidence, count = detect_pattern(examples)
    assert pattern == "first.last" and count == 3 and confidence >= 0.8


# ---------------------------------------------------------------- page parsing


def test_impressum_obfuscated_addresses_are_read():
    raw = """<html><body><h2>Impressum</h2>
    <p>Geschäftsführer: Hans-Peter Schröder</p>
    <p>E-Mail: hans-peter.schroeder [at] beispiel-gmbh [dot] de</p>
    <p>Kontakt: <a href="mailto:info@beispiel-gmbh.de">Schreiben Sie uns</a></p>
    </body></html>"""
    pairs, emails = examples_from_text(page_text(raw), "beispiel-gmbh.de")
    assert "info@beispiel-gmbh.de" in emails
    assert ("Hans-Peter Schröder", "hans-peter.schroeder@beispiel-gmbh.de") in pairs


def test_domain_must_resemble_employer():
    assert domain_matches_company("uworx.co.uk", "UWorx")
    assert domain_matches_company("akkodis.com", "Akkodis")
    assert domain_matches_company("beispiel-gmbh.de", "Beispiel GmbH")
    assert domain_matches_company("hk.dk", "HK Handel Midt")
    assert not domain_matches_company("northdata.de", "Beispiel GmbH")
    assert not domain_matches_company("random-site.com", "Akkodis")


def test_self_employed_is_not_an_employer():
    for name in ("Self-employed", "Freelance", "Selbstständig", "Indépendant", "formatrice", "Coach"):
        assert not usable_employer(name), name
    assert usable_employer("Akkodis")


# ----------------------------------------------------------------- the finder


class _Probe:
    """Fake mail server: ``accept`` set of addresses, or everything when catch-all."""

    def __init__(self, accept=(), catch_all=False, connected=True):
        self.accept = {a.lower() for a in accept}
        self.catch_all = catch_all
        self.connected = connected
        self.calls: list[list[str]] = []

    def probe(self, mx, addresses):
        self.calls.append(list(addresses))
        res = smtp_check.ProbeResult(mx_host=mx[0], connected=self.connected)
        if self.connected:
            for a in addresses:
                ok = self.catch_all or a.lower() in self.accept
                res.codes[a.lower()] = 250 if ok else 550
        return res

    def check_domain(self, domain, mx):
        res = self.probe(mx, [f"{smtp_check.random_local()}@{domain}"])
        if not res.connected:
            return smtp_check.DomainCheck(mx, False, None, "down")
        return smtp_check.DomainCheck(mx, True, self.catch_all, "fake")


def _finder(store=None, *, probe=None, smtp=True, search=None, fetch=None, mx=("mx.example.net",)):
    probe = probe or _Probe()
    return PatternFallback(
        store or MemoryFallbackStore(),
        search=search or (lambda q, n: []),
        fetch=fetch or (lambda url: ""),
        mx_lookup=lambda d: list(mx),
        smtp_available=lambda: smtp,
        probe=probe.probe,
        check_domain=probe.check_domain,
    ), probe


def test_known_format_and_server_accepts_is_verified():
    store = MemoryFallbackStore(
        people=[("Sara Kim", "UWorx", "sara.kim@uworx.co.uk"), ("Omar Ali", "UWorx", "omar.ali@uworx.co.uk")]
    )
    finder, probe = _finder(store, probe=_Probe(accept={"anna.lind@uworx.co.uk"}))
    out = finder.find(PersonInput(name="Anna Lind", company_name="UWorx"))
    assert out.domain == "uworx.co.uk" and out.domain_source == "known emails"
    assert out.pattern == "first.last" and out.pattern_samples == 2
    assert (out.email, out.label, out.smtp) == ("anna.lind@uworx.co.uk", VERIFIED, "accepted")
    result = out.to_email_result()
    assert result.status == EmailStatus.VERIFIED.value and result.source == "pattern_smtp"
    assert result.confidence == "high"


def test_catch_all_domain_is_only_likely():
    store = MemoryFallbackStore(people=[("Sara Kim", "Acme", "skim@acme.io")])
    finder, _ = _finder(store, probe=_Probe(catch_all=True))
    out = finder.find(PersonInput(name="Anna Lind", company_name="Acme", company_domain="acme.io"))
    assert (out.email, out.label, out.smtp) == ("alind@acme.io", LIKELY, "catch_all")
    result = out.to_email_result()
    assert result.status == EmailStatus.INFERRED.value and result.source == "pattern"
    assert result.verification.status == "accept_all"


def test_port25_blocked_falls_back_to_learned_format():
    store = MemoryFallbackStore(people=[("Sara Kim", "Acme", "sara.kim@acme.io")])
    finder, probe = _finder(store, smtp=False)
    out = finder.find(PersonInput(name="Jürgen Müller", company_domain="acme.io"))
    assert (out.email, out.label, out.smtp) == ("juergen.mueller@acme.io", LIKELY, "unavailable")
    assert probe.calls == []
    assert "port 25" in out.to_email_result().verification.detail


def test_port25_blocked_and_unknown_format_is_guessed_first_last():
    finder, _ = _finder(smtp=False)
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert (out.email, out.label, out.pattern, out.pattern_source) == ("anna.lind@acme.io", GUESSED, "first.last", "guess")
    result = out.to_email_result()
    assert result.status == EmailStatus.INFERRED.value
    assert result.source == "pattern_guess" and result.confidence == "low"
    assert result.pattern == "first.last"
    assert result.evidence[0].type == "PATTERN_GUESS"
    assert "port 25" in result.verification.detail


def test_one_person_practice_domain_is_guessed_first():
    finder, _ = _finder(smtp=False)
    out = finder.find(PersonInput(name="Pia Thurøe", company_domain="thuroe-coaching.dk"))
    assert (out.email, out.label, out.pattern) == ("pia@thuroe-coaching.dk", GUESSED, "first")
    out = finder.find(PersonInput(name="Jürgen Müller", company_domain="juergen-coaching.de"))
    assert out.email == "juergen@juergen-coaching.de"


def test_catch_all_and_unknown_format_is_guessed():
    finder, _ = _finder(probe=_Probe(catch_all=True))
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert (out.email, out.label, out.smtp) == ("anna.lind@acme.io", GUESSED, "catch_all")


def test_no_guess_without_mx_or_for_free_and_generic():
    finder, _ = _finder(smtp=False, mx=())
    assert finder.find(PersonInput(name="Anna Lind", company_domain="acme.io")).email is None
    finder, _ = _finder(smtp=False)
    assert finder.find(PersonInput(name="Anna Lind", company_domain="gmail.com")).email is None
    assert finder.find(PersonInput(name="Anna Lind", company_name="Life and Leadership")).email is None


def test_server_rejects_every_candidate_saves_nothing():
    store = MemoryFallbackStore(people=[("Sara Kim", "Acme", "sara.kim@acme.io")])
    finder, _ = _finder(store, probe=_Probe(accept=set()))
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert out.email is None and out.smtp == "rejected"
    assert out.to_email_result().status == EmailStatus.NOT_FOUND.value


def test_unknown_format_is_discovered_by_the_server_and_remembered():
    store = MemoryFallbackStore()
    finder, probe = _finder(store, probe=_Probe(accept={"alind@acme.io"}))
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert (out.email, out.label, out.pattern) == ("alind@acme.io", VERIFIED, "flast")
    assert store.patterns["acme.io"]["pattern"] == "flast"
    assert store.patterns["acme.io"]["catch_all"] is False
    # A later lead at the same company reuses it with no extra domain probe.
    probe.accept.add("bkarlsson@acme.io")
    out2 = finder.find(PersonInput(name="Björn Karlsson", company_domain="acme.io"))
    assert out2.email == "bkarlsson@acme.io" and out2.pattern == "flast"


def test_format_learned_from_company_impressum():
    pages = {
        "https://beispiel-gmbh.de/": "<p>Willkommen</p>",
        "https://beispiel-gmbh.de/impressum": "Vertreten durch Hans Schröder. E-Mail: h.schroeder@beispiel-gmbh.de",
        "https://beispiel-gmbh.de/kontakt": "Ansprechpartnerin Maria Weber, m.weber@beispiel-gmbh.de",
    }
    searches = []

    def search(query, n):
        searches.append(query)
        return [{"href": "https://www.beispiel-gmbh.de/", "title": "Beispiel GmbH", "body": ""}]

    finder, _ = _finder(search=search, fetch=lambda url: pages.get(url, ""), smtp=False)
    out = finder.find(PersonInput(name="Jürgen Groß", company_name="Beispiel GmbH"))
    assert out.domain == "beispiel-gmbh.de" and out.domain_source == "search"
    assert out.pattern == "f.last" and out.pattern_source == "company website"
    assert out.email == "j.gross@beispiel-gmbh.de" and out.label == LIKELY
    assert len(searches) == 1


def test_format_learned_from_at_domain_search():
    def search(query, n):
        if query == '"@acme.io"':
            return [{"title": "Team", "body": "Contact Sara Kim at sara_kim@acme.io or Tom Berg tom_berg@acme.io"}]
        return []

    finder, _ = _finder(search=search, smtp=False)
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert out.pattern == "first_last" and out.pattern_source == "web search"
    assert out.email == "anna_lind@acme.io"


def test_free_mail_domain_is_never_used():
    finder, _ = _finder(smtp=False)
    out = finder.find(PersonInput(name="Anna Lind", company_name="Self-employed", company_domain="gmail.com"))
    assert out.domain == "" and out.email is None


def test_domain_search_miss_is_remembered():
    calls = []

    def search(query, n):
        calls.append(query)
        return [{"href": "https://www.northdata.de/x", "title": "x"}]

    store = MemoryFallbackStore()
    finder, _ = _finder(store, search=search, smtp=False)
    finder.find(PersonInput(name="Anna Lind", company_name="Obscure Firma"))
    finder.find(PersonInput(name="Tom Berg", company_name="Obscure Firma"))
    assert len(calls) == 1


def test_no_mx_means_no_email():
    store = MemoryFallbackStore(people=[("Sara Kim", "Acme", "sara.kim@acme.io")])
    finder, _ = _finder(store, mx=())
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert out.email is None and out.smtp == "no_mx"


# ---------------------------------------------------------- SQL persistence


def test_sql_store_persists_patterns_and_company_domains(db, user):
    from backend.database import SessionLocal

    job = SearchJob(name="t", prompt="t", filters={}, owner_id=user.id, status=SearchJobStatus.COMPLETED)
    db.add(job)
    db.commit()
    db.add_all(
        [
            LeadRecord(search_job_id=job.id, identity_key="a", name="Sara Kim", company_name="Acme",
                       email="sara.kim@acme.io", email_status="found"),
            LeadRecord(search_job_id=job.id, identity_key="b", name="Tom Berg", company_name="Acme",
                       email="tom.berg@acme.io", email_status="found"),
            # An inferred address must never teach the format.
            LeadRecord(search_job_id=job.id, identity_key="c", name="Eva Moe", company_name="Acme",
                       email="emoe@acme.io", email_status="inferred"),
        ]
    )
    db.commit()
    store = SqlFallbackStore(SessionLocal)
    finder, _ = _finder(store, smtp=False)
    out = finder.find(PersonInput(name="Anna Lind", company_name="Acme"))
    assert out.email == "anna.lind@acme.io" and out.pattern_samples == 2
    row = db.query(DomainEmailPattern).filter_by(domain="acme.io").one()
    assert row.pattern == "first.last" and row.source == "known leads"
    assert db.query(CompanyEmailDomain).one().domain == "acme.io"


def test_saved_pattern_is_reused_without_lookups(db):
    from backend.database import SessionLocal

    db.add(DomainEmailPattern(domain="acme.io", pattern="flast", confidence=0.7, sample_count=3,
                              supporting_emails=[], last_observed_at=datetime.utcnow(), source="company website"))
    db.commit()
    finder, _ = _finder(SqlFallbackStore(SessionLocal), smtp=False,
                        fetch=lambda url: (_ for _ in ()).throw(AssertionError("no fetch")))
    out = finder.find(PersonInput(name="Anna Lind", company_domain="acme.io"))
    assert out.email == "alind@acme.io" and out.pattern_source == "company website"


def test_upgrade_adds_pattern_columns_to_an_old_table(tmp_path):
    from sqlalchemy import create_engine, inspect, text

    from backend.database import upgrade_database

    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE domain_email_patterns (id INTEGER PRIMARY KEY, domain VARCHAR(255), "
            "pattern VARCHAR(64), confidence FLOAT, sample_count INTEGER, supporting_emails JSON, "
            "last_observed_at DATETIME)"
        ))
    upgrade_database(eng)
    cols = {c["name"] for c in inspect(eng).get_columns("domain_email_patterns")}
    assert {"source", "mx_host", "catch_all", "smtp_status", "smtp_checked_at"} <= cols
    assert "company_email_domains" in inspect(eng).get_table_names()


# --------------------------------------------------------------- SMTP client


class _FakeSMTP:
    accepted = {"anna.lind@acme.io"}
    sent_data = False

    def __init__(self, host, port, timeout=None):
        assert port == 25
        self.host = host

    def ehlo(self, name):
        return 250, b"hi"

    def helo(self, name):
        return 250, b"hi"

    def mail(self, sender):
        assert sender == ""
        return 250, b"ok"

    def rcpt(self, addr):
        return (250, b"ok") if addr in self.accepted else (550, b"5.1.1 no such user")

    def data(self, *_a):  # pragma: no cover - must never be called
        type(self).sent_data = True

    def quit(self):
        return 221, b"bye"


def test_smtp_probe_never_sends_and_classifies(monkeypatch):
    monkeypatch.setattr(smtp_check, "SMTP_FACTORY", _FakeSMTP)
    monkeypatch.setattr(smtp_check, "network_disabled", lambda: False)
    monkeypatch.setattr(smtp_check, "MIN_HOST_INTERVAL", 0)
    res = smtp_check.probe(["mx.acme.io"], ["anna.lind@acme.io", "nobody@acme.io"])
    assert res.connected and res.verdict("anna.lind@acme.io") == smtp_check.ACCEPT
    assert res.verdict("nobody@acme.io") == smtp_check.REJECT
    assert not _FakeSMTP.sent_data
    assert smtp_check.classify(451) == smtp_check.UNKNOWN


def test_network_is_off_in_tests():
    assert smtp_check.resolve_mx("acme.io") == []
    assert smtp_check.port25_available() is False


# -------------------------------------------------------- enrichment wiring


def test_enrichment_uses_fallback_when_lookup_finds_nothing(db, user, monkeypatch):
    from backend.services.discovery import enrichment
    from backend.services.EmailModule.intelligence import EmailEnrichmentService
    from backend.services.EmailModule.types import not_found

    job = SearchJob(name="F", prompt="p", filters={}, owner_id=user.id,
                    status=SearchJobStatus.COMPLETED, qualified_leads=1, trace_id="t")
    db.add(job)
    db.commit()
    db.add(LeadRecord(search_job_id=job.id, identity_key="li:anna", name="Anna Lind",
                      company_name="Acme", enrichment_status=EnrichmentStatus.PENDING.value))
    db.commit()

    monkeypatch.setattr(enrichment, "discover_public_phones", lambda *a, **k: [])
    monkeypatch.setattr(EmailEnrichmentService, "enrich", lambda *a, **k: not_found())
    monkeypatch.setattr(enrichment, "pattern_fallback_enabled", lambda: True)
    seen = []

    def fake_find(person):
        seen.append(person.name)
        return FallbackOutcome(email="anna.lind@acme.io", label=LIKELY, domain="acme.io",
                               domain_source="search", pattern="first.last", pattern_source="company website",
                               pattern_samples=2, smtp="unavailable", mx_host="mx.acme.io")

    monkeypatch.setattr(enrichment, "find_pattern_email", fake_find)
    enrichment.run_enrichment(db, job)

    lead = db.query(LeadRecord).filter_by(search_job_id=job.id).one()
    assert seen == ["Anna Lind"]
    assert lead.email == "anna.lind@acme.io"
    assert lead.email_status == "inferred" and lead.email_source == "pattern"
    assert lead.email_pattern == "first.last" and lead.company_domain == "acme.io"


def test_enrichment_skips_fallback_when_lookup_found_an_email(db, user, monkeypatch):
    from backend.services.discovery import enrichment
    from backend.services.EmailModule.intelligence import EmailEnrichmentService
    from backend.services.EmailModule.types import EmailResult

    job = SearchJob(name="F", prompt="p", filters={}, owner_id=user.id,
                    status=SearchJobStatus.COMPLETED, qualified_leads=1, trace_id="t")
    db.add(job)
    db.commit()
    db.add(LeadRecord(search_job_id=job.id, identity_key="li:anna", name="Anna Lind",
                      company_name="Acme", enrichment_status=EnrichmentStatus.PENDING.value))
    db.commit()
    monkeypatch.setattr(enrichment, "discover_public_phones", lambda *a, **k: [])
    monkeypatch.setattr(EmailEnrichmentService, "enrich",
                        lambda *a, **k: EmailResult(email="anna@acme.io", status="found", source="public_web"))
    monkeypatch.setattr(enrichment, "pattern_fallback_enabled", lambda: True)
    monkeypatch.setattr(enrichment, "find_pattern_email",
                        lambda p: (_ for _ in ()).throw(AssertionError("fallback must not run")))
    enrichment.run_enrichment(db, job)
    assert db.query(LeadRecord).filter_by(search_job_id=job.id).one().email == "anna@acme.io"


def test_persons_own_address_on_company_site_is_found_not_guessed():
    pages = {
        "https://pia-coaching.dk/": "<p>Velkommen</p>",
        "https://pia-coaching.dk/impressum": "Kontakt: pia@pia-coaching.dk",
        "https://pia-coaching.dk/kontakt": "Ring eller skriv",
    }
    finder, _ = _finder(fetch=lambda url: pages.get(url, ""), smtp=False)
    out = finder.find(PersonInput(name="Pia Thurøe", company_domain="pia-coaching.dk"))
    assert (out.email, out.label) == ("pia@pia-coaching.dk", "found")
    result = out.to_email_result()
    assert result.status == EmailStatus.FOUND.value and result.source == "company_website"
    assert result.source_url == "https://pia-coaching.dk/impressum"


def test_unnamed_addresses_agreeing_on_shape_give_low_confidence_format():
    def search(query, n):
        if query == '"@airbus.com"':
            return [{"title": "Press release", "body": "philippe.balducchi@airbus.com julie.kitcher@airbus.com info@airbus.com"}]
        return []

    finder, _ = _finder(search=search, smtp=False)
    out = finder.find(PersonInput(name="Michel Farssac", company_domain="airbus.com"))
    assert out.pattern == "first.last" and out.pattern_source == "address shape"
    assert out.email == "michel.farssac@airbus.com" and out.label == LIKELY
    assert out.to_email_result().confidence == "low"


def test_generic_field_names_are_not_employers():
    for name in ("Career", "Life and Leadership", "Finance & Fintech", "Education & Innovation",
                 "services", "România", "Training und Supervision"):
        assert not usable_employer(name), name
    for name in ("Airbus", "Akkodis", "TU Delft Solar Boat Team", "HK Handel Midt"):
        assert usable_employer(name), name


def test_known_email_at_unrelated_domain_is_not_the_employer_domain():
    store = MemoryFallbackStore(people=[("Someone Else", "Nordlicht Akademie", "x@vejlskovgaard.dk")])
    finder, _ = _finder(store, smtp=False)
    out = finder.find(PersonInput(name="Eva Farkas", company_name="Nordlicht Akademie"))
    assert out.domain != "vejlskovgaard.dk"


def test_search_hit_on_a_subdomain_gives_the_mail_domain():
    from backend.services.EmailModule.pattern_fallback import registrable_domain

    assert registrable_domain("app.smartguide.app") == "smartguide.app"
    assert registrable_domain("mail.uworx.co.uk") == "uworx.co.uk"
    finder, _ = _finder(search=lambda q, n: [{"href": "https://app.smartguide.app/x"}], smtp=False)
    out = finder.find(PersonInput(name="Peter Farkas", company_name="Smartguide"))
    assert out.domain == "smartguide.app"


# ------------------------------------------------- guessed emails are shown


def test_email_label_levels():
    from backend.services.EmailModule.types import email_label

    assert email_label("a@x.io", "inferred", "pattern_guess") == "guessed"
    assert email_label("a@x.io", "inferred", "pattern") == "likely"
    assert email_label("a@x.io", "verified", "pattern_smtp") == "verified"
    assert email_label("a@x.io", "found", "company_website") == "found"
    assert email_label(None, "not_found", "") == ""


def test_guessed_email_is_in_api_and_exports():
    from backend.schemas import LeadOut
    from backend.services.export_service import leads_to_csv, leads_to_xml

    lead = {"name": "Anna Lind", "email": "anna.lind@acme.io", "email_status": "inferred",
            "email_confidence": "low", "email_source": "pattern_guess"}
    out = LeadOut(**lead).model_dump()
    assert out["email"] == "anna.lind@acme.io" and out["email_label"] == "guessed"
    csv_text = leads_to_csv([lead])
    header, row = csv_text.strip().splitlines()
    assert "email_label" in header.split(",")
    assert "anna.lind@acme.io" in row and "guessed" in row
    assert "<email_label>guessed</email_label>" in leads_to_xml([lead])


def test_guessed_email_counts_as_has_email(db, user):
    from backend.routers.people import _apply_email_filter

    job = SearchJob(name="t", prompt="t", filters={}, owner_id=user.id, status=SearchJobStatus.COMPLETED)
    db.add(job)
    db.commit()
    db.add(LeadRecord(search_job_id=job.id, identity_key="g", name="Anna Lind", email="anna.lind@acme.io",
                      email_status="inferred", email_source="pattern_guess"))
    db.commit()
    q = _apply_email_filter(db.query(LeadRecord), "with_email")
    assert [l.email for l in q.all()] == ["anna.lind@acme.io"]
