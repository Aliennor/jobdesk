"""Local review digest, recoverable SQLite snapshots, and scan recovery."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import fcntl
import logging
import os
import re
import shutil
import sqlite3
from uuid import uuid4

from flask import Blueprint, flash, redirect, render_template, url_for

from .activity import activity_lock_path, lock_is_held, scan_runs_with_state
from .assessment import rank_assessed
from .matching import ROLE_LABELS, classify
from .quality import latest_feedback
from .source_quality import posting_statuses
from .store import FOLLOW_UP_STAGES, now

LOG = logging.getLogger(__name__)
BACKUP_INTERVAL = timedelta(days=1)
BACKUP_RETENTION = 7
FRESH_WINDOW = timedelta(days=7)
BACKUP_STAMP = "%Y%m%dT%H%M%S%fZ"
BACKUP_NAME = re.compile(r"workspace-(\d{8}T\d{12}Z)-[0-9a-f]{32}\.sqlite3")


class ScanConflict(ValueError):
    """The requested scan cannot be set aside in its current state."""


@contextmanager
def _exclusive_lock(path):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _backup_files(directory):
    backups = []
    for path in directory.glob("workspace-*.sqlite3"):
        match = BACKUP_NAME.fullmatch(path.name)
        if match and not path.is_symlink() and path.is_file():
            try:
                stamp = datetime.strptime(match[1], BACKUP_STAMP).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            backups.append((stamp, path))
    return sorted(backups, reverse=True)


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_snapshot(store, path):
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    with store.connection() as source, closing(sqlite3.connect(path)) as snapshot:
        source.backup(snapshot)
        if snapshot.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
            raise sqlite3.DatabaseError("Backup could not be converted to a standalone file.")
    # Read the resulting standalone file without using any SQLite sidecar files.
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as snapshot:
        if (snapshot.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or snapshot.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise sqlite3.DatabaseError("Backup verification failed.")
    _sync(path)


def create_backup(store, *, only_if_due=False):
    """Publish a verified snapshot, or return None when locked or not yet due."""
    directory = store.directory / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    with _exclusive_lock(directory / "backup.lock") as acquired:
        if not acquired:
            return None
        backups = _backup_files(directory)
        if only_if_due and backups and datetime.now(timezone.utc) < backups[0][0] + BACKUP_INTERVAL:
            return None

        failure = directory / ".last-failure"
        staging = directory / ".pending"
        candidate = staging / "workspace.sqlite3"
        try:
            # A process crash may leave its staging directory behind.
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(mode=0o700)
            try:
                _write_snapshot(store, candidate)
                stamp = datetime.now(timezone.utc).strftime(BACKUP_STAMP)
                path = directory / f"workspace-{stamp}-{uuid4().hex}.sqlite3"
                candidate.replace(path)
                _sync(directory)
            finally:
                shutil.rmtree(staging)

            for _, old in backups[BACKUP_RETENTION - 1:]:
                old.unlink(missing_ok=True)
            failure.unlink(missing_ok=True)
        except (OSError, sqlite3.Error):
            try:
                failure.touch(mode=0o600)
            except OSError:
                LOG.exception("Could not record the failed backup attempt")
            raise
        return path


def backup_status(store):
    directory = store.directory / "backups"
    try:
        backups = _backup_files(directory)
        try:
            failed_at = datetime.fromtimestamp((directory / ".last-failure").stat().st_mtime, timezone.utc)
        except FileNotFoundError:
            failed_at = None
    except OSError:
        return {"directory": directory, "unavailable": True}
    stamp, latest = backups[0] if backups else (None, None)
    return {
        "directory": directory,
        "latest": latest,
        "verified_at": stamp.isoformat() if stamp else None,
        "failed_at": failed_at.isoformat() if failed_at else None,
    }


def schedule_backups(store, stop, *, tick_seconds=3600):
    while not stop.is_set():
        try:
            create_backup(store, only_if_due=True)
        except (OSError, sqlite3.Error):
            LOG.exception("Automatic workspace backup failed")
        stop.wait(tick_seconds)


def set_aside_scan(store, scan_id):
    """Close the current interrupted checkpoint without removing its history."""
    with _exclusive_lock(store.directory / "scan.lock") as acquired:
        if not acquired:
            raise ScanConflict("A scan is running. Wait for it to stop and reload the digest.")
        with store.connection(write=True) as db:
            run = db.execute("""
                SELECT s.id, s.status, s.monitor_id, c.scan_id IS NOT NULL AS has_checkpoint
                FROM scans AS s LEFT JOIN scan_checkpoints AS c ON c.scan_id = s.id
                ORDER BY s.id DESC LIMIT 1
            """).fetchone()
            if run is None or run["id"] != scan_id or run["status"] != "running" or not run["has_checkpoint"]:
                raise ScanConflict("This checkpoint is no longer current. Reload the digest for the latest scan.")
            monitor_id = run["monitor_id"]
            if monitor_id is not None and lock_is_held(activity_lock_path(store, "scan", monitor_id)):
                raise ScanConflict("A scan is running. Wait for it to stop and reload the digest.")
            db.execute("""
                UPDATE scans SET status = 'interrupted', finished_at = ?,
                    detail = 'Set aside by the applicant.' || CASE WHEN detail = '' THEN '' ELSE ' ' || detail END
                WHERE id = ?
            """, (now(), scan_id))


def _role(job):
    return job["role_override"] or classify(job["title"], job["type_hint"])


def _review_digest(store):
    jobs = store.all_jobs()
    settings = store.settings()
    profile = store.profile()
    feedback = latest_feedback(store)
    cutoff = datetime.now(timezone.utc) - FRESH_WINDOW
    review = [job for job in jobs if job["status"] in {"new", "saved"}
              and feedback.get(job["id"], {}).get("decision") != "skip"]
    postings = posting_statuses(store, review)
    review = [job for job in review if (postings.get(job["id"]) or {}).get("state") != "closed"]
    inbox = store.inbox(settings, profile["facts"], jobs=review)
    grouped = {role: [] for role in (*ROLE_LABELS, "")}
    for job in rank_assessed(inbox, profile, settings["locations"]):
        if (job["role"] in ROLE_LABELS and job["assessment"]["strong"] and not job["has_draft"]
                and datetime.fromisoformat(job["created_at"]) >= cutoff):
            grouped[job["role"]].append(job)

    for job in sorted(review, key=lambda job: job["id"], reverse=True):
        if job["has_draft"]:
            grouped[_role(job)].append(job)

    today = date.today().isoformat()
    due = [job | {"role": _role(job)} for job in jobs if job["status"] in FOLLOW_UP_STAGES
           and job["follow_up"] and job["follow_up"] <= today]
    due.sort(key=lambda job: (job["follow_up"], job["id"]))
    return grouped, due


def create_operations_blueprint(store):
    operations = Blueprint("operations", __name__, url_prefix="/operations")

    @operations.get("")
    def index():
        grouped, due = _review_digest(store)
        latest_scan = scan_runs_with_state(store, limit=1)
        return render_template(
            "operations.html", grouped=grouped, due=due, fresh_days=FRESH_WINDOW.days,
            backup=backup_status(store), backup_retention=BACKUP_RETENTION,
            latest_scan=latest_scan[0] if latest_scan else None,
        )

    @operations.post("/backup")
    def backup():
        try:
            path = create_backup(store)
        except (OSError, sqlite3.Error):
            LOG.exception("Manual workspace backup failed")
            flash("Backup could not finish. Check the local service log for details.", "error")
        else:
            flash("Backup created and verified." if path else "A backup is already in progress.")
        return redirect(url_for("operations.index", _anchor="backups"), code=303)

    @operations.post("/scans/<int:scan_id>/set-aside")
    def set_aside(scan_id):
        try:
            set_aside_scan(store, scan_id)
        except ScanConflict as error:
            flash(str(error), "error")
            return index(), 409
        flash("Scan set aside. Your saved listings, drafts, and source checks are available.")
        return redirect(url_for("operations.index", _anchor="scan-recovery"), code=303)

    return operations
