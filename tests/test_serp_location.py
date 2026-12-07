"""SERP location fields, inference, and fixture parsers. No network."""

from __future__ import annotations

from pathlib import Path

from backend.schemas import LeadOut
from backend.services.CompanyModule.extract import extract_profile_geo
from backend.services.discovery.extract import extract_candidate
from backend.services.discovery.serp_fields import (
    LOCATION_INFERRED_COMPANY,
    LOCATION_INFERRED_SEARCH,
    LOCATION_STATED,
    fill_unstated_location,
    infer_country_from_company,
    infer_search_country,
    location_from_text,
    normalize_location,
)
from backend.services.export_service import LEAD_COLUMNS, _location_label
from backend.services.search_engines.base import clean_redirect
from backend.services.search_engines.pinned import parse_yahoo, parse_yahoo_com

FIXTURES = Path(__file__).parent / "fixtures"


def test_yahoo_com_heeneman_parses_structured_facts():
    hits = parse_yahoo_com((FIXTURES / "yahoo_com_heeneman.html").read_text())
    assert len(hits) == 2
    heeneman = hits[0]
    assert "heeneman" in heeneman["href"]
    assert heeneman["href"].startswith("https://nl.linkedin.com/")
    assert "Haarlem" in (heeneman.get("location") or heeneman["body"])
    candidate = extract_candidate(heeneman)
    assert candidate is not None
    assert candidate.name.startswith("David Heeneman")
    assert "Haarlem" in candidate.location
    assert candidate.company == "CGI Nederland"
    assert candidate.location_source == LOCATION_STATED
    tristan = extract_candidate(hits[1])
    assert tristan is not None
    assert tristan.location == "Utrecht"


def test_yahoo_jp_locatie_label_and_missing_heeneman_fields():
    hits = parse_yahoo((FIXTURES / "yahoo_jp_locatie.html").read_text())
    assert len(hits) == 2
    heeneman = extract_candidate(hits[0])
    naomi = extract_candidate(hits[1])
    assert heeneman is not None and naomi is not None
    assert heeneman.location == ""
    assert "Haarlem" not in (heeneman.raw_snippet or "")
    assert naomi.location == "Den Haag"
    assert naomi.location_source == LOCATION_STATED


def test_yandex_locatie_haarlem():
    html = (FIXTURES / "yandex_heeneman.html").read_text()
    candidate = extract_candidate(
        {
            "title": "David Heeneman - CGI Nederland | LinkedIn",
            "href": "https://nl.linkedin.com/in/david-heeneman-3a836932",
            "body": "· Ervaring: CGI Nederland · Opleiding: Amsterdam University of Applied Sciences · Locatie: Haarlem · 359 connecties op LinkedIn.",
        }
    )
    assert candidate is not None
    assert candidate.location == "Haarlem"
    assert candidate.company == "CGI Nederland"
    assert "Locatie: Haarlem" in html
    sjoerd = extract_candidate(
        {
            "title": "Sjoerd Haverkamp - Senior Vice President Consulting Services at CGI...",
            "href": "https://nl.linkedin.com/in/sjoerd-haverkamp-1ab42a",
            "body": "Vice President Consulting Services. CGI Nederland. jun. 2016 - mei 2024 8 jaar. Rotterdam Area, Netherlands.",
        }
    )
    assert sjoerd is not None
    assert "Rotterdam" in sjoerd.location
    assert "Netherlands" in sjoerd.location


def test_geo_extractor_labels_and_native_country_names():
    assert extract_profile_geo("Locatie: Haarlem") == "Haarlem"
    assert "Haarlem" in extract_profile_geo(
        "Location: Haarlem, Noord-Holland, Nederland"
    )
    assert extract_profile_geo(
        "Haarlem, Noord-Holland, Nederland · Senior Business Consultant · CGI Nederland"
    ).startswith("Haarlem")
    assert extract_profile_geo("Localisation: Lyon, Auvergne-Rhône-Alpes, France").startswith("Lyon")
    assert extract_profile_geo("Dan Berlin - Career Coach at Acme") == ""
    assert "Madrid" in extract_profile_geo("Education: HEC Paris. Location: Madrid, Spain")
    assert location_from_text("Location: Haarlem, Noord-Holland, Nederland") == (
        "Haarlem, Noord-Holland, Netherlands"
    )


