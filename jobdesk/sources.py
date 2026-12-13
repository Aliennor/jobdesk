"""Public employer boards, TUM RSS, and optional German Adzuna search."""

from dataclasses import dataclass, replace
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

STARTER_BOARDS = [
    "tum-rss",
    "greenhouse:celonis", "greenhouse:flix", "greenhouse:auterion", "greenhouse:helsing",
    "personio:proglove", "personio:blickfeld", "personio:twaice", "personio:magazino",
    "lever:finn", "lever:novaspace", "greenhouse:constellrgmbh", "personio:tmh", "personio:tado",
    "personio:plan-marken-mediaagentur-gmbh", "personio:academia-holding-gmbh",
]
EXPANDED_BOARDS = [
    "enterprise:amazon", "smartrecruiters:BoschGroup", "smartrecruiters:SAPITBusinessSysteme",
    "smartrecruiters:Ubisoft2", "smartrecruiters:SopraSteria1", "smartrecruiters:Devoteam",
    "smartrecruiters:Continental", "greenhouse:databricks", "greenhouse:datadog",
    "greenhouse:stripe", "greenhouse:cloudflare", "greenhouse:quberesearchandtechnologies",
    "greenhouse:deliveroo", "lever:palantir", "lever-eu:tomtom",
]
TUM_RSS_URL = "https://jobportal.community.tum.de/rss"
BOARD_ID = re.compile(r"(greenhouse|personio|lever|lever-eu|ashby|smartrecruiters|enterprise):[a-zA-Z0-9_-]{1,100}")
EMPLOYERS = {
    "celonis": "Celonis", "flix": "Flix", "auterion": "Auterion", "helsing": "Helsing",
    "proglove": "ProGlove", "blickfeld": "Blickfeld", "twaice": "TWAICE", "magazino": "Magazino",
    "finn": "FINN", "novaspace": "Novaspace", "constellrgmbh": "constellr", "tmh": "The Mobility House",
    "tado": "tado°", "plan-marken-mediaagentur-gmbh": "PLAN", "academia-holding-gmbh": "Academia Gruppe",
    "nunatak": "The Nunatak Group", "tngtech": "TNG Technology Consulting", "agilerobotsse": "Agile Robots",
    "amazon": "Amazon", "boschgroup": "Bosch", "sapitbusinesssysteme": "SAP", "ubisoft2": "Ubisoft",
    "soprasteria1": "Sopra Steria", "devoteam": "Devoteam", "continental": "Continental",
    "databricks": "Databricks", "datadog": "Datadog", "stripe": "Stripe", "cloudflare": "Cloudflare",
    "quberesearchandtechnologies": "Qube Research & Technologies", "deliveroo": "Deliveroo",
    "palantir": "Palantir", "tomtom": "TomTom",
}
TRACKING = {"fbclid", "gclid", "gh_src", "lever-source", "ref", "source", "trk", "mc_cid", "mc_eid"}
MAX_RESPONSE = 24 * 1024 * 1024


@dataclass(frozen=True)
class Listing:
    external_id: str
    title: str
    employer: str
    location: str
    description: str
    url: str
    type_hint: str = ""
    apply_url: str = ""


@dataclass(frozen=True)
class SourceResult:
    source: str
    listings: tuple[Listing, ...] = ()
    scope: str = "complete"
    detail: str = ""


class SourceError(Exception):
    """A provider response failed validation."""


class FeedTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise SourceError("The feed declared an unsupported XML document type.")


def xml_root(payload):
    return ET.fromstring(payload, parser=ET.XMLParser(target=FeedTreeBuilder()))


class ListingHTML(HTMLParser):
    block_tags = {"article", "br", "div", "h1", "h2", "h3", "h4", "li", "ol", "p", "section", "ul"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in self.block_tags and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if tag in self.block_tags and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value):
    parser = ListingHTML()
    parser.feed(unescape(optional_text(value)))
    parser.close()
    return "\n".join(line for part in "".join(parser.parts).splitlines() if (line := part.strip()))


