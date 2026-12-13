"""Targeted public student-role discovery through SmartRecruiters."""

from itertools import islice, zip_longest
import json
import re
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

from .geography import EUROPE_COUNTRIES, europe_location
from .matching import DEFAULT_LOCATIONS, ROLE_LABELS, classify, fold, includes, match
from .sources import FETCH_ERRORS, Listing, SourceError, SourceResult, error_detail, identifier, optional_text, plain, validate


POSTING_URL = "https://api.smartrecruiters.com/v1/companies/{board}/postings"
STUDENT_QUERIES = ("Werkstudent", "working student")
INTERNSHIP_QUERIES = ("internship", "intern", "Praktikum", "stage", "prácticas", "tirocinio", "estágio", "staż", "praktik")
PAGE_LIMIT = 100
PAGES_PER_QUERY = 2
DETAIL_LIMIT = 16
REQUEST_WINDOW = 25
TECHNICAL_FUNCTIONS = {"engineering", "information_technology", "research", "science"}
FRENCH_STAGE = re.compile(r"(?:\(\s*stage\s*\)|(?:^|[-|:])\s*stage\s+\d+\s+mois\b)", re.IGNORECASE)


def _local_country(settings):
    locations = {fold(place) for place in settings["locations"]}
    return "DE" if locations and locations <= {fold(place) for place in DEFAULT_LOCATIONS} else ""


def _search_queries(settings, local_country):
    if "working-student" in settings["roles"]:
        yield from ((term, local_country) for term in STUDENT_QUERIES)
    if "internship" in settings["roles"]:
        country = "" if settings.get("internship_region") == "europe" else local_country
        yield from ((term, country) for term in INTERNSHIP_QUERIES)


def _page(get, base, term, country, offset):
    params = {"q": term, "destination": "PUBLIC", "limit": PAGE_LIMIT, "offset": offset}
    if country:
        params["country"] = country.lower()
    page = json.loads(get(f"{base}?{urlencode(params)}"))
    if not isinstance(page, dict):
        raise SourceError("Provider returned an invalid posting page.")
    rows, total, reported_offset = page.get("content"), page.get("totalFound"), page.get("offset")
    if (
        not isinstance(rows, list) or len(rows) > PAGE_LIMIT
        or type(total) is not int or total < 0 or (rows and offset + len(rows) > total)
        or (not rows and offset < total)
        or type(reported_offset) is not int or reported_offset != offset
    ):
        raise SourceError("Provider returned invalid posting pagination.")
    return rows, total


def _summary(posting, settings, local_country):
    if posting.get("active") is False or posting.get("visibility", "PUBLIC") != "PUBLIC":
        return None
    title = optional_text(posting["name"]).strip()
    if not title:
        raise SourceError("A posting was missing its title.")
    place = posting.get("location") or {}
    country = optional_text(place.get("country")).strip().upper()
    country_label = EUROPE_COUNTRIES.get(country, country).split("|")[0]
    location = optional_text(place.get("fullLocation")).strip() or optional_text(place.get("city")).strip()
    if country_label and not includes(location, country_label):
        location = ", ".join(filter(None, (location, country_label)))

    employment = posting.get("typeOfEmployment") or {}
    hint = optional_text(employment.get("label"))
    role = classify(title)
    if not role and (FRENCH_STAGE.search(fold(title)) or employment.get("id") == "intern"):
        hint = ROLE_LABELS["internship"]
    role = role or classify(title, hint)
    european_scope = role == "internship" and settings.get("internship_region") == "europe"
    if country and european_scope and country not in EUROPE_COUNTRIES:
        if country not in {"RU", "TR"} or not europe_location(location):
            return None
    if country and not european_scope and local_country and country != local_country:
        return None
    if match({"title": title, "type_hint": hint, "location": location, "description": ""}, settings) is None:
        return None
    return title, location, hint, role