def test_company_and_search_inference_never_override_stated():
    assert infer_country_from_company("CGI Nederland") == "Netherlands"
    assert infer_country_from_company("Renault Trucks France") == "France"
    assert infer_country_from_company("TU Delft Solar Boat Team") == ""
    assert infer_search_country("Netherlands") == "Netherlands"
    assert infer_search_country("Europe") == ""
    assert infer_search_country("Germany") == "Germany"
    assert fill_unstated_location(location="", company="CGI Nederland") == (
        "Netherlands",
        LOCATION_INFERRED_COMPANY,
    )
    assert fill_unstated_location(
        location="", company="Acme", requested="Netherlands"
    ) == ("Netherlands", LOCATION_INFERRED_SEARCH)
    assert fill_unstated_location(
        location="Haarlem", company="CGI Nederland", requested="Netherlands"
    ) == ("Haarlem", LOCATION_STATED)
    assert normalize_location("Haarlem, Noord-Holland, Nederland") == (
        "Haarlem, Noord-Holland, Netherlands"
    )


def test_qualify_fills_unstated_location_from_company():
    from backend.models import SearchCandidate
    from backend.services.discovery.qualify import Criteria, _evaluate

    candidate = SearchCandidate(
        search_job_id=1,
        identity_key="test-heeneman",
        name="David Heeneman",
        title="Senior Software Engineer",
        company="CGI Nederland",
        location="",
        raw_snippet="Senior Software Engineer at CGI Nederland · Currently senior consultant",
    )
    criteria = Criteria(
        "Senior software engineers in the Netherlands",
        {"location": "Netherlands", "job_titles": ["software engineer", "engineer"]},
    )
    _evaluate(candidate, criteria)
    assert candidate.location == "Netherlands"
    assert candidate.location_source == LOCATION_INFERRED_COMPANY


def test_yahoo_ru_redirect_is_unwrapped():
    wrapped = "https://rd.search.yahoo.com/x/RU=https%3a%2f%2fnl.linkedin.com%2fin%2fdavid-heeneman-3a836932/RK=2"
    assert clean_redirect(wrapped) == "https://nl.linkedin.com/in/david-heeneman-3a836932"


def test_lead_api_and_export_surface_inferred_tag():
    stated = LeadOut(name="Ada", personal_location="Haarlem", location_source="stated")
    inferred = LeadOut(
        name="Ada",
        personal_location="Netherlands",
        location_source="inferred_company",
    )
    blank = LeadOut(name="Ada")
    assert stated.location_label == ""
    assert inferred.location_label == "inferred"
    assert blank.location_label == ""
    assert "location_source" in LEAD_COLUMNS
    assert "location_label" in LEAD_COLUMNS
    assert _location_label({"personal_location": "Netherlands", "location_source": "inferred_search"}) == "inferred"
    assert _location_label({"personal_location": "Haarlem", "location_source": "stated"}) == ""


def test_yahoo_com_uses_aria_label_not_breadcrumb():
    html = """
    <div class="grp-talgo">
      <div class="compTitle">
        <a class="s-title" aria-label="David Heeneman - Senior Software Engineer at CGI Nederland ..."
           href="https://rd.search.yahoo.com/x/RU=https%3a%2f%2fnl.linkedin.com%2fin%2fdavid-heeneman-3a836932/RK=2">
          <span class="title-url">LinkedIn https://nl.linkedin.com › in › david-heeneman-3a836932</span>
          David Heeneman - Senior Software Engineer at CGI Nederland ...
        </a>
      </div>
    </div>
    <div class="grp-talgo-ext">
      <div class="compText">Currently senior consultant</div>
      <ul class="compInfo richFact-item">
        <li><label>Location:</label> Haarlem, Noord-Holland, Nederland</li>
        <li><label>Works For:</label> CGI Nederland</li>
      </ul>
    </div>
    """
    hits = parse_yahoo_com(html)
    assert hits and hits[0]["title"].startswith("David Heeneman")
    candidate = extract_candidate(hits[0])
    assert candidate is not None
    assert candidate.name.startswith("David Heeneman")
    assert "Haarlem" in candidate.location


def test_sentence_period_is_not_part_of_a_city_name():
    text = "Trainer Rots en Water. Rotterdam, Zuid-Holland, Nederland."
    assert extract_profile_geo(text).startswith("Rotterdam")
    assert "Rotterdam" in location_from_text(text)
