from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import fcntl
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from jobdesk.__main__ import main
from jobdesk.activity import activity_lock, scan_runs_with_state
from jobdesk.operations import (
    BACKUP_RETENTION, BACKUP_STAMP, backup_status, create_backup, schedule_backups,
)
from jobdesk.pipeline import Scanner
from jobdesk.sources import Listing, SourceResult
from jobdesk.store import Store
from jobdesk.web import create_app

SOURCE = "greenhouse:fixture"


def listing(slug, title, *, location="Munich", description="Build reports with Python and SQL."):
    return Listing(slug, title, "Fixture", location, description, f"https://example.com/jobs/{slug}")


class LocalOperationsTest(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"ADZUNA_APP_ID": "", "ADZUNA_APP_KEY": ""}))
        self.store = Store(workspace)
        self.settings = self.store.settings() | {"boards": [SOURCE], "auto_draft": False, "scan_hours": 1}
        self.store.save_preference("search", self.settings)
        self.app = create_app(self.store)
        self.client = self.app.test_client()

    def post(self, path, *, follow_redirects=False):
        self.client.get("/operations")
        with self.client.session_transaction() as session:
            token = session["csrf"]
        return self.client.post(path, data={"csrf_token": token}, follow_redirects=follow_redirects)

    def test_digest_groups_fresh_strong_matches_and_open_drafts_and_lists_due_dates(self):
        today = date.today()
        overdue = (today - timedelta(days=2)).isoformat()
        tomorrow = (today + timedelta(days=1)).isoformat()
        self.store.save_preference("profile", {"facts": ["I built reporting jobs with Python and SQL."], "german_cefr": "B1"})
        jobs = {slug: self.store.import_listing(listing(slug, title, **details)) for slug, title, details in (
            ("strong", "Working Student Data", {}),
            ("intern", "Intern Product", {}),
            ("draft", "Working Student Draft Review", {}),
            ("old", "Working Student Old Discovery", {}),
            ("blank", "Intern Missing Requirements", {"description": ""}),
            ("weak-fit", "Intern Unverified Experience", {"description": "Build reports with Excel."}),
            ("conflict", "Intern Language Conflict", {"description": "Build reports with Python and SQL. German B2 is required."}),
            ("skipped", "Intern Skipped Match", {}),
            ("skipped-draft", "Intern Skipped Draft", {}),
            ("due", "Intern Overdue Interview", {}),
            ("due-today", "Working Student Due Today", {}),
            ("future", "Intern Follow-up Tomorrow", {}),
            ("closed", "Working Student Closed Application", {}),
        )}
        scan_id = self.store.start_scan("test")
        outside = listing("outside", "Intern Outside Preferences", location="Hamburg")
        self.store.apply_result(scan_id, SourceResult(SOURCE, (outside,)), self.settings)
        self.store.finish_scan(scan_id, "complete")
        self.store.save_draft(jobs["draft"], "A saved draft.", "edited")
        self.store.save_draft(jobs["skipped-draft"], "A draft for a skipped role.", "edited")
        stale = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with self.store.connection(write=True) as db:
            db.execute("UPDATE jobs SET created_at = ? WHERE id IN (?, ?)", (stale, jobs["old"], jobs["draft"]))
            db.executemany("INSERT INTO fit_feedback (job_id, decision, created_at) VALUES (?, 'skip', ?)",
                           [(jobs[slug], stale) for slug in ("skipped", "skipped-draft", "due")])
        self.store.update_status(jobs["due"], "interview", overdue)
        self.store.update_status(jobs["due-today"], "applied", today.isoformat())
        self.store.update_status(jobs["future"], "offer", tomorrow)
        self.store.update_status(jobs["closed"], "applied", overdue)
        self.store.update_status(jobs["closed"], "rejected")

        with patch("jobdesk.sources.urlopen", side_effect=AssertionError("Digest opened the network")):
            response = self.client.get("/operations")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        for text in ("Working student</h3>", "Internship</h3>", "Working Student Data", "Intern Product", "Python, SQL",
                     "Working Student Draft Review", "Draft ready", "Intern Overdue Interview",
                     f'datetime="{overdue}"', f'datetime="{today.isoformat()}"'):
            self.assertIn(text, html)
        self.assertEqual(html.count("Working Student Draft Review"), 1)
        self.assertLess(html.index("Intern Overdue Interview"), html.index("Working Student Due Today"))
        for title in ("Working Student Old Discovery", "Intern Outside Preferences", "Intern Missing Requirements",
                      "Intern Unverified Experience", "Intern Language Conflict", "Intern Skipped Match",
                      "Intern Skipped Draft", "Intern Follow-up Tomorrow", "Working Student Closed Application"):
            self.assertNotIn(title, html)

    def test_digest_excludes_cached_closures_from_review_and_retains_due_followups(self):
        self.store.save_preference("profile", {"facts": ["I built reporting jobs with Python and SQL."]})
        titles = ("Intern Closed Match", "Intern Closed Draft", "Intern Closed Follow-up", "Intern Pending Check")
        job_ids = [self.store.import_listing(Listing(
            str(index), title, "Fixture", "Munich", "Use Python and SQL.",
            f"https://nunatak.jobs.personio.de/job/{index}",
        )) for index, title in enumerate(titles, 200001)]
        self.store.save_draft(job_ids[1], "A draft for a closed role.", "edited")
        self.store.update_status(job_ids[2], "applied", date.today().isoformat())
        with patch("jobdesk.source_quality._request_posting", return_value=(404, "")) as check:
            for job_id in job_ids[:3]:
                self.assertEqual(self.post(f"/sources/confirm/{job_id}").status_code, 303)
            self.assertEqual(check.call_count, 3)

        with patch("jobdesk.source_quality._request_posting", side_effect=AssertionError("Digest rechecked a posting")):
            response = self.client.get("/operations")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        for title in titles[:2]:
            self.assertNotIn(title, html)
        for title in titles[2:]:
            self.assertIn(title, html)

    def test_unavailable_backup_location_keeps_scan_recovery_usable(self):
        path = self.store.directory / "backups"
        path.write_bytes(b"existing file")
        scan_id = self.store.start_scan("test", settings=self.settings, sources=[SOURCE])
        response = self.client.get("/operations")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Workspace backups are unavailable", response.data)
        self.assertIn(b"Set aside scan", response.data)

        response = self.post(f"/operations/scans/{scan_id}/set-aside", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Scan set aside", response.data)
        self.assertIn(b"Workspace backups are unavailable", response.data)
        self.assertEqual(path.read_bytes(), b"existing file")

    def test_manual_backup_has_a_consistent_standalone_snapshot_and_private_permissions(self):
        job_id = self.store.import_listing(listing("applicant", "Working Student Data"))
        self.store.save_draft(job_id, "First version.", "edited")
        self.store.save_draft(job_id, "Second version.", "edited")
        self.store.save_cv("cv.pdf", b"%PDF-fixture")
        self.assertEqual(self.client.post("/operations/backup").status_code, 403)

        with self.store.connection(write=True) as writer:
            writer.execute("INSERT INTO preferences VALUES ('uncommitted', 'true')")
            path = create_backup(self.store)
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as snapshot:
            self.assertEqual(snapshot.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(snapshot.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(snapshot.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(snapshot.execute("SELECT body FROM drafts ORDER BY id").fetchall(),
                             [("First version.",), ("Second version.",)])
            self.assertEqual(snapshot.execute("SELECT filename, content FROM cv").fetchone(),
                             ("cv.pdf", b"%PDF-fixture"))
            self.assertIsNone(snapshot.execute("SELECT value FROM preferences WHERE key = 'uncommitted'").fetchone())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(path.with_name(path.name + "-wal").exists())

        response = self.post("/operations/backup", follow_redirects=True)
        self.assertIn(b"Backup created and verified", response.data)
        self.assertIn(b"Last verified backup", response.data)
        self.assertIn(b"Restore into a separate folder", response.data)
        latest = backup_status(self.store)["latest"]
        with closing(sqlite3.connect(latest)) as snapshot:
            self.assertEqual(snapshot.execute("SELECT value FROM preferences WHERE key = 'uncommitted'").fetchone(),
                             ("true",))

    def test_interrupted_backup_preserves_previous_snapshot_and_retention(self):
        path = create_backup(self.store)
        original = path.read_bytes()

        def interrupted_write(store, candidate):
            candidate.write_bytes(b"partial write")
            raise sqlite3.OperationalError("fixture interrupted")

        with patch("jobdesk.operations._write_snapshot", side_effect=interrupted_write):
            with self.assertLogs("jobdesk.operations", level="ERROR"):
                response = self.post("/operations/backup", follow_redirects=True)
        self.assertIn(b"A backup attempt failed", response.data)
        self.assertEqual(backup_status(self.store)["latest"], path)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((path.parent / ".pending").exists())

        # An abrupt kill bypasses normal cleanup. The next backup reclaims the staging directory.
        pending = path.parent / ".pending"
        pending.mkdir()
        (pending / "workspace.sqlite3").write_bytes(b"partial write after abrupt interruption")
        unrelated = path.parent / "workspace-imported.sqlite3"
        unrelated.touch()
        for _ in range(BACKUP_RETENTION + 1):
            newest = create_backup(self.store)
        self.assertFalse(pending.exists())
        self.assertTrue(unrelated.exists())
        snapshots = set(path.parent.glob("workspace-*.sqlite3")) - {unrelated}
        self.assertEqual(len(snapshots), BACKUP_RETENTION)
        self.assertIn(newest, snapshots)
        self.assertNotIn(path, snapshots)
        self.assertIsNone(backup_status(self.store)["failed_at"])

    def test_backup_verifier_refuses_foreign_key_errors(self):
        path = create_backup(self.store)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("INSERT INTO job_urls VALUES ('unattached', 87654321)")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "verification failed"):
            create_backup(self.store)
        self.assertEqual(backup_status(self.store)["latest"], path)

    def test_schedule_creates_only_due_backups_and_serve_starts_worker(self):
        stop = Event()

        def tick():
            stop.clear()
            with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
                schedule_backups(self.store, stop)

        tick()
        first = backup_status(self.store)["latest"]
        self.assertTrue(first.is_file())
        tick()
        self.assertEqual(backup_status(self.store)["latest"], first)
        past = (datetime.now(timezone.utc) - timedelta(days=2)).strftime(BACKUP_STAMP)
        first.rename(first.with_name(f"workspace-{past}-{'a' * 32}.sqlite3"))
        tick()
        self.assertNotEqual(backup_status(self.store)["latest"], first)
        self.assertEqual(len(list(first.parent.glob("workspace-*.sqlite3"))), 2)

        with patch("jobdesk.__main__.Store", return_value=self.store), patch("jobdesk.__main__.Thread") as thread:
            with patch("jobdesk.__main__.create_app") as app:
                self.assertEqual(main(["serve"]), 0)
        backup_worker = next(call.kwargs for call in thread.call_args_list if call.kwargs["name"] == "jobdesk-backup")
        self.assertIs(backup_worker["target"], schedule_backups)
        self.assertIs(backup_worker["args"][0], self.store)
        self.assertTrue(backup_worker["args"][1].is_set())
        self.assertEqual(thread.return_value.start.call_count, 2)
        app.return_value.run.assert_called_once()

    def test_set_aside_keeps_checkpoint_and_starts_a_fresh_scheduled_scan(self):
        scan_id = self.store.start_scan("test", settings=self.settings, sources=[SOURCE])
        saved = listing("saved", "Working Student Recovered")
        self.store.apply_result(scan_id, SourceResult(SOURCE, (saved,)), self.settings)
        job_id = self.store.all_jobs()[0]["id"]
        self.store.save_scan_plan(scan_id, [job_id])
        self.store.save_draft(job_id, "Committed before interruption.", "edited", scan_draft=(scan_id, 0))
        self.store.note_scan_error(scan_id)
        before = self.store.scan_checkpoint(scan_id)
        source_history = self.store.scan_runs()[0]["sources"]
        path = f"/operations/scans/{scan_id}/set-aside"

        self.assertIn(b"Set aside scan", self.client.get("/operations").data)
        self.assertEqual(self.client.post(path).status_code, 403)
        response = self.post(path, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Scan set aside", response.data)
        self.assertNotIn(b">Resume scan<", response.data)
        self.assertIn(b">Scan now<", response.data)
        old = scan_runs_with_state(self.store, scan_id=scan_id)[0]
        self.assertEqual(old["status"], "interrupted")
        self.assertFalse(old["resumable"])
        self.assertIsNotNone(old["finished_at"])
        self.assertEqual(old["sources"], source_history)
        self.assertEqual(self.store.scan_checkpoint(scan_id), before)
        self.assertIn(b"Committed before interruption.", self.client.get(f"/jobs/{job_id}").data)

        next_due = datetime.fromisoformat(old["finished_at"]) + timedelta(hours=self.settings["scan_hours"])
        scanner = Scanner(self.store, lambda source, _: SourceResult(source, (saved,)))
        new_id, started = scanner.scan_if_due(current_time=next_due)
        self.assertTrue(started)
        self.assertNotEqual(new_id, scan_id)
        latest, history = scan_runs_with_state(self.store, limit=2)
        self.assertEqual((latest["status"], latest["trigger"]), ("complete", "scheduled"))
        self.assertEqual(history, old)
        self.assertEqual(self.post(path).status_code, 409)

    def test_set_aside_rejects_live_workers_and_stale_ids(self):
        with activity_lock(self.store, "scan") as monitor_id:
            scan_id = self.store.start_scan("test", monitor_id=monitor_id, settings=self.settings, sources=[SOURCE])
            path = f"/operations/scans/{scan_id}/set-aside"
            self.assertNotIn(b"Set aside scan", self.client.get("/operations").data)
            self.assertEqual(self.post(path).status_code, 409)
        with (self.store.directory / "scan.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.post(path).status_code, 409)

        newer_id = self.store.start_scan("test", settings=self.settings, sources=[SOURCE])
        self.assertEqual(self.post(path).status_code, 409)
        self.assertEqual(self.store.scan_runs()[0]["id"], newer_id)
        self.assertTrue(scan_runs_with_state(self.store, limit=1)[0]["resumable"])


if __name__ == "__main__":
    unittest.main()
