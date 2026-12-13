"""SQLite storage for discovery, application history, and local profile data."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3

from .matching import DEFAULT_LOCATIONS, ROLE_LABELS, classify, match
from .sources import BOARD_ID, STARTER_BOARDS, configured_sources, listing_keys

DEFAULT_SETTINGS = {
    "locations": DEFAULT_LOCATIONS, "internship_region": "local", "roles": list(ROLE_LABELS), "keywords": [],
    "boards": STARTER_BOARDS, "scan_hours": 6, "auto_draft": False, "demo": False,
}
STATUS_LABELS = {
    "new": "New", "saved": "Saved", "applied": "Applied", "interview": "Interview",
    "offer": "Offer", "rejected": "Rejected", "withdrawn": "Withdrawn",
}
FOLLOW_UP_STAGES = {"applied", "interview", "offer"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS preferences (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cv (
    id INTEGER PRIMARY KEY CHECK (id = 1), filename TEXT NOT NULL, content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new',
    applied_on TEXT, follow_up TEXT, status_changed_at TEXT
);
CREATE TABLE IF NOT EXISTS job_urls (
    url_key TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS job_redirects (
    old_id INTEGER PRIMARY KEY REFERENCES jobs(id), job_id INTEGER NOT NULL REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS listings (
    source TEXT NOT NULL, external_id TEXT NOT NULL, job_id INTEGER NOT NULL REFERENCES jobs(id),
    title TEXT NOT NULL, employer TEXT NOT NULL, location TEXT NOT NULL, description TEXT NOT NULL,
    url TEXT NOT NULL, apply_url TEXT NOT NULL, type_hint TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, last_seen_scan_id INTEGER REFERENCES scans(id),
    misses INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (source, external_id)
);
CREATE INDEX IF NOT EXISTS listings_by_job ON listings(job_id);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), body TEXT NOT NULL,
    created_at TEXT NOT NULL, method TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS drafts_by_job ON drafts(job_id, id);
CREATE TABLE IF NOT EXISTS application_form_checks (
    job_id INTEGER NOT NULL REFERENCES jobs(id), url TEXT NOT NULL, title TEXT NOT NULL,
    checked_at TEXT NOT NULL, attempted_at TEXT NOT NULL, state TEXT NOT NULL, fields TEXT NOT NULL,
    PRIMARY KEY (job_id, url, title)
);
CREATE TABLE IF NOT EXISTS draft_activity (
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, job_id INTEGER NOT NULL REFERENCES jobs(id),
    created_at TEXT NOT NULL, status TEXT NOT NULL
        CHECK (status IN ('running', 'prepared', 'fallback', 'unchanged', 'failed'))
);
CREATE INDEX IF NOT EXISTS draft_activity_by_task ON draft_activity(task_id, id);
CREATE TABLE IF NOT EXISTS application_events (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
    status TEXT NOT NULL, created_at TEXT NOT NULL, applied_on TEXT, follow_up TEXT, note TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_job ON application_events(job_id, id);
CREATE TABLE IF NOT EXISTS fit_feedback (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), decision TEXT NOT NULL
        CHECK (decision IN ('worth-applying', 'maybe', 'skip', '')),
    edit_minutes INTEGER CHECK (edit_minutes BETWEEN 0 AND 180), created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fit_feedback_by_job ON fit_feedback(job_id, id);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
    trigger TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    source_count INTEGER, monitor_id TEXT
);
CREATE TABLE IF NOT EXISTS scan_sources (
    scan_id INTEGER NOT NULL REFERENCES scans(id), source TEXT NOT NULL,
    scope TEXT NOT NULL, returned INTEGER NOT NULL, eligible INTEGER NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY (scan_id, source)
);
CREATE INDEX IF NOT EXISTS scan_sources_latest ON scan_sources(source, scan_id);
CREATE TABLE IF NOT EXISTS scan_checkpoints (
    scan_id INTEGER PRIMARY KEY REFERENCES scans(id), settings TEXT NOT NULL, sources TEXT NOT NULL,
    plan_saved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scan_matches (
    scan_id INTEGER NOT NULL REFERENCES scan_checkpoints(scan_id), job_id INTEGER NOT NULL REFERENCES jobs(id),
    PRIMARY KEY (scan_id, job_id)
);
CREATE TABLE IF NOT EXISTS scan_drafts (
    scan_id INTEGER NOT NULL REFERENCES scan_checkpoints(scan_id), position INTEGER NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id), method TEXT,
    outcome TEXT CHECK (outcome IN ('prepared', 'fallback', 'unchanged', 'no_profile')),
    PRIMARY KEY (scan_id, position)
);
"""