def valid_url(value):
    if not isinstance(value, str) or not value or any(char.isspace() or ord(char) < 32 for char in value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in {"http", "https"} and bool(parts.hostname)
        and parts.username is None and parts.password is None and port != 0
    )


def url_key(url):
    if not valid_url(url):
        raise ValueError("Enter a valid HTTP or HTTPS job link.")
    parts = urlsplit(url)
    host = parts.hostname.lower().rstrip(".")
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        host = "job-boards.greenhouse.io"
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port and (parts.scheme, port) not in {("http", 80), ("https", 443)}:
        host = f"{host}:{port}"
    query = sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in TRACKING
    )
    fragment = parts.fragment if parts.fragment.startswith(("/", "!/")) else ""
    return urlunsplit(("https", host, parts.path.rstrip("/") or "/", urlencode(query), fragment))


def listing_keys(source, item):
    canonical = url_key(item.url)
    provider = source.split(":", 1)[0]
    application_paths = {
        "lever": ("jobs.lever.co", "/apply"),
        "lever-eu": ("jobs.eu.lever.co", "/apply"),
        "ashby": ("jobs.ashbyhq.com", "/application"),
    }
    if provider == "personio":
        application_paths[provider] = (f"{source.partition(':')[2].lower()}.jobs.personio.de", "/apply")
    if item.apply_url and provider in application_paths:
        host, suffix = application_paths[provider]
        posting = urlsplit(canonical)
        application = urlsplit(url_key(item.apply_url))
        if (
            posting.hostname == host == application.hostname
            and len(posting.path.strip("/").split("/")) == 2
            and application.path == posting.path + suffix
        ):
            return [canonical, application.geturl()]
    return [canonical]


def fetch(url):
    request = Request(url, headers={"User-Agent": "Jobdesk/0.1 (personal job search)"})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=12) as response:
                body = response.read(MAX_RESPONSE + 1)
            break
        except HTTPError as error:
            if attempt or error.code not in {502, 503, 504}:
                raise
        except (URLError, TimeoutError):
            if attempt:
                raise
    if len(body) > MAX_RESPONSE:
        raise SourceError("Feed exceeded the response size limit.")
    return body


def sequence(payload, key=None):
    if key is not None and not isinstance(payload, dict):
        raise SourceError("The feed returned an unexpected response envelope.")
    records = payload if key is None else payload.get(key)
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise SourceError("The feed returned an unexpected list format.")
    return records


