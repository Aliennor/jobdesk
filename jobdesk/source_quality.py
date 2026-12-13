"""Recent source attribution and explicit checks of public posting links."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
from http.client import HTTPException
import json
import re
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .matching import ROLE_LABELS, fold, match
from .sources import BOARD_ID, EMPLOYERS, EXPANDED_BOARDS, configured_sources, valid_url
from .store import DEFAULT_SETTINGS


COVERAGE_DAYS = 30
CHECK_BATCH = 4
QUEUE_PAGE_SIZE = 30
HTTP_TIMEOUT = 3
MAX_PAGE_BYTES = 512 * 1024
CACHE_LIFETIME = {
    "live": timedelta(hours=24),
    "closed": timedelta(hours=24),
    "unresolved": timedelta(hours=1),
}
RECOMMENDATIONS = {
    "personio:nunatak": (
        "The public feed included a Munich Data & AI internship.",
        "https://www.nunatak.com/karriere/arbeiten-bei-nunatak",
        "https://nunatak.jobs.personio.de/xml?language=en",
    ),
    "personio:tngtech": (
        "The public feed included a Robotics and AI internship in Munich.",
        "https://www.website.aws.tngtech.com/en/careers/entry-opportunities/",
        "https://tngtech.jobs.personio.de/xml?language=en",
    ),
    "greenhouse:agilerobotsse": (
        "The public feed included Munich internships in robot learning and robotics data collection.",
        "https://www.agile-robots.com/en/career/",
        "https://boards-api.greenhouse.io/v1/boards/agilerobotsse/jobs",
    ),
}
CAREER_PORTALS = {
    "Google": "https://www.google.com/about/careers/applications/jobs/results/?q=internship",
    "Microsoft": "https://careers.microsoft.com/v2/global/en/universityinternship",
    "Apple": "https://jobs.apple.com/en-us/search?location=germany-DEU&team=internships-STDNT-INTRN",
    "NVIDIA": "https://www.nvidia.com/en-eu/about-nvidia/careers/university-recruiting-new/",
    "Siemens": "https://www.siemens.com/de-de/company/jobs/early-careers/",
    "BMW Group": "https://www.bmwgroup.jobs/de/en/jobfinder.html",
    "SAP": "https://jobs.sap.com/en/students-and-graduates/students/internships/",
}


def linkedin_searches(europe_internships):
    local = "Munich, Bavaria, Germany"
    targets = {"Working student · Munich": ("Werkstudent", local),
               "Internship · Europe" if europe_internships else "Internship · Munich": (
                   "Internship", "Europe" if europe_internships else local,
               )}
    searches = {}
    for label, (role, location) in targets.items():
        searches[label] = [
            (track, "https://www.linkedin.com/jobs/search/?" + urlencode({
                "keywords": f"{role} {track}" if role == "Werkstudent" else f"{track} {role}",
                "location": location,
            }))
            for track in ("Software Engineering", "Data Engineering", "Machine Learning")
        ]
    return searches

CHECK_SCHEMA = """
    CREATE TABLE IF NOT EXISTS posting_checks (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id), fingerprint TEXT NOT NULL,
        state TEXT NOT NULL, detail TEXT NOT NULL, checked_at TEXT NOT NULL
    )
