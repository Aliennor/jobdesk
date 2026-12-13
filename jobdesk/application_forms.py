"""Read and cache upload requirements from supported public application forms."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
from urllib.parse import urlsplit, urlunsplit

from . import form_fields
from .source_quality import CLOSURE, _posting_for, _posting_page, _request_posting


CACHE_LIFETIME = timedelta(hours=24)
RECHECK_UNAVAILABLE_AFTER = timedelta(minutes=30)


def application_target(job):
    target = _posting_for(job)
    if target is None or target.provider not in {
        "personio", "lever", "lever-eu", "ashby", "greenhouse", "employer",
    }:
        return None
    suffix = {
        "personio": "/apply", "lever": "/apply", "lever-eu": "/apply", "ashby": "/application",
    }.get(target.provider)
    if suffix and not target.application:
        parts = urlsplit(target.url)
        target = replace(target, url=urlunsplit(parts._replace(path=parts.path.rstrip("/") + suffix)),
                         application=True)
    return target


def cached_form(db, job):
    target = application_target(job)
    if target is None:
        return None
    row = db.execute("""
        SELECT url, title, checked_at, attempted_at, state, fields
        FROM application_form_checks
        WHERE url = ? AND title = ?
          AND job_id IN (SELECT old_id FROM job_redirects WHERE job_id = ? UNION ALL SELECT ?)
        ORDER BY attempted_at DESC LIMIT 1
    """, (target.url, target.title or job["title"], job["id"], job["id"])).fetchone()
    if row is None:
        return None
    age = datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"])
    return dict(row) | {"fields": json.loads(row["fields"]), "stale": age >= CACHE_LIFETIME}


def check_application_form(store, job, *, refresh=False):
    target = application_target(job)
    if target is None:
        return None
    title = target.title or job["title"]
    attempted = datetime.now(timezone.utc)
    with store.connection() as db:
        cached = cached_form(db, job)
    if cached and not refresh:
        age = attempted - datetime.fromisoformat(cached["attempted_at"])
        lifetime = CACHE_LIFETIME if cached["state"] == "checked" else RECHECK_UNAVAILABLE_AFTER
        if age < lifetime:
            return cached

    # No redirects, cookies, or applicant data. The posting helper bounds reads and validates hosts.
    state = "unavailable"
    fields = []
    try:
        status, html = _request_posting(target)
        if status == 200:
            state = "undetermined"
            page = _posting_page(target, html)
            if not any(CLOSURE.fullmatch(text) for _, text in page.headings):
                localized = bool(target.provider == "personio" and page.canonical and page.personio_application)
                fields = form_fields.parse_upload_fields(html, title, allow_localized=localized)
            state = "checked" if fields else "undetermined"
        elif status in {404, 410}:
            state = "undetermined"
    except (OSError, HTTPException, LookupError, ValueError, RecursionError, AssertionError):
        pass

    stamp = attempted.isoformat()
    with store.connection(write=True) as db:
        prior = cached_form(db, job)
        if prior and prior["attempted_at"] > stamp:
            return prior
        checked_at = stamp
        if state == "unavailable" and prior and prior["fields"]:
            checked_at, fields = prior["checked_at"], prior["fields"]
        db.execute("""
            INSERT OR REPLACE INTO application_form_checks
                (job_id, url, title, checked_at, attempted_at, state, fields)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (job["id"], target.url, title, checked_at, stamp, state, json.dumps(fields, ensure_ascii=False)))
        return cached_form(db, job)


def upload_evidence(form):
    """Summarize named upload slots without inferring requirements from absent fields."""
    result = {}
    for field in form["fields"] if form else ():
        kind = field["kind"]
        if kind not in result:
            result[kind] = (field["status"], field["label"])
            continue
        status, label = result[kind]
        evidence = " · ".join(dict.fromkeys((label, field["label"])))
        statuses = {status, field["status"]}
        summary = "required" if "required" in statuses else status if len(statuses) == 1 else "unknown"
        result[kind] = (summary, evidence)
    return result
