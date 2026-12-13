"""Shared scheduled, CLI, and web collection pipeline."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import fcntl
import logging
import os
import sqlite3
from threading import Event, Thread

from .activity import activity_lock, prepare_tracked
from .application_forms import check_application_form
from .assessment import assess, rank_assessed
from .drafting import NO_PROFILE_FACTS_MESSAGE, NoProfileFacts
from .quality import latest_feedback
from .source_quality import posting_status
from .sources import collect, configured_sources

LOG = logging.getLogger(__name__)


def draft_ready(job, assessment, feedback, store):
    return (
        job["status"] in {"new", "saved"} and not job["has_draft"]
        and job["description"].strip() and not job["source_unconfirmed"]
        and not assessment["blocked"] and feedback.get(job["id"], {}).get("decision") != "skip"
        and (posting_status(store, job) or {}).get("state") != "closed"
    )


class Scanner:
    def __init__(self, store, collector=collect, *, allow_model=True):
        self.store = store
        self.collector = collector
        self.allow_model = allow_model

    def scan(self, trigger, *, background=False, due_at=None):
        """Return (scan ID, started here), reusing the current run on contention."""
        flags = os.O_CREAT | os.O_RDWR
        with ExitStack() as setup:
            lock = setup.enter_context(os.fdopen(os.open(self.store.directory / "scan.lock", flags, 0o600), "r+b"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                runs = self.store.scan_runs(limit=1)
                return (runs[0]["id"] if runs and runs[0]["status"] == "running" else None), False

            if due_at is not None and not self._is_due(due_at):
                return None
            monitor_id = setup.enter_context(activity_lock(self.store, "scan"))
            scan_id = self.store.resume_scan(monitor_id)
            if scan_id is None:
                settings = self.store.settings()
                sources = list(dict.fromkeys(configured_sources(settings)))
                scan_id = self.store.start_scan(trigger, monitor_id=monitor_id, settings=settings, sources=sources)
            worker_locks = setup.pop_all()
            try:
                args = scan_id, worker_locks
                if background:
                    Thread(target=self._run, args=args, daemon=True, name="jobdesk-scan").start()
                else:
                    self._run(*args)
            except BaseException:
                worker_locks.close()
                raise
        return scan_id, True

    def _run(self, scan_id, locks):
        with locks:
            try:
                self._collect(scan_id)
            except Exception:
                LOG.exception("Scan %s stopped before completion", scan_id)
                try:
                    self.store.note_scan_error(scan_id)
                except sqlite3.Error:
                    LOG.exception("Could not save the interruption notice for scan %s", scan_id)

    def _collect(self, scan_id):
        checkpoint = self.store.scan_checkpoint(scan_id)
        settings, sources = checkpoint["settings"], checkpoint["sources"]
        checked = checkpoint["checked_sources"]
        error = None
        with ThreadPoolExecutor(max_workers=4) as pool:
            requests = {pool.submit(self.collector, source, settings): source for source in sources if source not in checked}
            for request in as_completed(requests):
                try:
                    result = request.result()
                    if result.source != requests[request]:
                        raise ValueError(f"Unexpected source outcome for {requests[request]}")
                    if result.scope not in {"complete", "limited", "failed"}:
                        raise ValueError(f"Unexpected source scope for {result.source}")
                    self.store.apply_result(scan_id, result, settings)
                except Exception as failure:
                    # Keep harvesting successful checks before pausing on an unexpected source error.
                    if error is None:
                        error = failure
        if error is not None:
            raise error

        profile = self.store.profile()
        feedback = latest_feedback(self.store) if settings["auto_draft"] else {}
        if not checkpoint["plan_saved"]:
            planned = []
            if settings["auto_draft"]:
                candidates = self.store.scan_candidates(scan_id)
                if candidates:
                    ranked = rank_assessed(
                        (job for job in self.store.inbox(settings, profile["facts"], sources=sources)
                         if job["id"] in candidates), profile, settings["locations"],
                    )
                    planned = [job["id"] for job in ranked if draft_ready(job, job["assessment"], feedback, self.store)][:3]
            self.store.save_scan_plan(scan_id, planned)
            checkpoint = self.store.scan_checkpoint(scan_id)

        for entry in checkpoint["drafts"]:
            if entry["outcome"] is not None:
                continue
            position = entry["position"]
            job = self.store.get_job(entry["job_id"], facts=profile["facts"], settings=settings, sources=sources)
            if not job or not job["discoverable"] or not draft_ready(
                job, assess(job, profile, settings["locations"]), latest_feedback(self.store), self.store,
            ):
                self.store.skip_scan_draft(scan_id, position)
                continue
            try:
                prepare_tracked(
                    self.store, job, profile, only_new=True, scan_draft=(scan_id, position),
                    allow_model=self.allow_model,
                )
            except NoProfileFacts:
                break

        # Saved drafts survive an interruption before their application forms are checked.
        for entry in self.store.scan_checkpoint(scan_id)["drafts"]:
            if entry["outcome"] not in {"prepared", "fallback"}:
                continue
            job = self.store.get_job(entry["job_id"])
            if job:
                try:
                    check_application_form(self.store, job)
                except sqlite3.Error:
                    LOG.exception("Could not save the application form check for job %s", job["id"])

        self._finish(scan_id)

    def _finish(self, scan_id):
        checkpoint = self.store.scan_checkpoint(scan_id)
        scopes = list(checkpoint["checked_sources"].values())
        drafts = checkpoint["drafts"]
        detail = ""
        if not checkpoint["sources"]:
            detail = "Add an employer board in Preferences to collect jobs."
        elif checkpoint["settings"]["auto_draft"] and (
            drafts or self.store.scan_candidates(scan_id)
        ):
            drafted = sum(entry["outcome"] in {"prepared", "fallback"} for entry in drafts)
            assisted = sum(entry["method"] == "ollama" for entry in drafts)
            missing_facts = any(entry["outcome"] == "no_profile" for entry in drafts)
            if drafted or not missing_facts:
                detail = f"Prepared {drafted} cover letter{'s' if drafted != 1 else ''}."
                if assisted:
                    detail += f" Ollama assisted with {assisted}."
            if missing_facts:
                detail = " ".join(filter(None, (detail, NO_PROFILE_FACTS_MESSAGE)))
        failed = scopes.count("failed")
        status = "failed" if scopes and failed == len(scopes) else "partial" if failed else "complete"
        self.store.finish_scan(scan_id, status, detail)

    def schedule(self, stop: Event, *, tick_seconds=15):
        while not stop.is_set():
            try:
                self.scan_if_due()
            except Exception:
                LOG.exception("Automatic scan could not start")
            stop.wait(tick_seconds)

    def scan_if_due(self, *, current_time=None):
        current_time = current_time or datetime.now(timezone.utc)
        if self._is_due(current_time):
            return self.scan("scheduled", due_at=current_time)
        return None

    def _is_due(self, current_time):
        runs = self.store.scan_runs(limit=1)
        if not runs or runs[0]["status"] == "running":
            return True
        interval = timedelta(hours=self.store.settings()["scan_hours"])
        return current_time >= datetime.fromisoformat(runs[0]["finished_at"]) + interval