"""


def source_coverage(store, settings, *, current_time=None):
    """Attribute each recent matching canonical job once per source."""
    cutoff = ((current_time or datetime.now(timezone.utc)) - timedelta(days=COVERAGE_DAYS)).isoformat()
    enabled = dict.fromkeys(configured_sources(settings))
    manual_roles = {label: role for role, label in ROLE_LABELS.items()}
    matched = defaultdict(set)
    tracked = set()
    with store.connection() as db:
        db.execute("BEGIN")
        latest = {row["source"]: dict(row) for row in db.execute("""
            SELECT ss.*, s.started_at FROM scan_sources AS ss
            JOIN (SELECT source, MAX(scan_id) AS scan_id FROM scan_sources GROUP BY source) AS last
                USING (source, scan_id)
            JOIN scans AS s ON s.id = ss.scan_id
            WHERE ss.source <> 'manual'
            ORDER BY ss.source
        """)}
        for listing in db.execute("""
            SELECT l.source, l.title, l.description, l.location, l.type_hint,
                   j.id AS job_id,
                   (SELECT m.type_hint FROM listings AS m
                    WHERE m.job_id = j.id AND m.source = 'manual'
                    ORDER BY m.active DESC, m.last_seen DESC, m.rowid LIMIT 1) AS manual_type,
                   j.status <> 'new' OR EXISTS(SELECT 1 FROM drafts WHERE job_id = j.id)
                       OR EXISTS(SELECT 1 FROM application_events WHERE job_id = j.id) AS tracked
            FROM listings AS l
            LEFT JOIN job_redirects AS r ON r.old_id = l.job_id
            JOIN jobs AS j ON j.id = COALESCE(r.job_id, l.job_id)
            WHERE l.active = 1 AND l.last_seen >= ? AND l.source <> 'manual'
            ORDER BY l.source
        """, (cutoff,)):
            listing = dict(listing)
            listing["role_override"] = manual_roles.get(listing["manual_type"], "")
            if match(listing, settings):
                matched[listing["source"]].add(listing["job_id"])
                if listing["tracked"]:
                    tracked.add(listing["job_id"])

    enabled_count = Counter(job_id for source in enabled for job_id in matched[source])
    rows = []
    for source in dict.fromkeys([*enabled, *latest, *matched]):
        job_ids = matched[source]
        shared = sum(enabled_count[job_id] > (source in enabled) for job_id in job_ids)
        rows.append({
            "id": source, "enabled": source in enabled, "matches": len(job_ids),
            "unique": len(job_ids) - shared, "shared": shared,
            "tracked": len(job_ids & tracked), "latest": latest.get(source),
        })
    return rows


SLUG = r"[A-Za-z0-9_-]{1,100}"
DNS_SLUG = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
UUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
LEVER_HOSTS = {"jobs.lever.co": "lever", "jobs.eu.lever.co": "lever-eu"}
PERSONIO_HOST = re.compile(rf"({DNS_SLUG})\.jobs\.personio\.(?:de|com)")
EMPLOYER_POSTINGS = {
    ("connic.co", "/careers/working-student-software-engineering"): "Working Student Software Engineering",
    ("www.avelios.com", "/careers/working-student-machine-learning-all-genders"):
        "Working Student Machine Learning (all genders)",
}
BOARD_PATHS = {
    "greenhouse": re.compile(rf"/({SLUG})/jobs/([0-9]{{1,20}})/?"),
    "personio": re.compile(r"/job/([0-9]{1,20})(/apply)?/?"),
    "lever": re.compile(rf"/({SLUG})/({UUID})(/apply)?/?"),
    "ashby": re.compile(rf"/({SLUG})/({UUID})(/application)?/?"),
    "tum-rss": re.compile(r"/show/([0-9]{1,20})/?"),
}


@dataclass(frozen=True)
class PublicPosting:
    url: str
    provider: str
    board: str
    external_id: str
    application: bool = False
    title: str = ""

    @property
    def identity(self):
        return (self.provider, self.board.casefold(), self.external_id.casefold())


def public_posting(url):
    """Rebuild a public path using only provider identifiers and a known locale."""
    if not valid_url(url):
        return None
    parts = urlsplit(url)
    host = parts.hostname
    if parts.scheme != "https" or parts.netloc.lower() != host:
        return None
    path = parts.path
    query = ""
    application = False
    title = EMPLOYER_POSTINGS.get((host, path.rstrip("/")), "")
    if title:
        provider, board, external_id = "employer", host, path.rstrip("/")
        application = True
    elif host in {"www.amazon.jobs", "amazon.jobs"} and (found := re.fullmatch(r"/[a-z]{2}/jobs/(\d{1,20})(?:/[^/]+)?/?", path)):
        provider, board, external_id = "enterprise", "amazon", found[1]
    elif host == "jobs.smartrecruiters.com" and (found := re.fullmatch(rf"/({SLUG})/(\d{{8,20}})(?:-[^/]+)?/?", path)):
        provider, board, external_id = "smartrecruiters", found[1], found[2]
    elif host == "jobs.sap.com" and (found := re.fullmatch(r"/(?:en/jobs|de/stellen)/(\d{8,20})(?:/[^/]+)?/?", path)):
        provider, board, external_id = "smartrecruiters", "SAPITBusinessSysteme", found[1]
    elif host == "careers.celonis.com" and path == "/join-us/open-positions/job-detail":
        job_ids = parse_qs(parts.query).get("jobId", ())
        if len(job_ids) != 1 or not re.fullmatch(r"[0-9]{1,20}", job_ids[0]):
            return None
        provider, board, external_id = "greenhouse", "celonis", job_ids[0]
        query = "jobId=" + external_id
    elif host in GREENHOUSE_HOSTS and (found := BOARD_PATHS["greenhouse"].fullmatch(path)):
        provider, (board, external_id) = "greenhouse", found.groups()
    elif (tenant := PERSONIO_HOST.fullmatch(host)) and (found := BOARD_PATHS["personio"].fullmatch(path)):
        provider, board = "personio", tenant[1]
        external_id, application = found.groups()
        languages = parse_qs(parts.query).get("language", ())
        if len(languages) == 1 and languages[0] in {"de", "en"}:
            query = "language=" + languages[0]
    elif host in LEVER_HOSTS and (found := BOARD_PATHS["lever"].fullmatch(path)):
        provider = LEVER_HOSTS[host]
        board, external_id, application = found.groups()
    elif host == "jobs.ashbyhq.com" and (found := BOARD_PATHS["ashby"].fullmatch(path)):
        provider = "ashby"
        board, external_id, application = found.groups()
    elif host == "jobportal.community.tum.de" and (found := BOARD_PATHS["tum-rss"].fullmatch(path)):
        provider, board, external_id = "tum-rss", "", found[1]
    else:
        return None
    return PublicPosting(
        urlunsplit(("https", host, path.rstrip("/"), query, "")),
        provider, board, external_id, bool(application), title,
    )


def _posting_for(job):
    posting = public_posting(job.get("url"))
    application = public_posting(job.get("apply_url"))
    if posting is not None and application is not None and posting.identity != application.identity:
        application = None
    return next((target for target in (application, posting) if _supports_target(job, target)), None)


def _supports_target(job, target):
    if target is None:
        return False
    source = job["source"]
    if source == "manual" or source == target.provider == "tum-rss":
        return True
    if not BOARD_ID.fullmatch(source):
        return False
    provider, board = source.casefold().split(":")
    if (provider, board) != target.identity[:2]:
        return False
    external_id = job.get("external_id", "")
    # SmartRecruiters publishes a numeric posting slug for a separate API record UUID.
    if provider == "smartrecruiters" and re.fullmatch(UUID, external_id):
        return True
    return not re.fullmatch(rf"[0-9]{{1,20}}|{UUID}", external_id) or external_id.casefold() == target.identity[2]


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request_posting(target):
    opener = build_opener(ProxyHandler({}), NoRedirects())
    request = Request(target.url, headers={"User-Agent": "Jobdesk/0.1 (posting confirmation)", "Accept": "text/html"})
    deadline = monotonic() + HTTP_TIMEOUT
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT) as response:
            if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
                return response.status, ""
            body = bytearray()
            while len(body) <= MAX_PAGE_BYTES:
                if monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(64 * 1024, MAX_PAGE_BYTES + 1 - len(body)))
                if not chunk:
                    return response.status, body.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
                body.extend(chunk)
            return response.status, ""
    except HTTPError as error:
        error.close()
        return error.code, ""


CLOSURE = re.compile(
    r"(?:(?:this|the) (?:job(?: posting)?|position|vacancy) (?:is (?:no longer available|closed|filled)"
    r"|has (?:expired|been (?:closed|filled|removed)))|"
    r"we are no longer (?:accepting|taking) applications for this (?:job|position)|"
    r"dies(?:e stelle|es stellenangebot) (?:ist nicht mehr verfugbar|wurde (?:besetzt|entfernt)))"
    r"[.!]?"
)
APPLICATION_HEADING = {
    "apply for this job", "apply for this role", "your application", "auf diese stelle bewerben", "deine bewerbung",
    "ihre bewerbung",
}


class PostingPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []
        self.headings = []
        self.canonical = ""
        self.form = False
        self.personio_application = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"title", "h1", "h2", "h3", "p", "span"}:
            if len(self.elements) >= 32:
                raise ValueError("Posting page exceeds the supported nesting depth.")
            self.elements.append((tag, []))
        if tag == "link" and (attrs.get("rel") or "").lower() == "canonical":
            self.canonical = attrs.get("href") or ""
        if tag == "form":
            self.form = True
        if tag == "h2" and attrs.get("data-test-id") == "application-header":
            self.personio_application = True

    def handle_endtag(self, tag):
        if not self.elements or self.elements[-1][0] != tag:
            return
        _, parts = self.elements.pop()
        value = fold(" ".join("".join(parts).split()))
        if tag in {"title", "h1", "h2", "h3"} or CLOSURE.fullmatch(value):
            self.headings.append((tag, value))

    def handle_data(self, data):
        for _, parts in self.elements:
            parts.append(data)


def _posting_page(target, body):
    page = PostingPage()
    try:
        page.feed(body)
        page.close()
    except (AssertionError, ValueError):
        raise ValueError("The provider returned an unreadable page.") from None
    if page.canonical:
        try:
            location = urljoin(target.url, page.canonical)
            if location.startswith("http://"):
                location = "https://" + location[7:]
            canonical = public_posting(location)
        except ValueError:
            canonical = None
        if canonical is None or canonical.identity != target.identity:
            raise ValueError("The provider returned a different page.")
    return page


def _check_posting(target, title):
    try:
        status, body = _request_posting(target)
    except (OSError, HTTPException, LookupError, ValueError):
        return "unresolved", "The provider could not be reached or returned an unreadable page."
    if status in {404, 410}:
        return "closed", f"The official posting path returned HTTP {status}."
    if 300 <= status < 400:
        return "unresolved", "The provider redirected the posting."
    if status != 200:
        return "unresolved", f"The provider returned HTTP {status}."
    try:
        page = _posting_page(target, body)
    except ValueError as error:
        return "unresolved", str(error)
    if any(CLOSURE.fullmatch(text) for _, text in page.headings):
        return "closed", "The official page says the posting is no longer available."
    expected = fold(" ".join((target.title or title).split()))
    matching_title = expected and any(text == expected for tag, text in page.headings if tag in {"h1", "h2", "h3"})
    application_heading = any(text in APPLICATION_HEADING for _, text in page.headings)
    has_application = page.form or application_heading
    if target.provider == "employer":
        has_application = page.form and application_heading
    localized_application = (
        target.provider == "personio" and target.application and page.canonical
        and page.form and page.personio_application and any(tag == "h1" and text for tag, text in page.headings)
    )
    if localized_application or (matching_title and (not target.application or has_application)):
        detail = ("The official application page shows this role." if target.application
                  else "The official posting page shows this role.")
        return "live", detail
    return "unresolved", "The provider returned a page without recognizable evidence for this posting."


def _fingerprint(job):
    payload = [job.get(key) for key in ("source", "external_id", "url", "apply_url", "title")]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _posting_cache(store, jobs):
    ids = [job["id"] for job in jobs]
    if not ids:
        return {}
    with store.connection() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'posting_checks'").fetchone() is None:
            return {}
        if len(ids) == 1:
            rows = db.execute("SELECT * FROM posting_checks WHERE job_id = ?", ids)
        else:
            rows = db.execute("SELECT * FROM posting_checks")
        return {row["job_id"]: dict(row) for row in rows}


def _cached_status(job, row, current_time):
    if row and row["fingerprint"] == _fingerprint(job):
        expires = datetime.fromisoformat(row["checked_at"]) + CACHE_LIFETIME[row["state"]]
        if expires > current_time:
            return {key: row[key] for key in ("state", "detail", "checked_at")}
    return None


def posting_status(store, job):
    """Read the current cached result for the listing shown in the workspace."""
    if _posting_for(job) is None:
        return _unverified_status()
    return posting_statuses(store, [job])[job["id"]]


def posting_statuses(store, jobs):
    """Read fresh cached confirmations for a collection of jobs without checking links."""
    jobs = list(jobs)
    rows = _posting_cache(store, jobs)
    current_time = datetime.now(timezone.utc)
    return {job["id"]: _cached_status(job, rows.get(job["id"]), current_time) for job in jobs}


def _unverified_status():
    return {"state": "unverified", "detail": "This link has no supported public posting path.", "checked_at": None}


def _check_job(store, job):
    target = _posting_for(job)
    if target is None or posting_status(store, job) is not None:
        return False
    state, detail = _check_posting(target, job["title"])
    if job.get("apply_url") and target != public_posting(job["apply_url"]):
        detail = "Checked the official listing link. The separate application link is unverified. " + detail
    with store.connection(write=True) as db:
        db.execute("""
            INSERT INTO posting_checks VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET fingerprint = excluded.fingerprint,
                state = excluded.state, detail = excluded.detail, checked_at = excluded.checked_at
        """, (job["id"], _fingerprint(job), state, detail, datetime.now(timezone.utc).isoformat()))
    return True


def _queue(store):
    review_ids = store.waiting_review_ids()
    jobs = sorted((job for job in store.all_jobs() if job["id"] in review_ids),
                  key=lambda job: (job["status"] != "saved", -job["id"]))
    statuses = posting_statuses(store, jobs)
    return [(job, statuses[job["id"]] if _posting_for(job) else _unverified_status()) for job in jobs]


def _enable_sources(store, sources):
    with store.connection(write=True) as db:
        row = db.execute("SELECT value FROM preferences WHERE key = 'search'").fetchone()
        saved = json.loads(row["value"]) if row else {}
        boards = saved.get("boards", DEFAULT_SETTINGS["boards"])
        enabled = {board.casefold() for board in boards}
        pending = [source for source in sources if source.casefold() not in enabled]
        if not pending:
            return
        if len(boards) + len(pending) > 50:
            raise ValueError("The added sources would exceed 50 boards. Remove unused boards in Preferences first.")
        saved["boards"] = [*boards, *pending]
        db.execute("""
            INSERT INTO preferences VALUES ('search', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (json.dumps(saved, ensure_ascii=False),))