JOB_WITH_HISTORY = """
    SELECT j.*, EXISTS(SELECT 1 FROM drafts WHERE job_id = j.id) AS has_draft,
           COALESCE((SELECT MAX(id) FROM application_events WHERE job_id = j.id), 0) AS revision
    FROM jobs AS j
"""
LISTINGS_WITH_CHECK = """
    SELECT l.*, ss.scan_id AS check_id, ss.scope AS check_scope, s.started_at AS check_started_at
    FROM listings AS l
    LEFT JOIN scan_sources AS ss ON ss.source = l.source AND ss.scan_id = (
        SELECT scan_id FROM scan_sources WHERE source = l.source ORDER BY scan_id DESC LIMIT 1
    )
    LEFT JOIN scans AS s ON s.id = ss.scan_id
"""


class EditConflict(ValueError):
    """A write was based on an older saved version."""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, directory=None):
        default = Path(__file__).resolve().parent.parent / ".jobdesk"
        self.directory = Path(directory or os.getenv("JOBDESK_DATA_DIR") or default).expanduser().resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / "workspace.sqlite3"
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if "last_seen_scan_id" not in {column["name"] for column in db.execute("PRAGMA table_info(listings)")}:
                db.execute("ALTER TABLE listings ADD COLUMN last_seen_scan_id INTEGER REFERENCES scans(id)")
            scan_columns = {column["name"] for column in db.execute("PRAGMA table_info(scans)")}
            if "source_count" not in scan_columns:
                db.execute("ALTER TABLE scans ADD COLUMN source_count INTEGER")
            if "monitor_id" not in scan_columns:
                db.execute("ALTER TABLE scans ADD COLUMN monitor_id TEXT")

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def settings(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM preferences WHERE key = 'search'").fetchone()
        return DEFAULT_SETTINGS | (json.loads(row["value"]) if row else {})

    def profile(self):
        with self.connection() as db:
            row = db.execute("SELECT value FROM preferences WHERE key = 'profile'").fetchone()
        return {"name": "", "facts": [], "german_cefr": ""} | (json.loads(row["value"]) if row else {})

    def save_preference(self, key, value):
        with self.connection(write=True) as db:
            db.execute(
                "INSERT INTO preferences VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def session_key(self):
        with self.connection(write=True) as db:
            db.execute("INSERT OR IGNORE INTO preferences VALUES ('session_key', ?)", (secrets.token_hex(32),))
            return db.execute("SELECT value FROM preferences WHERE key = 'session_key'").fetchone()["value"]

    def cv(self, include_content=False):
        columns = "filename, content" if include_content else "filename"
        with self.connection() as db:
            row = db.execute(f"SELECT {columns} FROM cv WHERE id = 1").fetchone()
        return dict(row) if row else None

    def save_cv(self, filename, content):
        with self.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO cv VALUES (1, ?, ?)", (filename, content))

    def remove_cv(self):
        with self.connection(write=True) as db:
            db.execute("DELETE FROM cv WHERE id = 1")

    def _upsert_listing(self, db, source, item, stamp, *, scan_id=None, partial_personio=False):
        aliases = listing_keys(source, item)
        prior = db.execute(
            "SELECT job_id, title, description, location, type_hint FROM listings WHERE source = ? AND external_id = ?",
            (source, item.external_id),
        ).fetchone()
        if partial_personio and prior:
            keep_copy = prior["description"] and not item.description
            item = replace(
                item,
                title=prior["title"] if keep_copy else item.title,
                description=item.description or prior["description"],
                location=item.location or prior["location"],
                type_hint=item.type_hint or prior["type_hint"],
            )
        identities = {prior["job_id"]} if prior else set()
        for alias in aliases:
            known = db.execute("SELECT job_id FROM job_urls WHERE url_key = ?", (alias,)).fetchone()
            if known:
                identities.add(known["job_id"])
        if identities:
            job_id = min(identities)
            for duplicate in sorted(identities - {job_id}):
                self._merge_jobs(db, job_id, duplicate)
        else:
            job_id = db.execute("INSERT INTO jobs (created_at) VALUES (?)", (stamp,)).lastrowid
        db.executemany("INSERT OR IGNORE INTO job_urls VALUES (?, ?)", [(alias, job_id) for alias in aliases])
        db.execute("""
            INSERT INTO listings (
                source, external_id, job_id, title, employer, location, description, url,
                apply_url, type_hint, first_seen, last_seen, last_seen_scan_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, external_id) DO UPDATE SET
                title = excluded.title, employer = excluded.employer, location = excluded.location,
                description = excluded.description, url = excluded.url, apply_url = excluded.apply_url,
                type_hint = excluded.type_hint, last_seen = excluded.last_seen,
                last_seen_scan_id = excluded.last_seen_scan_id, misses = 0, active = 1
        """, (source, item.external_id, job_id, item.title, item.employer, item.location, item.description,
              item.url, item.apply_url, item.type_hint, stamp, stamp, scan_id))
        return job_id, item

    @staticmethod
    def _resolve_job_id(db, job_id):
        alias = db.execute("SELECT job_id FROM job_redirects WHERE old_id = ?", (job_id,)).fetchone()
        return alias["job_id"] if alias else job_id

    @staticmethod
    def _merge_jobs(db, job_id, duplicate):
        rows = list(db.execute(JOB_WITH_HISTORY + " WHERE j.id IN (?, ?)", (job_id, duplicate)))
        latest = max(rows, key=lambda row: row["revision"])
        applied_on = min((row["applied_on"] for row in rows if row["applied_on"]), default=None)
        db.execute("""
            UPDATE jobs SET status = ?, applied_on = ?, follow_up = ?, status_changed_at = ? WHERE id = ?
        """, (latest["status"], applied_on, latest["follow_up"], latest["status_changed_at"], job_id))
        for table in ("listings", "job_urls", "drafts", "application_events", "job_redirects"):
            db.execute(f"UPDATE {table} SET job_id = ? WHERE job_id = ?", (job_id, duplicate))
        # Keep the original row so SQLite cannot reuse a linked job ID.
        db.execute("INSERT INTO job_redirects VALUES (?, ?)", (duplicate, job_id))

    def import_listing(self, item):
        with self.connection(write=True) as db:
            job_id, _ = self._upsert_listing(db, "manual", item, now())
            return job_id

    def resume_scan(self, monitor_id):
        """Claim the unfinished checkpoint after acquiring the scan lock."""
        with self.connection(write=True) as db:
            run = db.execute("""
                SELECT scans.id FROM scans JOIN scan_checkpoints ON scan_id = scans.id
                WHERE scans.status = 'running' ORDER BY scans.id DESC LIMIT 1
            """).fetchone()
            if run is None:
                return None
            db.execute("UPDATE scans SET monitor_id = ?, detail = '' WHERE id = ?", (monitor_id, run["id"]))
            return run["id"]

    def start_scan(self, trigger, *, source_count=None, monitor_id=None, settings=None, sources=()):
        stamp = now()
        if settings is not None:
            source_count = len(sources)
        with self.connection(write=True) as db:
            db.execute(
                "UPDATE scans SET status = 'interrupted', finished_at = ?, detail = ? WHERE status = 'running'",
                (stamp, "The previous scan stopped before it recorded completion."),
            )
            scan_id = db.execute(
                "INSERT INTO scans (started_at, trigger, status, source_count, monitor_id) VALUES (?, ?, 'running', ?, ?)",
                (stamp, trigger, source_count, monitor_id),
            ).lastrowid
            if settings is not None:
                search = {key: settings.get(key, default) for key, default in DEFAULT_SETTINGS.items()}
                db.execute(
                    "INSERT INTO scan_checkpoints (scan_id, settings, sources) VALUES (?, ?, ?)",
                    (scan_id, json.dumps(search, ensure_ascii=False), json.dumps(sources)),
                )
            return scan_id

    def scan_checkpoint(self, scan_id):
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM scan_checkpoints WHERE scan_id = ?", (scan_id,)).fetchone()
            if row is None:
                return None
            checkpoint = dict(row)
            checkpoint["settings"] = json.loads(checkpoint["settings"])
            checkpoint["sources"] = json.loads(checkpoint["sources"])
            checkpoint["checked_sources"] = {row["source"]: row["scope"] for row in db.execute(
                "SELECT source, scope FROM scan_sources WHERE scan_id = ?", (scan_id,),
            )}
            checkpoint["drafts"] = [dict(row) for row in db.execute(
                "SELECT * FROM scan_drafts WHERE scan_id = ? ORDER BY position", (scan_id,),
            )]
        return checkpoint

    def scan_candidates(self, scan_id):
        with self.connection() as db:
            return {row[0] for row in db.execute("""
                SELECT DISTINCT COALESCE(r.job_id, m.job_id)
                FROM scan_matches AS m LEFT JOIN job_redirects AS r ON r.old_id = m.job_id
                WHERE m.scan_id = ?
            """, (scan_id,))}

    def save_scan_plan(self, scan_id, job_ids):
        with self.connection(write=True) as db:
            saved = db.execute("UPDATE scan_checkpoints SET plan_saved = 1 WHERE scan_id = ? AND plan_saved = 0",
                               (scan_id,)).rowcount
            if saved:
                db.executemany("INSERT INTO scan_drafts (scan_id, position, job_id) VALUES (?, ?, ?)", (
                    (scan_id, position, job_id) for position, job_id in enumerate(job_ids)
                ))

    def skip_scan_draft(self, scan_id, position):
        with self.connection(write=True) as db:
            self._finish_scan_draft(db, scan_id, position, "unchanged")

    @staticmethod
    def _finish_scan_draft(db, scan_id, position, outcome, method=None):
        updated = db.execute("""
            UPDATE scan_drafts SET outcome = ?, method = ?
            WHERE scan_id = ? AND position = ? AND outcome IS NULL
        """, (outcome, method, scan_id, position)).rowcount
        if not updated:
            raise sqlite3.IntegrityError("The scan draft is no longer pending.")

    def apply_result(self, scan_id, result, settings):
        eligible = 0
        job_ids = set()
        with self.connection(write=True) as db:
            recorded = db.execute("SELECT 1 FROM scan_sources WHERE scan_id = ? AND source = ?",
                                  (scan_id, result.source)).fetchone()
            if recorded:
                return job_ids
            stamp = now()
            if result.scope == "complete":
                # Seen listings reset their counter in the same transaction.
                db.execute("UPDATE listings SET misses = misses + 1 WHERE source = ? AND active = 1", (result.source,))
            if result.scope != "failed":
                partial_personio = result.scope == "limited" and result.source.startswith("personio:")
                for item in dict.fromkeys(result.listings):
                    job_id, item = self._upsert_listing(
                        db, result.source, item, stamp, scan_id=scan_id, partial_personio=partial_personio,
                    )
                    if match(vars(item), settings):
                        eligible += 1
                        job_ids.add(job_id)
            if result.scope == "complete":
                db.execute("UPDATE listings SET active = 0 WHERE source = ? AND misses >= 2", (result.source,))
            db.execute(
                "INSERT INTO scan_sources VALUES (?, ?, ?, ?, ?, ?)",
                (scan_id, result.source, result.scope, len(result.listings), eligible, result.detail),
            )
            if job_ids and db.execute("SELECT 1 FROM scan_checkpoints WHERE scan_id = ?", (scan_id,)).fetchone():
                db.executemany("INSERT OR IGNORE INTO scan_matches (scan_id, job_id) VALUES (?, ?)",
                               ((scan_id, job_id) for job_id in job_ids))
        return job_ids

    def finish_scan(self, scan_id, status, detail=""):
        with self.connection(write=True) as db:
            db.execute("UPDATE scans SET status = ?, finished_at = ?, detail = ? WHERE id = ?",
                       (status, now(), detail, scan_id))

    def note_scan_error(self, scan_id):
        with self.connection(write=True) as db:
            db.execute("UPDATE scans SET detail = ? WHERE id = ? AND status = 'running'", (
                "The scan stopped before completion. Check the local service log if it stops again.", scan_id,
            ))

    def scan_runs(self, limit=10, *, scan_id=None):
        with self.connection() as db:
            db.execute("BEGIN")
            runs = [dict(row) for row in db.execute(
                """
                SELECT s.*, c.scan_id IS NOT NULL AS has_checkpoint,
                    CASE WHEN c.plan_saved = 1 THEN (SELECT COUNT(*) FROM scan_drafts WHERE scan_id = s.id) END
                        AS planned_drafts,
                    (SELECT COUNT(*) FROM scan_drafts WHERE scan_id = s.id AND outcome IS NOT NULL)
                        AS completed_drafts,
                    (SELECT COUNT(*) FROM scan_drafts WHERE scan_id = s.id AND outcome IN ('prepared', 'fallback'))
                        AS saved_drafts
                FROM scans AS s LEFT JOIN scan_checkpoints AS c ON c.scan_id = s.id
                WHERE (? IS NULL OR s.id = ?) ORDER BY s.id DESC LIMIT ?
                """,
                (scan_id, scan_id, limit),
            )]
            for run in runs:
                run["sources"] = [
                    dict(row) for row in db.execute(
                        "SELECT * FROM scan_sources WHERE scan_id = ? ORDER BY rowid", (run["id"],),
                    )
                ]
        return runs

    def record_draft_activity(self, task_id, job_id, status, *, missing_profile_scan=None):
        with self.connection(write=True) as db:
            self._append_draft_activity(db, task_id, job_id, status)
            if missing_profile_scan is not None:
                db.execute("""
                    UPDATE scan_drafts SET outcome = 'no_profile' WHERE scan_id = ? AND outcome IS NULL
                """, (missing_profile_scan,))

    @staticmethod
    def _append_draft_activity(db, task_id, job_id, status):
        db.execute("INSERT INTO draft_activity (task_id, job_id, created_at, status) VALUES (?, ?, ?, ?)",
                   (task_id, job_id, now(), status))

    def draft_activity(self):
        """Return unfinished tasks and the outcome of the most recently started task."""
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT start.task_id, start.job_id, start.created_at AS started_at,
                       finish.created_at AS finished_at, COALESCE(finish.status, 'running') AS status
                FROM draft_activity AS start
                LEFT JOIN draft_activity AS finish ON finish.id = (
                    SELECT MAX(id) FROM draft_activity WHERE task_id = start.task_id AND id > start.id
                )
                WHERE start.status = 'running' AND (finish.id IS NULL OR start.id = (
                    SELECT MAX(id) FROM draft_activity WHERE status = 'running'
                ))
                ORDER BY start.id DESC
            """)]

    def waiting_review_ids(self):
        with self.connection() as db:
            return {row["id"] for row in db.execute("""
                SELECT j.id FROM jobs AS j WHERE j.status IN ('new', 'saved')
                AND EXISTS (SELECT 1 FROM drafts WHERE job_id = j.id)
            """)}

    def get_job(self, job_id, *, facts=(), settings=None, sources=None):
        if not 0 < job_id <= 2 ** 63 - 1:
            return None
        settings = self.settings() if settings is None else settings
        sources = configured_sources(settings) if sources is None else sources
        with self.connection() as db:
            db.execute("BEGIN")
            job_id = self._resolve_job_id(db, job_id)
            job = db.execute(JOB_WITH_HISTORY + " WHERE j.id = ?", (job_id,)).fetchone()
            if job is None:
                return None
            rows = [dict(row) for row in db.execute(LISTINGS_WITH_CHECK + " WHERE l.job_id = ?", (job_id,))]
        return self._job_details(dict(job), rows, set(sources), settings, facts)

    def all_jobs(self):
        settings = self.settings()
        enabled = set(configured_sources(settings))
        with self.connection() as db:
            db.execute("BEGIN")
            rows = {}
            for row in db.execute(LISTINGS_WITH_CHECK):
                rows.setdefault(row["job_id"], []).append(dict(row))
            jobs = [dict(job) for job in db.execute(JOB_WITH_HISTORY)]
        return [self._job_details(job, rows[job["id"]], enabled, settings, ()) for job in jobs if job["id"] in rows]

    @staticmethod
    def _job_details(job, listings, enabled, settings, facts):
        def priority(row):
            return (
                bool(BOARD_ID.fullmatch(row["source"])), row["active"], row["source"] == "manual", row["last_seen"],
            )

        ordered = sorted(listings, key=priority, reverse=True)
        direct = [row for row in ordered if BOARD_ID.fullmatch(row["source"])]
        available = any(row["active"] for row in (direct or ordered))
        visible = [row for row in ordered if row["active"] and row["source"] in enabled | {"manual"}]
        manual = next((row for row in ordered if row["source"] == "manual"), None)
        override = next((role for role, label in ROLE_LABELS.items() if manual and manual["type_hint"] == label), "")
        for row in visible if available else ():
            fit = match(row | {"role_override": override}, settings, facts)
            if fit:
                break
        else:
            row = (visible or ordered)[0] if available else ordered[0]
            fit = None
        def unconfirmed(source):
            if source["last_seen_scan_id"] is None:
                # Older workspaces only stored timestamps, so a same-second check is inconclusive.
                absent = source["check_started_at"] and source["last_seen"] < source["check_started_at"]
            else:
                absent = source["last_seen_scan_id"] != source["check_id"]
            scope = source["check_scope"]
            return bool(source["misses"] or scope == "failed" or (scope == "limited" and absent))

        checked_sources = [source for source in direct if source["active"]] or [row]
        return row | {key: job[key] for key in (
            "id", "created_at", "status", "applied_on", "follow_up", "status_changed_at", "revision", "has_draft",
        )} | {
            "sources": ordered, "available": available, "fit": fit, "role_override": override,
            "discoverable": bool(available and visible and (fit or manual)),
            "source_unconfirmed": available and all(unconfirmed(source) for source in checked_sources),
            "personio_coverage_limited": any(
                source["check_scope"] == "limited" and source["source"].startswith("personio:")
                for source in checked_sources
            ),
        }

    def inbox(self, settings, facts, jobs=None, *, sources=None):
        results = []
        enabled = set(configured_sources(settings) if sources is None else sources)
        for job in self.all_jobs() if jobs is None else jobs:
            job = self._job_details(job, job["sources"], enabled, settings, facts)
            if not job["discoverable"]:
                continue
            role = job["role_override"] or classify(job["title"], job["type_hint"])
            results.append(job | (job["fit"] or {"role": role, "score": 0, "reasons": ["Manually imported"]}))
        return sorted(results, key=lambda row: (row["score"], row["last_seen"], row["id"]), reverse=True)

    def drafts(self, job_id):
        with self.connection() as db:
            job_id = self._resolve_job_id(db, job_id)
            return [
                dict(row) | {"evidence": json.loads(row["evidence"])} for row in db.execute(
                    "SELECT * FROM drafts WHERE job_id = ? ORDER BY id DESC", (job_id,),
                )
            ]

    def save_draft(self, job_id, body, method, evidence=(), *, only_new=False, expected_id=None,
                   activity_task_id=None, scan_draft=None):
        with self.connection(write=True) as db:
            job_id = self._resolve_job_id(db, job_id)
            latest = db.execute(
                "SELECT id, body FROM drafts WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,),
            ).fetchone()
            eligible = True
            if only_new:
                status = db.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()["status"]
                decision = db.execute("""
                    SELECT f.decision FROM fit_feedback AS f LEFT JOIN job_redirects AS r ON r.old_id = f.job_id
                    WHERE COALESCE(r.job_id, f.job_id) = ? ORDER BY f.id DESC LIMIT 1
                """, (job_id,)).fetchone()
                eligible = not latest and status in {"new", "saved"} and (not decision or decision["decision"] != "skip")
            actual_id = latest["id"] if latest else 0
            if eligible and expected_id is not None and expected_id != actual_id:
                raise EditConflict("A newer letter was saved. Compare it with your edits before saving again.")
            saved = eligible and (latest is None or latest["body"] != body)
            if saved:
                db.execute(
                    "INSERT INTO drafts (job_id, body, created_at, method, evidence) VALUES (?, ?, ?, ?, ?)",
                    (job_id, body, now(), method, json.dumps(evidence, ensure_ascii=False)),
                )
            if activity_task_id is not None or scan_draft is not None:
                outcome = "unchanged"
                if saved:
                    outcome = "fallback" if method == "fallback" else "prepared"
                if activity_task_id is not None:
                    self._append_draft_activity(db, activity_task_id, job_id, outcome)
                if scan_draft is not None:
                    self._finish_scan_draft(db, *scan_draft, outcome, method if saved else None)
        return saved

    def events(self, job_id):
        with self.connection() as db:
            job_id = self._resolve_job_id(db, job_id)
            return [dict(row) for row in db.execute(
                "SELECT * FROM application_events WHERE job_id = ? ORDER BY id DESC", (job_id,),
            )]

    def update_status(self, job_id, status, follow_up=None, note="", *, today=None,
                      expected_status=None, expected_revision=None):
        if status not in STATUS_LABELS or status == "new":
            raise ValueError("Choose a valid application status.")
        if follow_up:
            try:
                if date.fromisoformat(follow_up).isoformat() != follow_up:
                    raise ValueError()
            except ValueError:
                raise ValueError("Enter a valid follow-up date.") from None
        today = today or date.today()
        stamp = now()
        with self.connection(write=True) as db:
            job_id = self._resolve_job_id(db, job_id)
            prior = db.execute(JOB_WITH_HISTORY + " WHERE j.id = ?", (job_id,)).fetchone()
            if prior is None:
                raise LookupError("Job not found.")
            if expected_status is not None and prior["status"] != expected_status:
                raise EditConflict("The application status changed. Review the current status before editing the date.")
            if expected_revision is not None and prior["revision"] != expected_revision:
                raise EditConflict("The application changed. Review the latest tracker entry before saving again.")
            applied_on = prior["applied_on"]
            if status == "applied":
                applied_on = applied_on or today.isoformat()
                if prior["status"] != "applied" and not follow_up:
                    follow_up = (today + timedelta(days=7)).isoformat()
            if status not in FOLLOW_UP_STAGES:
                follow_up = None
            if prior["status"] == status and prior["follow_up"] == follow_up and not note:
                return
            db.execute("""
                UPDATE jobs SET status = ?, applied_on = ?, follow_up = ?, status_changed_at = ? WHERE id = ?
            """, (status, applied_on, follow_up, stamp, job_id))
            db.execute("""
                INSERT INTO application_events (job_id, status, created_at, applied_on, follow_up, note)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (job_id, status, stamp, applied_on, follow_up, note))
