"""Targeted student-role discovery through Amazon's public careers search."""

import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode

from .geography import EUROPE_COUNTRIES
from .matching import DEFAULT_LOCATIONS, classify, fold, match
from .sources import FETCH_ERRORS, Listing, SourceError, SourceResult, error_detail, identifier, optional_text, plain, validate


AMAZON_ORIGIN = "https://www.amazon.jobs"
PAGE_SIZE = 100
MAX_PAGES = 5


def _queries(settings):
    locations = {fold(place) for place in settings["locations"]}
    germany = bool(locations and locations <= {fold(place) for place in DEFAULT_LOCATIONS})
    if "working-student" in settings["roles"]:
        yield "working student", germany
    if "internship" in settings["roles"]:
        yield "intern", germany and settings.get("internship_region") != "europe"


def _page(get, term, germany, offset):
    params = {"base_query": term, "result_limit": PAGE_SIZE, "offset": offset}
    if germany:
        params["country"] = "DEU"
    payload = json.loads(get(f"{AMAZON_ORIGIN}/en/search.json?{urlencode(params)}"))
    if not isinstance(payload, dict) or payload.get("error"):
        raise SourceError("Amazon returned an invalid search response.")
    rows, hits = payload.get("jobs"), payload.get("hits")
    if type(hits) is not int or hits < 0 or not isinstance(rows, list) or len(rows) > min(hits, PAGE_SIZE):
        raise SourceError("Amazon returned invalid search pagination.")
    if not rows and offset < hits:
        raise SourceError("Amazon returned an empty page before the reported end of results.")
    return rows, hits


def _locations(row):
    locations = row.get("locations")
    if locations is not None and not isinstance(locations, list):
        raise SourceError("An Amazon posting contained invalid locations.")
    for encoded in locations or []:
        place = json.loads(encoded) if isinstance(encoded, str) else encoded
        if not isinstance(place, dict):
            raise SourceError("An Amazon posting contained an invalid location.")
        country = optional_text(place.get("countryIso2a")).strip().upper()
        country_name = optional_text(place.get("normalizedCountryName")).strip()
        country_name = country_name or EUROPE_COUNTRIES.get(country, country).split("|")[0]
        city = optional_text(place.get("city") or place.get("normalizedCityName")).strip()
        region = optional_text(place.get("normalizedStateName")).strip()
        label = ", ".join(dict.fromkeys(part for part in (city, region, country_name) if part))
        if label:
            yield label, country
    if not locations:
        raw = optional_text(row.get("location")).strip()
        country, separator, _ = raw.partition(",")
        if not separator or not re.fullmatch(r"[A-Z]{2}", country):
            country = ""
        yield raw or optional_text(row.get("normalized_location")), country


def _listing(row, employer, settings, germany):
    title = optional_text(row["title"]).strip()
    if not title:
        raise SourceError("An Amazon posting was missing its title.")
    hint = "Internship" if row.get("is_intern") is True or row.get("primary_search_label") == (
        "studentprograms.team-internships-for-students"
    ) else ""
    role = classify(title, hint)
    if role not in settings["roles"]:
        return None
    places = tuple(_locations(row))
    europe = role == "internship" and settings.get("internship_region") == "europe"
    eligible_places = [
        place for place, country in places
        if not country or (
            (not germany or country == "DE") and (not europe or country in EUROPE_COUNTRIES or country in {"RU", "TR"})
        )
    ]
    if not eligible_places or match(
        {"title": title, "type_hint": hint, "location": " | ".join(eligible_places), "description": ""}, settings,
    ) is None:
        return None

    job_id = identifier(row["id_icims"])
    path = optional_text(row["job_path"])
    if not re.fullmatch(rf"/en/jobs/{re.escape(job_id)}(?:/[^/?#]+)?/?", path):
        raise SourceError("An Amazon posting was missing its official posting path.")
    body = plain(row.get("description")) or plain(row.get("description_short"))
    sections = [body] if body else []
    for key, heading in (("basic_qualifications", "Basic Qualifications"),
                         ("preferred_qualifications", "Preferred Qualifications")):
        if qualification := plain(row.get(key)):
            sections.append(f"{heading}\n{qualification}")
    if not sections:
        raise SourceError("An Amazon posting was missing its description and qualifications.")

    listing = Listing(job_id, title, optional_text(row.get("company_name")).strip() or employer,
                      " | ".join(dict.fromkeys(place for place, _ in places)), "\n\n".join(sections),
                      AMAZON_ORIGIN + path, hint)
    validate((listing,))
    return listing


def collect_direct(source, board, employer, settings, get):
    if board.lower() != "amazon":
        return SourceResult(source, scope="failed", detail="This employer has no public direct connector.")
    employer = "Amazon" if employer == board else employer
    eligibility = settings | {"keywords": []}
    listings = {}
    diagnostics = []
    good_pages = 0
    rate_limited = False
    for term, germany in _queries(settings):
        if rate_limited:
            break
        offset = 0
        rejected = 0
        for _ in range(MAX_PAGES):
            try:
                rows, hits = _page(get, term, germany, offset)
            except FETCH_ERRORS as error:
                diagnostics.append(f"{term} at offset {offset}: {error_detail(error)}")
                rate_limited = isinstance(error, HTTPError) and error.code == 429
                break
            rejected_on_page = 0
            for row in rows:
                try:
                    listing = _listing(row, employer, eligibility, germany)
                    if listing is not None:
                        listings.setdefault(listing.external_id, listing)
                except FETCH_ERRORS:
                    rejected_on_page += 1
            rejected += rejected_on_page
            if not rows or rejected_on_page < len(rows):
                good_pages += 1
            offset += len(rows)
            if offset >= hits:
                break
        else:
            diagnostics.append(f"{term} reached the {MAX_PAGES}-page limit ({offset} of {hits} hits checked).")
        if rejected:
            diagnostics.append(f"{term} skipped {rejected} malformed postings.")
    if not good_pages:
        return SourceResult(source, scope="failed", detail=" ".join(diagnostics) or "No student-role searches enabled.")
    detail = " ".join(["Filtered Amazon careers searches.", *diagnostics])
    return SourceResult(source, tuple(listings.values()), "limited", detail)