def create_source_quality_blueprint(store):
    with store.connection(write=True) as db:
        db.execute(CHECK_SCHEMA)
    blueprint = Blueprint("source_quality", __name__, url_prefix="/sources")
    check_lock = Lock()

    @blueprint.get("")
    def index():
        settings = store.settings()
        boards = {board.casefold() for board in settings["boards"]}
        queue = _queue(store)
        page = max(1, min(request.args.get("page", 1, type=int),
                          (len(queue) + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE))
        start = (page - 1) * QUEUE_PAGE_SIZE
        return render_template(
            "source_quality.html", coverage=source_coverage(store, settings), coverage_days=COVERAGE_DAYS,
            recommendations=RECOMMENDATIONS, board_names=EMPLOYERS, boards=boards,
            linkedin_searches=linkedin_searches(settings["internship_region"] == "europe"),
            career_portals=CAREER_PORTALS, configured_count=len(configured_sources(settings)),
            internship_region=settings["internship_region"],
            expanded_missing=sum(source.casefold() not in boards for source in EXPANDED_BOARDS),
            queue=queue[start:start + QUEUE_PAGE_SIZE], queue_count=len(queue),
            pending=sum(status is None for _, status in queue), batch=CHECK_BATCH,
            queue_page=page, has_next=start + QUEUE_PAGE_SIZE < len(queue),
        )

    @blueprint.post("/enable")
    def enable():
        sources = request.form.getlist("source")
        if len(sources) != 1 or sources[0] not in RECOMMENDATIONS:
            abort(400)
        try:
            _enable_sources(store, sources)
        except ValueError as error:
            flash(str(error), "error")
        else:
            flash("Source enabled for future scans.")
        return redirect(url_for(".index", _anchor="recommended-sources"), code=303)

    @blueprint.post("/enable-expanded")
    def enable_expanded():
        try:
            _enable_sources(store, EXPANDED_BOARDS)
        except ValueError as error:
            flash(str(error), "error")
        else:
            flash("Expanded employer feeds enabled for future scans.")
        return redirect(url_for(".index", _anchor="recommended-sources"), code=303)

    @blueprint.post("/confirm")
    def confirm_queue():
        if not check_lock.acquire(blocking=False):
            flash("A posting check is already running.")
        else:
            try:
                pending = [job for job, status in _queue(store) if status is None][:CHECK_BATCH]
                checked = sum(_check_job(store, job) for job in pending)
                flash(f"Checked {checked} posting links." if checked else "No posting links are due for a check.")
            finally:
                check_lock.release()
        return redirect(url_for(".index", _anchor="posting-confirmation"), code=303)

    @blueprint.post("/confirm/<int:job_id>")
    def confirm_job(job_id):
        job = store.get_job(job_id)
        if job is None:
            abort(404)
        if not check_lock.acquire(blocking=False):
            flash("A posting check is already running.")
        else:
            try:
                _check_job(store, job)
            finally:
                check_lock.release()
        return redirect(url_for("job_detail", job_id=job["id"], _anchor="posting-confirmation"), code=303)

    return blueprint
