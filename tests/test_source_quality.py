from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from jobdesk.matching import ROLE_LABELS
from jobdesk.source_quality import (
    CHECK_BATCH, NoRedirects, _check_posting, _request_posting, posting_status, posting_statuses, public_posting,
    source_coverage,
)
from jobdesk.sources import EXPANDED_BOARDS, Listing, SourceResult
from jobdesk.store import Store
from jobdesk.web import create_app


NUNATAK = "personio:nunatak"
TNG = "personio:tngtech"
OTHER = "greenhouse:example"
ROLE = "Data & AI Intern (m/f/d)"
URL = "https://nunatak.jobs.personio.de/job/2383478"
LISTING = Listing("2383478", ROLE, "Nunatak", "München", "Work with data and AI.", URL, "", URL + "/apply")
LIVE_HTML = "<main><h1>Data &amp; AI Intern (m/f/d)</h1><form></form></main>"


class SourceCoverageTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"ADZUNA_APP_ID": "", "ADZUNA_APP_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.settings = self.store.settings() | {"boards": [NUNATAK, OTHER]}
        self.store.save_preference("search", self.settings)
        app = create_app(self.store)
        app.testing = True
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["csrf"] = "test-token"

    def scan(self, *results):
        scan_id = self.store.start_scan("test")
        for result in results:
            self.store.apply_result(scan_id, result, self.settings)
        self.store.finish_scan(scan_id, "complete")
        return scan_id

    def post(self, path, **fields):
        return self.client.post(path, data={"csrf_token": "test-token", **fields})

    def job_with_draft(self, number, *, listing=LISTING):
        url = f"https://nunatak.jobs.personio.de/job/{number}"
        job_id = self.store.import_listing(replace(
            listing, external_id=str(number), url=url, apply_url=url + "/apply",
        ))
        self.store.save_draft(job_id, "A saved letter", "edited")
        return job_id

    def test_coverage_deduplicates_canonical_jobs_and_keeps_incomplete_evidence_separate(self):
        duplicate = replace(LISTING, external_id="other-import", url=URL + "?utm_source=board")
        unique_url = "https://nunatak.jobs.personio.de/job/99"
        unique = replace(LISTING, external_id="99", url=unique_url, apply_url=unique_url + "/apply")
        irrelevant = replace(LISTING, external_id="49", url="https://example.com/49", title="Head of Finance")
        stale = replace(LISTING, external_id="98", url="https://example.com/98", apply_url="")
        self.scan(SourceResult(NUNATAK, (LISTING, duplicate, unique, irrelevant, stale)),
                  SourceResult(OTHER, (replace(LISTING, external_id="second-board"),)))
        self.scan(SourceResult(OTHER, scope="failed", detail="Provider timed out."))
        tracked_id = next(job["id"] for job in self.store.all_jobs() if job["url"] == URL)
        self.store.save_draft(tracked_id, "Draft", "edited")
        with self.store.connection(write=True) as db:
            db.execute("UPDATE listings SET last_seen = '2000-01-01T00:00:00+00:00' WHERE external_id = '98'")

        coverage = {row["id"]: row for row in source_coverage(self.store, self.settings)}
        self.assertEqual([coverage[NUNATAK][key] for key in ("matches", "unique", "shared", "tracked")], [2, 1, 1, 1])
        self.assertEqual([coverage[OTHER][key] for key in ("matches", "unique", "shared", "tracked")], [1, 0, 1, 1])
        self.assertEqual(coverage[OTHER]["latest"]["scope"], "failed")
        self.assertEqual(coverage[OTHER]["latest"]["returned"], 0)
        page = self.client.get("/sources").get_data(as_text=True)
        self.assertIn("Tracker evidence", page)
        self.assertIn("Provider timed out.", page)
        self.assertIn("Recommended sources", page)
        self.assertIn("Search LinkedIn Jobs", page)
        self.assertIn("https://www.linkedin.com/jobs/search/?keywords=Werkstudent+Data+Engineering", page)

    def test_board_coverage_uses_canonical_manual_role_override(self):
        listing = replace(LISTING, title="Data Analyst")
        self.scan(SourceResult(NUNATAK, (listing,)))
        coverage = {row["id"]: row for row in source_coverage(self.store, self.settings)}
        self.assertEqual(coverage[NUNATAK]["matches"], 0)

        job_id = self.store.import_listing(replace(
            listing, external_id="manual-alias", url=listing.apply_url, apply_url="",
            type_hint=ROLE_LABELS["internship"],
        ))
        job, = self.store.inbox(self.settings, ())
        self.assertEqual((job["id"], job["source"], job["role"]), (job_id, NUNATAK, "internship"))
        coverage = {row["id"]: row for row in source_coverage(self.store, self.settings)}
        self.assertEqual(coverage[NUNATAK]["unique"], 1)
        self.assertNotIn("manual", coverage)

    def test_enabling_recommendation_is_csrf_protected_idempotent_and_preserves_search(self):
        saved = self.settings | {"locations": ["Garching"], "keywords": ["robotics"], "custom": {"keep": True}}
        self.store.save_preference("search", saved)
        self.assertEqual(self.client.post("/sources/enable", data={"source": TNG}).status_code, 403)
        cross_site = self.client.post("/sources/enable", data={"source": TNG, "csrf_token": "test-token"},
                                      headers={"Origin": "https://untrusted.example"})
        self.assertEqual(cross_site.status_code, 403)
        self.assertEqual(self.post("/sources/enable", source="personio:unlisted").status_code, 400)
        self.assertEqual(self.store.settings(), saved)
        for _ in range(2):
            self.assertEqual(self.post("/sources/enable", source=TNG).status_code, 303)
        self.assertEqual(self.store.settings(), saved | {"boards": [NUNATAK, OTHER, TNG]})

    def test_expanded_group_can_be_enabled_from_sources(self):
        self.assertEqual(self.client.post("/sources/enable-expanded").status_code, 403)
        for _ in range(2):
            self.assertEqual(self.post("/sources/enable-expanded").status_code, 303)
        self.assertEqual(self.store.settings()["boards"], [NUNATAK, OTHER, *EXPANDED_BOARDS])
        self.assertEqual(public_posting("https://www.amazon.jobs/en/jobs/10423520/software-intern").identity,
                         ("enterprise", "amazon", "10423520"))
        self.assertEqual(public_posting("https://jobs.smartrecruiters.com/BoschGroup/744000163631520-paid-internship").identity,
                         ("smartrecruiters", "boschgroup", "744000163631520"))

    def test_individual_check_keeps_history_and_rechecks_only_after_expiry_or_source_change(self):
        self.scan(SourceResult(NUNATAK, (LISTING,)))
        job, = self.store.all_jobs()
        job_id = job["id"]
        self.store.update_status(job_id, "saved", note="Keep this.")
        self.store.save_draft(job_id, "My letter", "edited")
        with patch("jobdesk.source_quality._request_posting", return_value=(404, "")) as get:
            self.assertIsNone(posting_status(self.store, self.store.get_job(job_id)))
            self.assertEqual(self.client.post(f"/sources/confirm/{job_id}").status_code, 403)
            self.assertEqual(self.post(f"/sources/confirm/{job_id}").status_code, 303)
            self.assertEqual(self.post(f"/sources/confirm/{job_id}").status_code, 303)
            get.assert_called_once_with(public_posting(LISTING.apply_url))
            page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
            self.assertIn("Posting closed or missing", page)
            self.assertEqual(get.call_count, 1)
            self.assertEqual(posting_status(self.store, self.store.get_job(job_id))["state"], "closed")
            self.assertEqual(self.store.get_job(job_id)["status"], "saved")
            self.assertEqual(self.store.drafts(job_id)[0]["body"], "My letter")
            self.assertEqual(self.store.events(job_id)[0]["note"], "Keep this.")

            expired = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            with self.store.connection(write=True) as db:
                db.execute("UPDATE posting_checks SET checked_at = ?", (expired,))
            self.assertIsNone(posting_status(self.store, self.store.get_job(job_id)))
            self.post(f"/sources/confirm/{job_id}")
            self.assertEqual(get.call_count, 2)

            updated = replace(LISTING, apply_url=LISTING.apply_url + "?language=en")
            self.scan(SourceResult(NUNATAK, (updated,)))
            self.assertIsNone(posting_status(self.store, self.store.get_job(job_id)))
            self.post(f"/sources/confirm/{job_id}")
            self.assertEqual(get.call_count, 3)
            self.assertEqual(get.call_args.args, (public_posting(updated.apply_url),))

    def test_queue_is_bounded_and_checks_only_due_review_jobs(self):
        jobs = [self.job_with_draft(1000 + index) for index in range(CHECK_BATCH + 2)]
        applied = self.job_with_draft(7000)
        self.store.update_status(applied, "applied")
        not_shortlisted = self.store.import_listing(LISTING)
        unsupported = self.store.import_listing(replace(
            LISTING, url="https://other.example/job/1", apply_url="", external_id="1",
        ))
        self.store.save_draft(unsupported, "My letter", "edited")
        with patch("jobdesk.source_quality._request_posting", return_value=(200, LIVE_HTML)) as get:
            page = self.client.get("/sources").get_data(as_text=True)
            self.assertIn(f"Check next {CHECK_BATCH} links", page)
            self.assertIn("Posting unverified", page)
            get.assert_not_called()
            self.assertEqual(self.post("/sources/confirm").status_code, 303)
            self.assertEqual(get.call_count, CHECK_BATCH)
            self.assertEqual(self.post("/sources/confirm").status_code, 303)
            self.assertEqual(get.call_count, len(jobs))
            self.assertEqual(self.post("/sources/confirm").status_code, 303)
            self.assertEqual(get.call_count, len(jobs))
            self.post(f"/sources/confirm/{unsupported}")
            self.assertEqual(get.call_count, len(jobs))
        self.assertIsNone(posting_status(self.store, self.store.get_job(applied)))
        self.assertIsNone(posting_status(self.store, self.store.get_job(not_shortlisted)))

    def test_provider_listing_cannot_check_another_board_or_requisition(self):
        other_board = replace(
            LISTING, external_id="100", url="https://nunatak.jobs.personio.de/job/100",
            apply_url="https://tngtech.jobs.personio.de/job/100/apply",
        )
        other_job = replace(
            LISTING, external_id="101", url="https://nunatak.jobs.personio.de/job/101",
            apply_url="https://nunatak.jobs.personio.de/job/102/apply",
        )
        self.scan(SourceResult(NUNATAK, (other_board, other_job)))
        with patch("jobdesk.source_quality._request_posting", return_value=(200, LIVE_HTML)) as get:
            for job in self.store.all_jobs():
                self.assertEqual(self.post(f"/sources/confirm/{job['id']}").status_code, 303)
                self.assertEqual(posting_status(self.store, job)["state"], "live")
            self.assertEqual(
                {call.args[0].url for call in get.call_args_list},
                {other_board.url, other_job.url},
            )

    def test_unsupported_application_falls_back_and_batch_reads_cache_without_network(self):
        self.scan(SourceResult(NUNATAK, (replace(LISTING, apply_url="https://external.example/apply"),)))
        job, = self.store.all_jobs()
        missing = self.job_with_draft(1)
        unsupported = self.store.import_listing(replace(
            LISTING, external_id="unverified", url="https://external.example/other-job", apply_url="",
        ))
        jobs = self.store.all_jobs()
        with patch("jobdesk.source_quality._request_posting", return_value=(404, "")) as get:
            self.assertEqual(self.post(f"/sources/confirm/{job['id']}").status_code, 303)
            get.assert_called_once_with(public_posting(LISTING.url))
            statuses = posting_statuses(self.store, iter(jobs))
            self.assertEqual(statuses[job["id"]]["state"], "closed")
            self.assertIn("Checked the official listing link.", statuses[job["id"]]["detail"])
            self.assertIn("application link is unverified", statuses[job["id"]]["detail"])
            self.assertIsNone(statuses[missing])
            self.assertIsNone(statuses[unsupported])
            expired = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            with self.store.connection(write=True) as db:
                db.execute("UPDATE posting_checks SET checked_at = ?", (expired,))
            self.assertEqual(posting_statuses(self.store, jobs), dict.fromkeys(statuses))
            self.assertEqual(get.call_count, 1)


