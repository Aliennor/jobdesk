"""Record draft preparation and summarize safe local pipeline activity."""

from contextlib import contextmanager
import fcntl
import logging
import sqlite3
from uuid import uuid4

from .drafting import NoProfileFacts, prepare

LOG = logging.getLogger(__name__)


def activity_lock_path(store, stage, task_id):
    return store.directory / f"{stage}-activity-{task_id}.lock"


@contextmanager
def activity_lock(store, stage):
    task_id = uuid4().hex
    lock = activity_lock_path(store, stage, task_id)
    with lock.open("xb") as handle:
        try:
            # The kernel releases the lock if the worker process exits abruptly.
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield task_id
        finally:
            lock.unlink(missing_ok=True)


def lock_is_held(path):
    try:
        with path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def prepare_tracked(store, job, profile, *, language=None, only_new=False, expected_id=None, scan_draft=None,
                    allow_model=True):
    """Record one preparation attempt around the existing versioned save."""
    job_id = job["id"]
    with activity_lock(store, "draft") as task_id:
        store.record_draft_activity(task_id, job_id, "running")
        try:
            options = {"language": language}
            if not allow_model:
                options["allow_model"] = False
            draft = prepare(job, profile, **options)
            saved = store.save_draft(job_id, draft.body, draft.method, draft.evidence, only_new=only_new,
                                     expected_id=expected_id, activity_task_id=task_id, scan_draft=scan_draft)
        except BaseException as error:
            missing_profile_scan = scan_draft[0] if scan_draft is not None and isinstance(error, NoProfileFacts) else None
            try:
                store.record_draft_activity(task_id, job_id, "failed", missing_profile_scan=missing_profile_scan)
            except sqlite3.Error:
                if missing_profile_scan is not None:
                    raise
                LOG.exception("Could not record failed preparation for job %s", job_id)
            raise
        return draft, saved


def scan_runs_with_state(store, limit=10, *, scan_id=None):
    runs = store.scan_runs(limit, scan_id=scan_id)
    for index, run in enumerate(runs):
        resumable = False
        while run["status"] == "running":
            monitor_id = run["monitor_id"]
            if monitor_id is not None and lock_is_held(activity_lock_path(store, "scan", monitor_id)):
                break
            # Completion or a replacement worker may have committed during the lock probe.
            run = store.scan_runs(limit=1, scan_id=run["id"])[0]
            if run["status"] == "running" and run["monitor_id"] == monitor_id:
                resumable = bool(run["has_checkpoint"])
                run["status"] = "interrupted"
        run["resumable"] = resumable
        runs[index] = run
    return runs


def activity_snapshot(store):
    runs = scan_runs_with_state(store, limit=1)
    scan = None
    if runs:
        run = runs[0]
        scan = {key: run[key] for key in (
            "id", "started_at", "finished_at", "status", "source_count", "resumable",
            "planned_drafts", "completed_drafts", "saved_drafts",
        )}
        scan.update(
            completed_sources=len(run["sources"]),
            listings=sum(source["returned"] for source in run["sources"]),
            matches=sum(source["eligible"] for source in run["sources"]),
            limited_sources=sum(source["scope"] == "limited" for source in run["sources"]),
            failed_sources=sum(source["scope"] == "failed" for source in run["sources"]),
        )

    drafts = store.draft_activity()
    interrupted_drafts = {
        draft["task_id"] for draft in drafts if draft["status"] == "running"
        and not lock_is_held(activity_lock_path(store, "draft", draft["task_id"]))
    }
    if interrupted_drafts:
        drafts = store.draft_activity()
    for draft in drafts:
        task_id = draft.pop("task_id")
        if draft["status"] == "running" and task_id in interrupted_drafts:
            draft["status"] = "interrupted"
    active = [draft for draft in drafts if draft["status"] == "running"]
    latest_draft = drafts[0] if drafts else None
    waiting = len(store.waiting_review_ids())
    return {
        "scan": scan,
        "active_drafts": active,
        "latest_draft": latest_draft,
        "waiting_review": waiting,
        "stations": station_states(scan, len(active), latest_draft, waiting),
    }


def station_states(scan, active_drafts, latest_draft, waiting):
    scanning = scan is not None and scan["status"] == "running"
    collecting = scanning and (scan["source_count"] is None or scan["completed_sources"] < scan["source_count"])
    discovery_status = "No scans yet"
    checks = 0
    matches = "—"
    matching_status = "No results yet"
    if scan:
        checks = scan["completed_sources"]
        matches = scan["matches"]
        discovery_status = {
            "running": "Checking sources" if collecting else "Source checks complete",
            "complete": "Source checks complete" if scan["source_count"] != 0 else "No sources configured",
            "partial": "Some checks failed",
            "failed": "Scan failed",
            "interrupted": "Scan interrupted",
        }[scan["status"]]
        if checks:
            listings = scan["listings"]
            matching_status = f"{listings} {'listing' if listings == 1 else 'listings'} checked"
            if scan["limited_sources"]:
                matching_status += ", limited coverage"
            if scan["failed_sources"] and scan["status"] == "running":
                discovery_status = "Checking sources with failures" if collecting else "Some checks failed"
        elif collecting:
            matching_status = "Waiting for the first source"

    draft_status = {
        "prepared": "Last draft prepared",
        "fallback": "Last draft prepared without the model",
        "unchanged": "Last draft left unchanged",
        "failed": "Last preparation failed",
        "interrupted": "Last preparation interrupted",
    }
    return {
        "discovery": {"mode": "active" if collecting else "idle", "value": checks,
                      "label": "Source checks saved", "status": discovery_status},
        "matching": {"mode": "idle", "value": matches,
                     "label": "Matching listings", "status": matching_status},
        "drafting": {"mode": "active" if active_drafts else "idle", "value": active_drafts,
                     "label": "Drafts in progress", "status": "Preparing cover letters" if active_drafts else
                     draft_status[latest_draft["status"]] if latest_draft else "No preparations yet"},
        "review": {"mode": "review" if waiting else "idle", "value": waiting,
                   "label": "Drafts awaiting review", "status": "Ready for your decision" if waiting else
                   "Nothing in the queue"},
    }