def _posting(get, base, job_id, original, employer, eligibility, local_country):
    posting = json.loads(get(f"{base}/{quote(job_id, safe='')}"))
    if identifier(posting["id"]) != job_id or posting.get("active") is False or posting.get("visibility", "PUBLIC") != "PUBLIC":
        raise SourceError("Provider returned a different or inactive posting.")
    meta = _summary(original | posting, eligibility, local_country)
    if meta is None:
        return None
    title, location, hint, _ = meta
    sections = posting["jobAd"]["sections"]
    parts = []
    has_role_text = False
    for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
        section = sections.get(key) or {}
        body = plain(section.get("text"))
        if body:
            parts.append("\n".join(filter(None, (plain(section.get("title")), body))))
            has_role_text |= key in {"jobDescription", "qualifications"}
    if not has_role_text:
        raise SourceError("Provider returned no description for a posting.")
    listing = Listing(
        job_id, title, optional_text((posting.get("company") or {}).get("name")) or employer,
        location, "\n\n".join(parts), posting["postingUrl"], hint, optional_text(posting.get("applyUrl")),
    )
    validate((listing,))
    return listing


def collect_smartrecruiters(source, board, employer, settings, get):
    base = POSTING_URL.format(board=quote(board, safe=""))
    eligibility = settings | {"keywords": []}
    local_country = _local_country(settings)
    deadline = monotonic() + REQUEST_WINDOW
    candidates = {}
    errors = []
    good_pages = capped = detail_attempts = 0
    rate_limited = False
    for term, country in _search_queries(settings, local_country):
        if rate_limited or monotonic() >= deadline:
            break
        offset = 0
        for _ in range(PAGES_PER_QUERY):
            if monotonic() >= deadline:
                break
            try:
                rows, total = _page(get, base, term, country, offset)
            except FETCH_ERRORS as error:
                errors.append(error_detail(error))
                rate_limited = isinstance(error, HTTPError) and error.code == 429
                break
            usable = not rows
            for row in rows:
                try:
                    summary = _summary(row, eligibility, local_country)
                    if summary is not None:
                        title, _, _, role = summary
                        job_id = identifier(row["id"])
                        function = (row.get("function") or {}).get("id")
                        priority = (
                            sum(includes(title, word) for word in settings["keywords"]),
                            function in TECHNICAL_FUNCTIONS, optional_text(row.get("releasedDate")),
                        )
                        candidates.setdefault(job_id, (priority, row, role))
                    usable = True
                except FETCH_ERRORS as error:
                    errors.append(error_detail(error))
            good_pages += usable
            offset += len(rows)
            if offset >= total:
                break
        else:
            capped += 1
    if not good_pages:
        return SourceResult(source, scope="failed", detail=errors[0] if errors else "No public student search completed.")

    ordered = sorted(candidates.items(), key=lambda item: item[1][0], reverse=True)
    by_role = [[(job_id, row) for job_id, (_, row, found_role) in ordered if found_role == role]
               for role in ROLE_LABELS if role in settings["roles"]]
    interleaved = (item for group in zip_longest(*by_role) for item in group if item is not None)
    listings = []
    search_timed_out = monotonic() >= deadline
    detail_deadline = monotonic() + REQUEST_WINDOW
    for job_id, row in islice(interleaved, DETAIL_LIMIT):
        if rate_limited or monotonic() >= detail_deadline:
            break
        detail_attempts += 1
        try:
            listing = _posting(get, base, job_id, row, employer, eligibility, local_country)
            if listing is not None:
                listings.append(listing)
        except FETCH_ERRORS as error:
            errors.append(error_detail(error))
            rate_limited = isinstance(error, HTTPError) and error.code == 429

    detail = [f"Filtered public search. Checked details for {detail_attempts} of {len(candidates)} student postings."]
    if capped:
        detail.append(f"{capped} searches reached the page limit.")
    if search_timed_out or monotonic() >= detail_deadline:
        detail.append("Reached the time limit.")
    if errors:
        detail.append(f"{len(errors)} feed or posting errors. {errors[0]}")
    if rate_limited and errors[0] != "Provider returned HTTP 429.":
        detail.append("Provider returned HTTP 429.")
    return SourceResult(source, tuple(listings), "limited", " ".join(detail))
