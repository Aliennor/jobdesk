from datetime import date, datetime, timedelta, timezone
from http.client import IncompleteRead
import io
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
import zipfile

from jobdesk.drafting import NoProfileFacts, application_packet, prepare
from jobdesk.matching import classify
from jobdesk.pipeline import Scanner
from jobdesk.sources import Listing, SourceResult, collect
from jobdesk.store import Store
from jobdesk.web import create_app

BOARD = "greenhouse:example"
URL = "https://example.com/jobs/123"
LISTING = Listing(
    "123", "Working Student Data Analysis", "Example", "Munich, Germany",
    "Use Python for exploratory data analysis and maintain dashboards.", URL,
)
FACT = "I built a Python dashboard for a course project."
CV = b"%PDF-1.7\n%%EOF\n"


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"ADZUNA_APP_ID": "", "ADZUNA_APP_KEY": "", "OLLAMA_MODEL": ""})
        environment.start()
        self.addCleanup(environment.stop)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.settings = self.store.settings() | {"boards": [BOARD]}
        self.store.save_preference("search", self.settings)

    def collect(self, *records, scope="complete", board=BOARD):
        self.store.save_preference("search", self.settings | {"boards": [board]})
        scanner = Scanner(self.store, lambda source, settings: SourceResult(source, records, scope))
        return scanner.scan("test")[0]

    def test_repeated_listing_and_canonical_alias_keep_application_state(self):
        self.collect(LISTING)
        job_id = self.store.all_jobs()[0]["id"]
        self.store.update_status(job_id, "saved")
        self.store.save_draft(job_id, "A saved letter.", "edited")
        changed = Listing(**(vars(LISTING) | {"title": "Working Student Python", "url": URL + "/?utm_medium=feed"}))
        self.collect(changed)
        alias = Listing(**(vars(LISTING) | {"external_id": "second-id", "url": URL + "?utm_source=example#info"}))
        self.collect(alias, board="lever:example")
        self.assertEqual([job["id"] for job in self.store.all_jobs()], [job_id])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "saved")
        self.assertEqual(len(job["sources"]), 2)
        self.assertEqual(self.store.drafts(job_id)[0]["body"], "A saved letter.")
        self.assertEqual(len(self.store.events(job_id)), 1)

    def test_identical_titles_with_distinct_requisitions_are_kept(self):
        generic_application = "https://example.com/apply"
        first = Listing(**(vars(LISTING) | {"apply_url": generic_application}))
        other = Listing(**(vars(first) | {"external_id": "124", "url": "https://example.com/jobs/124"}))
        self.collect(first, other, board="lever:example")
        self.assertEqual(len(self.store.all_jobs()), 2)

    def test_canonical_collision_unifies_jobs_and_preserves_both_histories(self):
        changed_url = "https://example.com/jobs/124"
        other = Listing(**(vars(LISTING) | {"external_id": "124", "url": changed_url}))
        self.collect(LISTING, other)
        ids = {job["url"]: job["id"] for job in self.store.all_jobs()}
        first, second = ids[URL], ids[changed_url]
        first_letter, second_letter = "Letter one.", "Letter two."
        self.store.save_draft(first, first_letter, "edited")
        self.store.save_draft(second, second_letter, "edited")
        self.store.update_status(first, "applied", note="Submitted")
        self.store.update_status(second, "interview", note="Interview")
        moved = Listing(**(vars(LISTING) | {"url": changed_url}))
        self.collect(moved, other)
        job, = self.store.all_jobs()
        self.assertEqual(job["status"], "interview")
        self.assertIsNotNone(job["applied_on"])
        self.assertEqual(len(job["sources"]), 2)
        self.assertEqual(self.store.get_job(second)["id"], first)
        self.assertEqual(self.store.import_listing(LISTING), first)
        self.assertEqual([row["note"] for row in self.store.events(second)], ["Interview", "Submitted"])
        self.assertEqual([row["body"] for row in self.store.drafts(second)], [second_letter, first_letter])

    def test_lever_posting_and_its_provider_application_link_share_identity(self):
        posting = "https://jobs.lever.co/example/56e4c499-ef7c-47de-b389-972f1bc2342a"
        apply = f"{posting}/apply"
        external = Listing(**(vars(LISTING) | {"url": posting, "apply_url": apply}))
        manual = Listing(**(vars(LISTING) | {"url": apply}))
        first = self.store.import_listing(manual)
        self.collect(external, board="lever:example")
        job, = self.store.all_jobs()
        self.assertEqual((job["id"], job["url"]), (first, posting))

    def test_disabled_board_is_hidden_and_authoritative_details_control_closure(self):
        stale = Listing(**(vars(LISTING) | {"description": "Stale pasted notes."}))
        job_id = self.store.import_listing(stale)
        self.collect(LISTING)
        self.assertEqual(self.store.get_job(job_id)["description"], LISTING.description)
        self.assertEqual(self.store.inbox(self.settings, [])[0]["source"], BOARD)

        other = Listing(**(vars(LISTING) | {"external_id": "124", "url": "https://example.com/jobs/124"}))
        self.collect(LISTING, other)
        self.assertEqual(len(self.store.inbox(self.settings, [])), 2)
        disabled = self.settings | {"boards": []}
        self.store.save_preference("search", disabled)
        remaining, = self.store.inbox(disabled, [])
        self.assertEqual((remaining["id"], remaining["source"]), (job_id, "manual"))
        self.assertEqual(len(self.store.all_jobs()), 2)

        self.collect()
        self.collect()
        self.assertFalse(self.store.get_job(job_id)["available"])
        self.assertEqual(self.store.inbox(self.settings, []), [])

    def test_eligible_active_alias_supplies_displayed_match_evidence(self):
        remote = Listing(**(vars(LISTING) | {"location": "Berlin", "title": "Working Student Germany"}))
        local = Listing(**(vars(LISTING) | {"title": "Working Student Munich"}))
        lever = "lever:example"
        self.collect(remote)
        self.collect(local, board=lever)
        settings = self.settings | {"boards": [BOARD, lever]}
        self.store.save_preference("search", settings)
        job, = self.store.inbox(settings, [])
        self.assertEqual((job["source"], job["title"]), (lever, local.title))
        self.assertIn("Location matches Munich", job["reasons"])
        self.assertEqual(self.store.get_job(job["id"])["title"], local.title)

    def test_greenhouse_collector_isolates_invalid_envelopes_and_read_failures(self):
        personio = "personio:example"
        self.store.save_preference("search", self.settings | {"boards": [BOARD, personio]})
        good = {
            "id": 123, "title": LISTING.title, "absolute_url": URL,
            "location": {"name": "Munich"}, "content": LISTING.description,
        }
        xml = b"<workzag-jobs/>"
        scan = Scanner(self.store, lambda board, settings: collect(board, settings, mock_fetch))

        def mock_fetch(url):
            payload = xml if ".personio.de/" in url else greenhouse
            if isinstance(payload, Exception):
                raise payload
            return payload

        greenhouse = json.dumps({"jobs": [good]}).encode()
        scan.scan("test")
        job, = self.store.all_jobs()
        greenhouse = b'{"jobs":[]}'
        scan.scan("test")
        for failure in (b"[]", b'{"jobs":[{"id":123,"title":null}]}', IncompleteRead(b"[")):
            with self.subTest(failure=failure):
                greenhouse = failure
                scan.scan("test")
                run = self.store.scan_runs()[0]
                self.assertEqual(run["status"], "partial")
                self.assertEqual({row["source"]: row["scope"] for row in run["sources"]},
                                 {BOARD: "failed", personio: "complete"})
                self.assertEqual(self.store.get_job(job["id"])["sources"][0]["misses"], 1)

        greenhouse = json.dumps({"jobs": [good | {"location": {"name": None}, "content": None}]}).encode()
        xml = b'<?xml version="1.0" encoding="unrecognized"?><workzag-jobs/>'
        scan.scan("test")
        run = self.store.scan_runs()[0]
        self.assertEqual({row["source"]: row["scope"] for row in run["sources"]},
                         {BOARD: "complete", personio: "failed"})
        current = self.store.get_job(job["id"])
        self.assertEqual((current["location"], current["description"], current["sources"][0]["misses"]), ("", "", 0))

    def test_failed_and_limited_scans_keep_availability_and_report_scope(self):
        self.collect(LISTING)
        job_id = self.store.all_jobs()[0]["id"]
        self.collect()
        for scope in ["failed", "limited", "failed", "limited"]:
            with self.subTest(scope=scope):
                self.collect(scope=scope)
                listing = self.store.get_job(job_id)["sources"][0]
                self.assertEqual((listing["active"], listing["misses"]), (1, 1))
                self.assertEqual(self.store.scan_runs()[0]["sources"][0]["scope"], scope)

    def test_two_complete_misses_mark_source_inactive_and_seen_listing_recovers(self):
        self.collect(LISTING)
        job_id = self.store.all_jobs()[0]["id"]
        self.store.update_status(job_id, "saved")
        self.collect()
        self.assertTrue(self.store.get_job(job_id)["available"])
        self.collect()
        job = self.store.get_job(job_id)
        self.assertFalse(job["available"])
        self.assertEqual(job["sources"][0]["misses"], 2)
        self.assertEqual(job["status"], "saved")
        self.assertEqual(self.store.inbox(self.settings, []), [])
        self.collect(LISTING, scope="limited")
        self.assertTrue(self.store.get_job(job_id)["available"])
        self.assertEqual(self.store.get_job(job_id)["sources"][0]["misses"], 0)

    def test_missing_facts_and_invalid_model_output(self):
        with self.assertRaisesRegex(NoProfileFacts, "verified fact"):
            prepare(vars(LISTING), {"name": "", "facts": []})
        with (
            patch.dict(os.environ, {"OLLAMA_MODEL": "test-model", "OLLAMA_HOST": "http://127.0.0.1:11434"}),
            patch("jobdesk.drafting.select_with_ollama", side_effect=ValueError("Invalid selection")),
        ):
            draft = prepare(vars(LISTING), {"name": "Test Applicant", "facts": [FACT]})
        self.assertEqual(draft.method, "fallback")
        self.assertIn(FACT, draft.body)
        self.assertEqual(draft.evidence, (FACT,))

    def test_application_events_and_seven_day_followup(self):
        job_id = self.store.import_listing(LISTING)
        submitted = date(2026, 11, 25)
        self.store.update_status(job_id, "applied", note="Submitted in portal.", today=submitted)
        self.assertEqual(self.store.get_job(job_id)["follow_up"], "2026-12-02")
        self.store.update_status(job_id, "applied", follow_up="2026-12-05", today=submitted)
        self.store.update_status(job_id, "interview", follow_up="2026-12-06", today=submitted)
        job = self.store.get_job(job_id)
        self.assertEqual((job["status"], job["applied_on"], job["follow_up"]),
                         ("interview", "2026-11-25", "2026-12-06"))
        events = self.store.events(job_id)
        self.assertEqual([event["status"] for event in events], ["interview", "applied", "applied"])
        self.assertEqual(events[-1]["note"], "Submitted in portal.")
        with self.assertRaisesRegex(ValueError, "status changed"):
            self.store.update_status(job_id, "applied", "2026-12-08", expected_status="applied")
        self.assertEqual(self.store.get_job(job_id)["status"], "interview")

    def test_concurrent_scans_reuse_current_run(self):
        entered, release = Event(), Event()

        def block(source, settings):
            entered.set()
            release.wait(5)
            return SourceResult(source, (LISTING,))

        scanner = Scanner(self.store, block)
        scan_id, started = scanner.scan("manual", background=True)
        self.assertTrue(started)
        try:
            self.assertTrue(entered.wait(3))
            other_scanner = Scanner(Store(self.store.directory), lambda *_: self.fail("Duplicate collection"))
            self.assertEqual(other_scanner.scan("cli"), (scan_id, False))
            self.assertEqual(self.store.scan_runs()[0]["status"], "running")
        finally:
            release.set()
        for _ in range(100):
            if self.store.scan_runs()[0]["status"] == "complete":
                break
            Event().wait(0.02)
        self.assertEqual([(run["id"], run["status"]) for run in self.store.scan_runs()], [(scan_id, "complete")])

    def test_resume_reuses_saved_sources_and_original_search(self):
        self.collect(LISTING)
        tracked = self.store.all_jobs()[0]["id"]
        self.store.update_status(tracked, "applied", note="Submitted in portal.")
        candidate = Listing(**(vars(LISTING) | {"external_id": "new", "url": f"{URL}/new"}))
        second_board = "lever:example"
        original = self.settings | {"boards": [BOARD, second_board], "auto_draft": True, "internship_region": "europe"}
        self.store.save_preference("search", original | {"provider_secret": "do not checkpoint"})
        self.store.save_preference("profile", {"name": "Test Applicant", "facts": [FACT]})
        release = Event()
        apply_result = self.store.apply_result

        def collect_first(source, settings):
            if source == second_board:
                release.wait(5)
                return SourceResult(source)
            return SourceResult(source, (candidate,))

        def stop_after_commit(scan_id, result, settings):
            apply_result(scan_id, result, settings)
            release.set()
            raise KeyboardInterrupt

        with patch.object(self.store, "apply_result", side_effect=stop_after_commit), self.assertRaises(KeyboardInterrupt):
            Scanner(self.store, collect_first).scan("cli")
        interrupted = self.store.scan_runs(limit=1)[0]
        scan_id = interrupted["id"]
        checkpoint = self.store.scan_checkpoint(scan_id)
        self.assertEqual(checkpoint["settings"], original)
        self.assertEqual(checkpoint["checked_sources"], {BOARD: "complete"})
        apply_result(scan_id, SourceResult(BOARD), original)
        self.assertEqual(self.store.get_job(tracked)["misses"], 1)
        self.assertEqual(self.store.scan_runs(limit=1)[0]["sources"][0]["returned"], 1)

        self.store.save_preference("search", self.settings | {"boards": [], "locations": ["Berlin"]})
        calls = []

        def collect_pending(source, settings):
            calls.append((source, settings))
            return SourceResult(source, scope="failed")

        self.assertEqual(Scanner(self.store, collect_pending).scan_if_due(), (scan_id, True))
        self.assertEqual(calls, [(second_board, original)])
        run = self.store.scan_runs(limit=1)[0]
        self.assertEqual((run["id"], run["trigger"], run["started_at"], run["status"]), (
            scan_id, "cli", interrupted["started_at"], "partial",
        ))
        self.assertNotEqual(run["monitor_id"], interrupted["monitor_id"])
        self.assertEqual([source["source"] for source in run["sources"]], [BOARD, second_board])
        self.assertEqual(self.store.get_job(tracked)["misses"], 1)
        self.assertEqual([event["note"] for event in self.store.events(tracked)], ["Submitted in portal."])
        entry, = self.store.scan_checkpoint(scan_id)["drafts"]
        self.assertEqual(entry["outcome"], "prepared")
        self.assertEqual(self.store.get_job(entry["job_id"])["external_id"], candidate.external_id)

    def test_web_resumes_the_saved_draft_batch_with_current_job_state(self):
        records = tuple(Listing(**(vars(LISTING) | {
            "external_id": str(index), "url": f"{URL}/{index}", "title": f"Working Student Munich {index}",
        })) for index in range(4))
        other_board = "lever:example"
        berlin_aliases = tuple(Listing(**(vars(listing) | {
            "title": f"Working Student Berlin {listing.external_id}", "location": "Berlin",
        })) for listing in records)
        self.collect(*berlin_aliases, board=other_board)
        self.store.save_preference("search", self.settings | {"auto_draft": True})
        self.store.save_preference("profile", {"name": "Test Applicant", "facts": [FACT]})
        attempted = []

        def interrupted_prepare(job, profile, **options):
            attempted.append(job["id"])
            if len(attempted) == 2:
                raise KeyboardInterrupt
            return prepare(job, profile, **options)

        with patch("jobdesk.activity.prepare", side_effect=interrupted_prepare), self.assertRaises(KeyboardInterrupt):
            Scanner(self.store, lambda source, settings: SourceResult(source, records)).scan("cli")
        scan_id = self.store.scan_runs(limit=1)[0]["id"]
        entries = self.store.scan_checkpoint(scan_id)["drafts"]
        first, pending, applied = [entry["job_id"] for entry in entries]
        self.assertEqual(attempted, [first, pending])
        self.assertEqual([entry["outcome"] for entry in entries], ["prepared", None, None])

        self.store.save_draft(first, "My saved edits.", "edited")
        self.store.update_status(applied, "applied", note="Applied during the interruption.")
        self.store.save_preference("search", self.settings | {"boards": [other_board], "locations": ["Berlin"]})

        def unexpected_fetch(*args):
            self.fail("A saved source should not be fetched again.")

        scanner = Scanner(Store(self.store.directory), unexpected_fetch)
        client = create_app(self.store, scanner).test_client()
        for url in ("/", "/activity", "/scans"):
            self.assertIn(b"Resume scan", client.get(url).data)
        state = client.get("/activity/latest").get_json()["scan"]
        self.assertEqual((state["id"], state["status"], state["resumable"]), (scan_id, "interrupted", True))
        self.assertEqual((state["completed_sources"], state["completed_drafts"], state["planned_drafts"]), (1, 1, 3))
        self.assertEqual(client.get("/scans/latest").get_json()["status"], "interrupted")
        with client.session_transaction() as session:
            token = session["csrf"]
        with patch("jobdesk.activity.prepare", wraps=prepare) as resumed_prepare:
            response = client.post("/scans", data={"csrf_token": token, "from": "activity"}, follow_redirects=True)
            self.assertIn(b"Scan resumed.", response.data)
            for _ in range(150):
                run = self.store.scan_runs(limit=1)[0]
                if run["status"] == "complete":
                    break
                Event().wait(0.02)
            resumed_prepare.assert_called_once()
            self.assertEqual(resumed_prepare.call_args.args[0]["id"], pending)
            self.assertEqual(resumed_prepare.call_args.args[0]["source"], BOARD)

        self.assertEqual((run["id"], run["status"], run["detail"]), (scan_id, "complete", "Prepared 2 cover letters."))
        resumed = self.store.scan_checkpoint(scan_id)["drafts"]
        self.assertEqual([entry["job_id"] for entry in resumed], [first, pending, applied])
        self.assertEqual([entry["outcome"] for entry in resumed], ["prepared", "prepared", "unchanged"])
        self.assertEqual([draft["method"] for draft in self.store.drafts(first)], ["edited", "deterministic"])
        self.assertEqual(self.store.drafts(first)[0]["body"], "My saved edits.")
        self.assertEqual(len(self.store.drafts(pending)), 1)
        self.assertEqual(self.store.events(applied)[0]["note"], "Applied during the interruption.")
        self.assertTrue(all(not self.store.drafts(job["id"]) for job in self.store.all_jobs() if job["id"] not in {first, pending}))

    def test_resume_after_draft_outcome_write_rolls_back(self):
        self.store.save_preference("search", self.settings | {"auto_draft": True})
        self.store.save_preference("profile", {"name": "Test Applicant", "facts": [FACT]})
        with self.store.connection(write=True) as db:
            db.execute("""
                CREATE TRIGGER block_scan_draft_outcome BEFORE UPDATE ON scan_drafts
                WHEN NEW.outcome = 'prepared' BEGIN SELECT RAISE(ABORT, 'blocked scan outcome'); END
            """)
        scanner = Scanner(self.store, lambda source, settings: SourceResult(source, (LISTING,)))
        with self.assertLogs("jobdesk.pipeline", level="ERROR"):
            scan_id, _ = scanner.scan("cli")
        entry, = self.store.scan_checkpoint(scan_id)["drafts"]
        self.assertIsNone(entry["outcome"])
        self.assertEqual(self.store.drafts(entry["job_id"]), [])
        self.assertEqual(self.store.draft_activity()[0]["status"], "failed")
        with self.store.connection(write=True) as db:
            db.execute("DROP TRIGGER block_scan_draft_outcome")
        self.assertEqual(scanner.scan("cli"), (scan_id, True))
        self.assertEqual(len(self.store.drafts(entry["job_id"])), 1)
        entry, = self.store.scan_checkpoint(scan_id)["drafts"]
        self.assertEqual(entry["outcome"], "prepared")
        self.assertEqual(self.store.draft_activity()[0]["status"], "prepared")

    def test_scheduler_and_auto_draft_preserve_edited_letter(self):
        self.store.save_preference("profile", {"name": "Test Applicant", "facts": [FACT]})
        self.store.save_preference("search", self.settings | {"auto_draft": True})
        scanner = Scanner(self.store, lambda source, settings: SourceResult(source, (LISTING,)))
        scan_id, started = scanner.scan_if_due()
        self.assertTrue(started)
        run = self.store.scan_runs()[0]
        self.assertEqual((run["id"], run["trigger"], run["status"]), (scan_id, "scheduled", "complete"))
        job = self.store.inbox(self.settings, [FACT])[0]
        self.assertIn("Location matches Munich", job["reasons"])
        self.assertIn(FACT, self.store.drafts(job["id"])[0]["body"])
        self.store.save_draft(job["id"], "Edited text.", "edited")
        self.assertIsNone(scanner.scan_if_due())
        later = datetime.now(timezone.utc) + timedelta(hours=7)
        self.assertTrue(scanner.scan_if_due(current_time=later)[1])
        self.assertEqual(len(self.store.drafts(job["id"])), 2)
        self.assertEqual(self.store.drafts(job["id"])[0]["body"], "Edited text.")

    def test_automatic_drafting_defaults_off_and_caps_the_ranked_batch_at_three(self):
        records = tuple(Listing(**(vars(LISTING) | {
            "external_id": str(index), "url": f"{URL}/{index}", "title": f"Working Student Data {index}",
        })) for index in range(4))
        self.store.save_preference("profile", {"name": "Test Applicant", "facts": [FACT]})
        scanner = Scanner(self.store, lambda source, settings: SourceResult(source, records))
        scanner.scan("test")
        jobs = self.store.inbox(self.settings, [FACT])
        self.assertEqual(len(jobs), 4)
        self.assertTrue(all(not self.store.drafts(job["id"]) for job in jobs))

        self.store.save_preference("search", self.settings | {"auto_draft": True})
        scanner.scan("test")
        ranked = self.store.inbox(self.settings, [FACT])
        self.assertEqual([bool(self.store.drafts(job["id"])) for job in ranked], [True, True, True, False])

    def test_automatic_drafting_keeps_incomplete_and_confirmed_german_shortfalls_for_manual_review(self):
        descriptions = {
            "missing": "",
            "required": "Use Python for data analysis.\nGerman at C1 level is required.",
            "optional": "Use Python for data analysis.\nGerman at C1 level is a plus.",
        }
        records = tuple(Listing(**(vars(LISTING) | {
            "external_id": key, "url": f"{URL}/{key}", "description": description,
        })) for key, description in descriptions.items())
        self.store.save_preference("profile", {"name": "Test Applicant", "facts": [FACT], "german_cefr": "A2"})
        self.store.save_preference("search", self.settings | {"auto_draft": True})
        Scanner(self.store, lambda source, settings: SourceResult(source, records)).scan("test")
        jobs = self.store.inbox(self.settings, [FACT])
        self.assertEqual({job["external_id"]: bool(job["has_draft"]) for job in jobs}, {
            "missing": False, "required": False, "optional": True,
        })

    def test_service_entry_point_starts_a_scheduled_scan(self):
        self.store.save_preference("search", self.settings | {"boards": []})
        env = os.environ | {"JOBDESK_DATA_DIR": str(self.store.directory)}
        process = subprocess.Popen(
            [sys.executable, "-m", "jobdesk", "serve", "--port", "0"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(250):
                runs = self.store.scan_runs()
                if runs and runs[0]["status"] == "complete":
                    break
                self.assertIsNone(process.poll(), "Local service exited before completing its initial scan.")
                Event().wait(0.02)
            self.assertEqual(len(runs), 1)
            self.assertEqual((runs[0]["trigger"], runs[0]["status"], runs[0]["sources"]),
                             ("scheduled", "complete", []))
        finally:
            process.terminate()
            process.wait(timeout=5)

    def test_role_aliases_and_title_precedence(self):
        for title in ["Werkstudierende im Vertrieb", "Werkstudium IT", "Studentische Hilfskraft", "Working‑Student"]:
            self.assertEqual(classify(title, "intern"), "working-student", title)
        for title in ["Pflichtpraktikum in München", "Hochschulpraktikum Forschung", "Praktikumsstelle Vertrieb"]:
            self.assertEqual(classify(title), "internship", title)
        self.assertEqual(classify("Senior Internal Auditor"), "")

    def test_workspace_import_prepare_edit_download_and_track(self):
        app = create_app(self.store)
        app.testing = True
        client = app.test_client()
        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.post("/scans").status_code, 403)
        client.get("/import")
        with client.session_transaction() as session:
            token = session["csrf"]

        def post(path, **fields):
            return client.post(path, data={"csrf_token": token, **fields}, follow_redirects=True)

        self.assertEqual(post("/preferences/profile", name="Test Applicant", facts=FACT).status_code, 200)
        self.assertIn(b"CV attached", post("/preferences/cv", action="attach", cv=(io.BytesIO(CV), "my_cv.pdf")).data)
        response = post("/import", title=LISTING.title, employer=LISTING.employer, url=LISTING.url,
                        location=LISTING.location, description=LISTING.description)
        self.assertIn(b"Listing saved to your inbox", response.data)
        job_id = self.store.all_jobs()[0]["id"]
        root = f"/jobs/{job_id}"
        response = post(f"{root}/draft", version="0", action="prepare", language="en")
        self.assertIn(FACT.encode(), response.data)
        version = self.store.drafts(job_id)[0]["id"]
        self.assertIn(b"Cover letter saved", post(f"{root}/draft", version=str(version), action="save",
                                                 body="My reviewed cover letter.").data)
        packet = client.get(f"{root}/packet")
        self.addCleanup(packet.close)
        with zipfile.ZipFile(io.BytesIO(packet.data)) as archive:
            self.assertEqual(archive.read("cover-letter.txt"), b"My reviewed cover letter.\n")
            self.assertEqual(archive.read("my_cv.pdf"), CV)
        self.assertIn(b"My reviewed cover letter.", client.get(f"{root}/letter").data)
        self.assertIn(FACT.encode(), client.get(f"{root}/letter?version={version}").data)
        self.assertIn(b"Application tracker updated", post(f"{root}/status", status="applied", revision="0").data)
        follow_up = (date.today() + timedelta(days=7)).isoformat()
        self.assertIn(follow_up.encode(), client.get("/tracker").data)
        self.assertEqual(client.get("/scans").status_code, 200)

    def test_stale_draft_preserves_edits_and_export_links_pin_a_saved_version(self):
        job_id = self.store.import_listing(LISTING)
        self.store.save_draft(job_id, "First saved letter.", "edited")
        first = self.store.drafts(job_id)[0]["id"]
        client = create_app(self.store).test_client()
        root = f"/jobs/{job_id}"
        initial = client.get(root)
        self.assertIn(f'{root}/packet?version={first}'.encode(), initial.data)
        self.assertIn(f'{root}/letter?version={first}'.encode(), initial.data)
        self.assertIn(LISTING.title.encode(), client.get("/tracker?stage=new").data)
        with client.session_transaction() as session:
            token = session["csrf"]
        self.store.save_draft(job_id, "Latest saved letter.", "edited")
        latest = self.store.drafts(job_id)[0]["id"]

        response = client.post(f"{root}/draft", data={
            "csrf_token": token, "version": first, "action": "save", "body": "My unsaved letter.",
        })
        self.assertEqual(response.status_code, 409)
        for text in [b"Latest saved letter", b"Your unsaved edits", b"Latest saved letter.", b"My unsaved letter."]:
            self.assertIn(text, response.data)
        self.assertIn(f'name="version" value="{latest}"'.encode(), response.data)
        self.assertEqual(len(self.store.drafts(job_id)), 2)
        self.assertIn(b"First saved letter.", client.get(f"{root}/letter?version={first}").data)
        packet = client.get(f"{root}/packet?version={first}")
        self.addCleanup(packet.close)
        with zipfile.ZipFile(io.BytesIO(packet.data)) as archive:
            self.assertEqual(archive.read("cover-letter.txt"), b"First saved letter.")
        for route in ["letter", "packet"]:
            self.assertEqual(client.get(f"{root}/{route}?version=invalid").status_code, 404)

    def test_status_forms_reject_old_revisions_and_can_clear_followup(self):
        job_id = self.store.import_listing(LISTING)
        client = create_app(self.store).test_client()
        endpoint = f"/jobs/{job_id}/status"
        self.assertIn(b'name="revision" value="0"', client.get(f"/jobs/{job_id}").data)
        with client.session_transaction() as session:
            token = session["csrf"]

        def post(revision, *, inline=False, **fields):
            return client.post(endpoint, data={
                "csrf_token": token, "revision": revision, "from": "tracker" if inline else "",
                **fields,
            }, follow_redirects=True)

        post(0, status="applied")
        current = self.store.get_job(job_id)
        self.assertIsNotNone(current["follow_up"])
        first = current["revision"]
        self.assertIn(f'name="revision" value="{first}"'.encode(), client.get("/tracker").data)
        post(first, inline=True, status="applied", follow_up="2027-01-05")
        updated = self.store.get_job(job_id)["revision"]
        for inline in [False, True]:
            response = post(first, inline=inline, status="applied", follow_up="2027-01-06")
            self.assertIn(b"The application changed", response.data)
            self.assertEqual(self.store.get_job(job_id)["follow_up"], "2027-01-05")
        post(updated, inline=True, status="applied", follow_up="")
        self.assertIsNone(self.store.get_job(job_id)["follow_up"])
        self.assertEqual(len(self.store.events(job_id)), 3)

    def test_explicit_import_role_overrides_the_inferred_title(self):
        self.collect(LISTING)
        client = create_app(self.store).test_client()
        client.get("/import")
        with client.session_transaction() as session:
            token = session["csrf"]
        imported = client.post("/import", data={
            "csrf_token": token, "title": LISTING.title, "employer": LISTING.employer,
            "url": URL, "location": LISTING.location, "description": LISTING.description, "role": "internship",
        }, follow_redirects=True)
        self.assertIn(b'<span class="role-tag">Internship</span>', imported.data)
        self.assertIn(LISTING.title.encode(), client.get("/?role=internship").data)
        self.assertNotIn(LISTING.title.encode(), client.get("/?role=working-student").data)

    def test_scan_progress_is_visible_while_another_source_is_pending(self):
        second = "lever:example"
        self.store.save_preference("search", self.settings | {"boards": [BOARD, second]})
        release = Event()

        def fetch(source, settings):
            if source == BOARD:
                release.wait(5)
            return SourceResult(source)

        scanner = Scanner(self.store, fetch)
        app = create_app(self.store, scanner)
        scanner.scan("test", background=True)
        client = app.test_client()
        try:
            for _ in range(150):
                progress = client.get("/scans/latest").get_json()
                if progress["completed_sources"]:
                    break
                Event().wait(0.02)
            self.assertEqual(progress["status"], "running")
            self.assertEqual(progress["completed_sources"], 1)
            response = client.get("/scans")
            self.assertIn(b'data-scan-sources="1"', response.data)
            self.assertIn(second.encode(), response.data)
        finally:
            release.set()
            for _ in range(100):
                if self.store.scan_runs()[0]["status"] != "running":
                    break
                Event().wait(0.02)

    def test_packet_without_cv(self):
        with zipfile.ZipFile(application_packet("Letter", None)) as archive:
            self.assertEqual(archive.namelist(), ["cover-letter.txt"])


if __name__ == "__main__":
    unittest.main()
