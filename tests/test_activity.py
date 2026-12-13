from dataclasses import replace
import fcntl
import os
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch

from jobdesk.activity import activity_lock_path, prepare_tracked
from jobdesk.pipeline import Scanner
from jobdesk.sources import Listing, SourceResult
from jobdesk.store import Store
from jobdesk.web import create_app


BOARD = "greenhouse:example"
SECOND_BOARD = "lever:example"
LISTING = Listing(
    "123", "Working Student Private Data", "Private Employer", "Munich, Germany",
    "Private listing prompts and source text.", "https://example.com/jobs/123",
)
NAME = "Private Applicant Name"
FACT = "Private fact about a Python project."


class ActivityTest(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            "ADZUNA_APP_ID": "", "ADZUNA_APP_KEY": "", "OLLAMA_MODEL": "", "OLLAMA_FALLBACK_MODEL": "",
            "OLLAMA_HOST": "http://127.0.0.1:11434",
        })
        environment.start()
        self.addCleanup(environment.stop)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.app = create_app(self.store)
        self.app.testing = True
        self.client = self.app.test_client()

    def snapshot(self):
        response = self.client.get("/activity/latest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.get_json()

    def wait_for(self, predicate):
        deadline = monotonic() + 4
        while True:
            snapshot = self.snapshot()
            if predicate(snapshot):
                return snapshot
            if monotonic() >= deadline:
                self.fail(f"Activity did not reach the expected state: {snapshot}")
            Event().wait(.02)

    @staticmethod
    def token(client):
        client.get("/activity")
        with client.session_transaction() as session:
            return session["csrf"]

    def test_fresh_workspace_and_scan_origin_protection(self):
        snapshot = self.snapshot()
        self.assertIsNone(snapshot["scan"])
        self.assertIsNone(snapshot["latest_draft"])
        self.assertEqual(snapshot["waiting_review"], 0)
        self.assertTrue(all(station["mode"] == "idle" for station in snapshot["stations"].values()))
        page = self.client.get("/activity")
        self.assertIn(b"No scans yet", page.data)
        self.assertIn(b"Nothing in the queue", page.data)
        data = {"csrf_token": self.token(self.client), "from": "activity"}
        with patch.object(self.app.extensions["jobdesk_scanner"], "scan", return_value=(1, True)) as scan:
            denied = self.client.post("/scans", data=data, headers={"Origin": "https://other.example"})
            self.assertEqual(denied.status_code, 403)
            denied = self.client.post("/scans", data=data, headers={"Sec-Fetch-Site": "cross-site"})
            self.assertEqual(denied.status_code, 403)
            denied = self.client.post("/scans", data=data, headers={"Origin": "null", "Sec-Fetch-Site": "same-site"})
            self.assertEqual(denied.status_code, 403)
            denied = self.client.post("/scans", data={"from": "activity"}, headers={"Origin": "http://localhost"})
            self.assertEqual(denied.status_code, 403)
            scan.assert_not_called()
            allowed = self.client.post("/scans", data=data, headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"})
            self.assertEqual((allowed.status_code, allowed.location), (303, "/activity"))
            scan.assert_called_once_with("manual", background=True)

    def test_scheduled_scan_publishes_saved_checks_and_draft_lifecycle(self):
        release_first, release_second, model_started, release_model = Event(), Event(), Event(), Event()

        def collect(source, settings):
            if source == BOARD:
                release_first.wait(5)
                return SourceResult(source, (LISTING,), scope="limited", detail="Private source diagnostic")
            release_second.wait(5)
            return SourceResult(source, scope="failed", detail="Private source error")

        def select(*args):
            model_started.set()
            release_model.wait(5)
            return (FACT,), ""

        self.store.save_preference("search", self.store.settings() | {
            "boards": [BOARD, SECOND_BOARD], "auto_draft": True,
        })
        self.store.save_preference("profile", {"name": NAME, "facts": [FACT]})
        self.store.save_cv("Private CV filename.pdf", b"%PDF-1.7\nPrivate CV contents")
        scanner = Scanner(self.store, collect)
        worker = Thread(target=scanner.scan_if_due)
        with patch.dict(os.environ, {"OLLAMA_MODEL": "test-local"}), patch(
            "jobdesk.drafting.select_with_ollama", side_effect=select,
        ):
            worker.start()
            try:
                first = self.wait_for(lambda state: state["scan"] is not None)
                self.assertEqual(first["scan"]["completed_sources"], 0)
                self.assertEqual(first["stations"]["discovery"]["mode"], "active")
                release_first.set()
                partial = self.wait_for(lambda state: state["scan"]["completed_sources"] == 1)
                self.assertEqual(partial["scan"]["source_count"], 2)
                self.assertEqual(partial["scan"]["matches"], 1)
                self.assertEqual(partial["scan"]["limited_sources"], 1)
                self.assertIn("limited coverage", partial["stations"]["matching"]["status"])
                self.assertEqual(partial["stations"]["discovery"]["mode"], "active")
                release_second.set()
                self.assertTrue(model_started.wait(4))
                active = self.snapshot()
                self.assertEqual(active["scan"]["completed_sources"], 2)
                self.assertEqual(active["stations"]["discovery"]["mode"], "idle")
                self.assertEqual(active["stations"]["drafting"]["mode"], "active")
                self.assertEqual(active["waiting_review"], 0)
                task, = active["active_drafts"]
                self.assertEqual(set(task), {"job_id", "started_at", "finished_at", "status"})
                self.assertEqual(task["status"], "running")
                self.assertIsNone(task["finished_at"])
            finally:
                release_first.set()
                release_second.set()
                release_model.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        finished = self.snapshot()
        self.assertEqual(finished["scan"]["status"], "partial")
        self.assertEqual(finished["scan"]["failed_sources"], 1)
        self.assertEqual(finished["active_drafts"], [])
        self.assertEqual(finished["latest_draft"]["status"], "prepared")
        self.assertEqual(finished["latest_draft"]["started_at"], task["started_at"])
        self.assertGreaterEqual(finished["latest_draft"]["finished_at"], task["started_at"])
        self.assertEqual(finished["waiting_review"], 1)
        self.assertEqual(self.store.get_job(task["job_id"])["status"], "new")
        for url in ("/activity", "/activity/latest"):
            content = self.client.get(url).get_data(as_text=True)
            for private in (LISTING.title, LISTING.employer, LISTING.description, NAME, FACT, "Private CV",
                            "Private source diagnostic", "Private source error", "Dear Private"):
                self.assertNotIn(private, content)

    def test_on_demand_outcomes_keep_versioned_draft_history(self):
        job = self.store.import_listing(LISTING)
        form = {"csrf_token": self.token(self.client), "action": "prepare", "version": "0"}
        url = f"/jobs/{job}/draft"
        self.assertEqual(self.client.post(url, data=form).status_code, 303)
        self.assertEqual(self.snapshot()["latest_draft"]["status"], "failed")
        self.assertEqual(self.store.drafts(job), [])

        self.store.save_preference("profile", {"name": NAME, "facts": [FACT]})
        with patch.dict(os.environ, {"OLLAMA_MODEL": "test-local"}), patch(
            "jobdesk.drafting.select_with_ollama", side_effect=OSError("Private model error"),
        ):
            self.assertEqual(self.client.post(url, data=form).status_code, 303)
        self.assertEqual(self.snapshot()["latest_draft"]["status"], "fallback")
        draft, = self.store.drafts(job)
        self.assertEqual(draft["method"], "fallback")

        conflict = self.client.post(url, data=form)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(self.snapshot()["latest_draft"]["status"], "failed")
        self.assertEqual(self.client.post(url, data=form | {"version": str(draft["id"])}).status_code, 303)
        self.assertEqual(self.snapshot()["latest_draft"]["status"], "unchanged")
        self.assertEqual(self.store.drafts(job), [draft])
        with self.store.connection() as db:
            self.assertEqual([row["status"] for row in db.execute("SELECT status FROM draft_activity ORDER BY id")], [
                "running", "failed", "running", "fallback", "running", "failed", "running", "unchanged",
            ])

    def test_draft_rolls_back_if_its_terminal_event_cannot_be_saved(self):
        job_id = self.store.import_listing(LISTING)
        with self.store.connection(write=True) as db:
            db.execute("""
                CREATE TRIGGER reject_prepared_activity BEFORE INSERT ON draft_activity
                WHEN NEW.status = 'prepared' BEGIN SELECT RAISE(ABORT, 'blocked activity event'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "blocked activity event"):
            prepare_tracked(self.store, self.store.get_job(job_id), {"name": NAME, "facts": [FACT]})
        self.assertEqual(self.store.drafts(job_id), [])
        self.assertEqual(self.snapshot()["latest_draft"]["status"], "failed")

    def test_interrupted_draft_lock_can_no_longer_be_shown_as_active(self):
        job = self.store.import_listing(LISTING)
        with activity_lock_path(self.store, "draft", "interrupted").open("xb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.store.record_draft_activity("interrupted", job, "running")
            self.assertEqual(self.snapshot()["latest_draft"]["status"], "running")

        restarted = create_app(Store(self.store.directory)).test_client().get("/activity/latest").get_json()
        self.assertEqual(restarted["active_drafts"], [])
        self.assertEqual(restarted["latest_draft"]["status"], "interrupted")
        self.assertEqual(restarted["stations"]["drafting"]["mode"], "idle")
        self.assertEqual(restarted["waiting_review"], 0)

    def test_scan_liveness_is_specific_to_each_run(self):
        scan_id = self.store.start_scan("test", source_count=1, monitor_id="old-run")
        with (self.store.directory / "scan.lock").open("xb") as admission_lock:
            fcntl.flock(admission_lock, fcntl.LOCK_EX)
            self.assertEqual(self.snapshot()["scan"]["status"], "interrupted")

        def finish_during_probe(path):
            self.assertEqual(path, activity_lock_path(self.store, "scan", "old-run"))
            self.store.finish_scan(scan_id, "complete")
            return False

        with patch("jobdesk.activity.lock_is_held", side_effect=finish_during_probe):
            self.assertEqual(self.snapshot()["scan"]["status"], "complete")

    def test_review_count_and_tracker_include_only_drafts_waiting_for_decision(self):
        for index, (title, stage, drafts) in enumerate((
            ("New draft", "new", 2), ("Saved draft", "saved", 1), ("Applied draft", "applied", 1),
            ("Rejected draft", "rejected", 1), ("Saved with no draft", "saved", 0),
        )):
            listing = replace(LISTING, title=title, url=f"https://example.com/jobs/{index}", external_id=str(index))
            job = self.store.import_listing(listing)
            for draft in range(drafts):
                self.store.save_draft(job, str(draft), "edited")
            if stage != "new":
                self.store.update_status(job, stage)
        self.assertEqual(self.snapshot()["waiting_review"], 2)
        self.assertIn(b'href="/tracker?stage=review"', self.client.get("/activity").data)
        queue = self.client.get("/tracker?stage=review").data
        for included in (b"New draft", b"Saved draft"):
            self.assertIn(included, queue)
        for excluded in (b"Applied draft", b"Rejected draft", b"Saved with no draft"):
            self.assertNotIn(excluded, queue)