def optional_text(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SourceError("A job record contained an invalid text field.")
    return value


def identifier(value):
    if type(value) not in {str, int} or not str(value).strip():
        raise SourceError("A job record was missing a valid ID.")
    return str(value).strip()


def greenhouse(payload, employer):
    for item in sequence(payload, "jobs"):
        yield Listing(
            identifier(item["id"]), item["title"], employer, optional_text((item.get("location") or {}).get("name")),
            plain(item.get("content")), item["absolute_url"],
        )


def personio(payload, board):
    root = xml_root(payload)
    if root.tag != "workzag-jobs" or any(node.tag != "position" for node in root):
        raise SourceError("The feed returned an unexpected XML format.")
    for node in root.findall("position"):
        job_id = node.findtext("id", "").strip()
        descriptions = []
        for part in node.findall("jobDescriptions/jobDescription"):
            body = plain(part.findtext("value"))
            if body:
                descriptions.append("\n".join(filter(None, (part.findtext("name", "").strip(), body))))
        url = f"https://{board}.jobs.personio.de/job/{job_id}"
        offices = [node.findtext("office", ""), *(office.text or "" for office in node.findall("additionalOffices/office"))]
        location = " | ".join(dict.fromkeys(office.strip() for office in offices if office.strip()))
        yield Listing(
            job_id, node.findtext("name", ""), node.findtext("subcompany", "").strip(),
            location, "\n\n".join(descriptions), url, node.findtext("employmentType", "").strip(),
            f"{url}/apply",
        )


def merge_personio_listing(preferred, alternate):
    if preferred is None:
        return alternate
    if alternate is None:
        return preferred
    preferred_words = len(preferred.description.split())
    alternate_words = len(alternate.description.split())
    # A substantially fuller posting can include requirements omitted from a localized summary.
    if alternate_words > preferred_words * 3:
        preferred, alternate = alternate, preferred
    return replace(
        preferred, employer=preferred.employer or alternate.employer,
        location=preferred.location or alternate.location, type_hint=preferred.type_hint or alternate.type_hint,
    )


def collect_personio(source, board, employer, get):
    localized = {}
    problems = []
    for code, language in (("de", "German"), ("en", "English")):
        try:
            records = tuple(personio(get(f"https://{board}.jobs.personio.de/xml?language={code}"), board))
            validate(records)
            positions = {}
            for record in records:
                positions[record.external_id] = merge_personio_listing(positions.get(record.external_id), record)
            localized[code] = positions
        except FETCH_ERRORS as error:
            problems.append(f"{language} feed: {error_detail(error)}")
    if not localized:
        return SourceResult(source, scope="failed", detail=" ".join(problems))

    german, english = localized.get("de", {}), localized.get("en", {})
    listings = []
    for job_id in dict.fromkeys([*german, *english]):
        record = merge_personio_listing(english.get(job_id), german.get(job_id))
        listings.append(replace(record, employer=record.employer or employer))
    if problems:
        return SourceResult(source, tuple(listings), "limited", " ".join(problems))
    return SourceResult(source, tuple(listings))


def tum_rss(payload):
    root = xml_root(payload)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise SourceError("The TUM feed returned an unexpected RSS format.")
    for item in channel.findall("item"):
        categories = [(element.text or "").strip() for element in item.findall("category")]
        if len(categories) < 3:
            raise SourceError("A TUM listing was missing role, employer, or location data.")
        role, employer, location = categories[:3]
        url = item.findtext("link", "").strip()
        yield Listing(
            item.findtext("guid", "").strip() or url, item.findtext("title", "").strip(),
            employer, location, plain(item.findtext("description")), url, role,
        )


def lever(payload, employer):
    for item in sequence(payload):
        category = item.get("categories") or {}
        locations = [optional_text(location) for location in [category.get("location"), *(category.get("allLocations") or [])]]
        sections = [
            "\n".join(filter(None, (part.get("text"), plain(part.get("content")))))
            for part in item.get("lists") or []
        ]
        description = [item.get("descriptionPlain") or plain(item.get("description")), *sections,
                       item.get("additionalPlain") or plain(item.get("additional"))]
        yield Listing(
            identifier(item["id"]), item["text"], employer, " | ".join(dict.fromkeys(filter(None, locations))),
            "\n\n".join(filter(None, description)), item["hostedUrl"], category.get("commitment") or "",
            item.get("applyUrl") or "",
        )


def ashby(payload, employer):
    for item in sequence(payload, "jobs"):
        if item.get("isListed") is False:
            continue
        locations = [optional_text(location) for location in [
            item.get("location"), *[entry.get("location") for entry in item.get("secondaryLocations") or []]
        ]]
        yield Listing(
            identifier(item["id"]) if item.get("id") is not None else url_key(item["jobUrl"]), item["title"], employer,
            " | ".join(dict.fromkeys(filter(None, locations))),
            item.get("descriptionPlain") or plain(item.get("descriptionHtml")), item["jobUrl"],
            item.get("employmentType") or "", item.get("applyUrl") or "",
        )


def adzuna(payload):
    for item in sequence(payload, "results"):
        yield Listing(
            identifier(item["id"]), plain(item["title"]), (item.get("company") or {}).get("display_name") or "Adzuna employer",
            optional_text((item.get("location") or {}).get("display_name")), plain(item.get("description")),
            item["redirect_url"],
        )


def collect_adzuna(settings, get):
    app_id, app_key = os.getenv("ADZUNA_APP_ID"), os.getenv("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        return SourceResult("adzuna", scope="failed", detail="Adzuna credentials are unavailable.")
    terms = {"working-student": "Werkstudent", "internship": "Praktikum"}
    location = (settings["locations"] or [""])[0]
    listings = []
    problems = []
    completed = 0
    for role in settings["roles"]:
        query = urlencode({
            "app_id": app_id, "app_key": app_key,
            "what": terms[role], "where": "München" if location == "Munich" else location,
            "distance": 35, "results_per_page": 50,
        })
        try:
            page = tuple(adzuna(json.loads(get(f"https://api.adzuna.com/v1/api/jobs/de/search/1?{query}"))))
            validate(page)
            listings.extend(page)
            completed += 1
        except FETCH_ERRORS as error:
            problems.append(f"{terms[role]}: {error_detail(error)}")
    if not completed:
        return SourceResult("adzuna", scope="failed", detail=" ".join(problems) or "No search roles enabled.")
    detail = "First page per role around the first search location. Results include excerpts and Adzuna links."
    return SourceResult("adzuna", tuple(listings), "limited", " ".join([detail, *problems]))


def validate(listings):
    for item in listings:
        for field in (item.external_id, item.title, item.employer, item.location, item.description, item.type_hint):
            if not isinstance(field, str):
                raise SourceError("A job record contained an invalid text field.")
        if (
            not item.external_id.strip() or not item.title.strip()
            or not valid_url(item.url) or (item.apply_url and not valid_url(item.apply_url))
        ):
            raise SourceError("A job record was missing its ID, title, or valid URL.")


FETCH_ERRORS = (OSError, HTTPException, ValueError, LookupError, TypeError, AttributeError, ET.ParseError, SourceError)


def error_detail(error):
    if isinstance(error, SourceError):
        return str(error)
    if isinstance(error, HTTPError):
        return f"Provider returned HTTP {error.code}."
    if isinstance(error, (OSError, URLError)):
        return "Provider could not be reached."
    return "Provider returned an unreadable response."


def collect(board_id, settings, get=fetch):
    if board_id == "adzuna":
        return collect_adzuna(settings, get)
    try:
        if board_id == "tum-rss":
            listings = tuple(tum_rss(get(TUM_RSS_URL)))
            validate(listings)
            return SourceResult(
                board_id, listings, "limited",
                "TUM Job Portal for Students & Alumni. This feed is a snapshot of published listings.",
            )
        if not BOARD_ID.fullmatch(board_id):
            raise SourceError("The job board identifier is invalid.")
        provider, board = board_id.split(":", 1)
        employer = EMPLOYERS.get(board.lower(), board)
        if provider == "greenhouse":
            payload = get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true")
            records = greenhouse(json.loads(payload), employer)
        elif provider == "personio":
            return collect_personio(board_id, board, employer, get)
        elif provider in {"lever", "lever-eu"}:
            host = "api.eu.lever.co" if provider == "lever-eu" else "api.lever.co"
            records = lever(json.loads(get(f"https://{host}/v0/postings/{board}?mode=json")), employer)
        elif provider == "smartrecruiters":
            from .enterprise_smart import collect_smartrecruiters

            return collect_smartrecruiters(board_id, board, employer, settings, get)
        elif provider == "enterprise":
            from .enterprise_direct import collect_direct

            return collect_direct(board_id, board, employer, settings, get)
        else:
            records = ashby(json.loads(get(f"https://api.ashbyhq.com/posting-api/job-board/{board}")), employer)
        listings = tuple(records)
        validate(listings)
        return SourceResult(board_id, listings)
    except FETCH_ERRORS as error:
        return SourceResult(board_id, scope="failed", detail=error_detail(error))


def configured_sources(settings):
    boards = list(settings["boards"])
    if not settings.get("demo") and os.getenv("ADZUNA_APP_ID") and os.getenv("ADZUNA_APP_KEY"):
        boards.append("adzuna")
    return boards