class PublicPostingTest(unittest.TestCase):
    def test_blocks_unsupported_hosts_and_paths_and_drops_query_data(self):
        for url in (
            "http://nunatak.jobs.personio.de/job/1",
            "https://nunatak.jobs.personio.de:443/job/1",
            "https://user@nunatak.jobs.personio.de/job/1",
            "https://nunatak.jobs.personio.de.evil.invalid/job/1",
            "https://null.nunatak.jobs.personio.de/job/1",
            "https://127.0.0.1/job/1",
            "https://nunatak.jobs.personio.de/",
            "https://nunatak.jobs.personio.de/xml?language=en",
            "https://nunatak.jobs.personio.de/job/%2F1",
            "https://nunatak.jobs.personio.de/job/1/../../",
            "https://careers.celonis.com/join-us/open-positions/job-detail?jobId=123&jobId=456",
        ):
            with self.subTest(url=url):
                self.assertIsNone(public_posting(url))
        clean = public_posting(URL + "/apply?language=en&email=someone%40example.com#details")
        self.assertEqual(clean.url, URL + "/apply?language=en")

    def test_redirect_does_not_follow_location_and_request_contains_no_application_data(self):
        target = public_posting(URL + "?private=omit")
        self.assertIsNone(NoRedirects().redirect_request(None, None, 302, "", {}, "https://untrusted.example"))
        with patch("jobdesk.source_quality.build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = HTTPError(target.url, 302, "Moved", {"Location": "https://untrusted.example"}, None)
            self.assertEqual(_request_posting(target), (302, ""))
        self.assertEqual(opener.open.call_count, 1)
        sent = opener.open.call_args.args[0]
        self.assertEqual((sent.get_method(), sent.full_url, sent.data), ("GET", URL, None))
        self.assertNotIn("Cookie", sent.headers)
        self.assertNotIn("Authorization", sent.headers)
        self.assertNotIn("Referer", sent.headers)

    def test_live_missing_explicit_closure_and_transient_outcomes(self):
        target = public_posting(URL + "/apply")
        for status, body, expected in (
            (200, LIVE_HTML, "live"),
            (200, "<h1>This job is no longer available.</h1>", "closed"),
            (200, "<h1>Careers</h1><p>Browse open positions.</p>", "unresolved"),
            (200, '<link rel="canonical" href="/"><h1>This job is no longer available.</h1>', "unresolved"),
            (200, "<h1>Data &amp; AI Intern (m/f/d)</h1>", "unresolved"),
            (302, "", "unresolved"),
            (404, "", "closed"),
            (410, "", "closed"),
            (429, "", "unresolved"),
            (503, "", "unresolved"),
        ):
            with self.subTest(status=status, body=body):
                with patch("jobdesk.source_quality._request_posting", return_value=(status, body)):
                    self.assertEqual(_check_posting(target, ROLE)[0], expected)
        with patch("jobdesk.source_quality._request_posting", side_effect=URLError("timed out")):
            self.assertEqual(_check_posting(target, ROLE)[0], "unresolved")

    def test_verified_provider_canonical_links_and_translated_application_pages(self):
        greenhouse = "https://job-boards.eu.greenhouse.io/agilerobotsse/jobs/5020629101"
        canonical = f'<link rel="canonical" href="{greenhouse.replace("https://", "http://", 1)}">'
        with patch("jobdesk.source_quality._request_posting", return_value=(200, canonical + LIVE_HTML)):
            self.assertEqual(_check_posting(public_posting(greenhouse), ROLE)[0], "live")
        personio = f'<link rel="canonical" href="{URL}?language=de"><h1>Übersetzter Titel</h1>'
        personio += '<h2 data-test-id="application-header">Deine Bewerbung</h2><form></form>'
        with patch("jobdesk.source_quality._request_posting", return_value=(200, personio)):
            self.assertEqual(_check_posting(public_posting(URL + "/apply"), ROLE)[0], "live")

    def test_curated_employer_pages_require_the_exact_path_and_an_application_form(self):
        connic = "https://connic.co/careers/working-student-software-engineering"
        avelios = "https://www.avelios.com/careers/working-student-machine-learning-all-genders"
        self.assertIsNone(public_posting("https://connic.co/careers/other-role"))
        self.assertIsNone(public_posting("https://www.avelios.com/careers/other-role"))
        for url, heading in ((connic, "Apply for this role"), (avelios, "Auf diese Stelle bewerben")):
            target = public_posting(url)
            page = f"<h1>{target.title}</h1><form></form>"
            with patch("jobdesk.source_quality._request_posting", return_value=(200, page)):
                self.assertEqual(_check_posting(target, "Saved title")[0], "unresolved")
            with patch("jobdesk.source_quality._request_posting", return_value=(200, page + f"<h2>{heading}</h2>")):
                self.assertEqual(_check_posting(target, "Saved title")[0], "live")


if __name__ == "__main__":
    unittest.main()
