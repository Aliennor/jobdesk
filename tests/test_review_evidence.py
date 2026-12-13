from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

from jobdesk.matching import german_language_review
from jobdesk.pipeline import Scanner
from jobdesk.sources import Listing, collect
from jobdesk.store import SCHEMA, Store
from jobdesk.web import create_app


BOARD = "personio:example"


def personio_xml(*positions):
    root = ET.Element("workzag-jobs")
    for job_id, title, body, fields in positions:
        position = ET.SubElement(root, "position")
        for name, value in {"id": job_id, "name": title, **fields}.items():
            ET.SubElement(position, name).text = value
        descriptions = ET.SubElement(position, "jobDescriptions")
        description = ET.SubElement(descriptions, "jobDescription")
        ET.SubElement(description, "name").text = "Requirements"
        ET.SubElement(description, "value").text = body
    return ET.tostring(root)


def locale_fetch(responses):
    def get(url):
        parsed = urlsplit(url)
        if parsed.hostname != "example.jobs.personio.de" or parsed.path != "/xml":
            raise AssertionError(f"Unexpected source URL {url}")
        locale, = parse_qs(parsed.query)["language"]
        response = responses[locale]
        if isinstance(response, Exception):
            raise response
        return response

    return get


class PersonioReviewTests(unittest.TestCase):
    def test_merges_exact_position_ids_using_populated_locale_and_optional_metadata(self):
        german = personio_xml(
            ("01", "Werkstudent", "<p>&nbsp;</p>", {
                "subcompany": "Example GmbH", "office": "Munich", "employmentType": "working-student",
            }),
            ("2", "Deutscher Titel", "<p>Deutscher Text.</p>", {}),
            ("3", "Deutscher Titel", "<p>Nur auf Deutsch.</p>", {}),
            ("4", "Nur im deutschen Feed", "", {}),
            ("5", "Deutscher Titel", "Du pflegst unsere Python-Dashboards. Mindestens C1 in Deutsch wird vorausgesetzt.", {}),
        )
        english = personio_xml(
            ("01", "Working Student", "<p>English requirements.</p>", {}),
            ("1", "English-only role", "", {}),
            ("2", "English title", "<p>English text.</p>", {}),
            ("3", "English title", "", {}),
            ("5", "English title", "Apply today.", {}),
        )
        result = collect(BOARD, {}, locale_fetch({"de": german, "en": english}))
        jobs = {listing.external_id: listing for listing in result.listings}
        self.assertEqual(result.scope, "complete")
        self.assertEqual(set(jobs), {"01", "1", "2", "3", "4", "5"})
        self.assertEqual(len(result.listings), len(jobs))
        self.assertEqual(jobs["01"], Listing(
            "01", "Working Student", "Example GmbH", "Munich", "Requirements\nEnglish requirements.",
            "https://example.jobs.personio.de/job/01", "working-student",
            "https://example.jobs.personio.de/job/01/apply",
        ))
        self.assertEqual(jobs["1"].description, "")
        self.assertEqual((jobs["2"].title, jobs["2"].description), ("English title", "Requirements\nEnglish text."))
        self.assertEqual((jobs["3"].title, jobs["3"].description), ("Deutscher Titel", "Requirements\nNur auf Deutsch."))
        self.assertIn("Mindestens C1 in Deutsch", jobs["5"].description)

    def test_duplicate_ids_keep_populated_description_and_fields_in_both_orders(self):
        full = ("42", "Working Student Analytics", "Build Python dashboards.", {"employmentType": "working-student"})
        blank = ("42", "Working Student", "", {"office": "Munich", "subcompany": "Example GmbH"})
        for positions in ((full, blank), (blank, full)):
            with self.subTest(positions=positions):
                responses = {"de": personio_xml(), "en": personio_xml(*positions)}
                result = collect(BOARD, {}, locale_fetch(responses))
                job, = result.listings
                self.assertEqual(result.scope, "complete")
                self.assertEqual(job.title, full[1])
                self.assertIn(full[2], job.description)
                self.assertEqual((job.location, job.employer, job.type_hint),
                                 ("Munich", "Example GmbH", "working-student"))

    def test_partial_and_failed_locales_preserve_evidence_and_do_not_count_as_misses(self):
        with TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.save_preference("search", store.settings() | {"boards": [BOARD]})
            full = "English requirements."
            position = ("42", "Battery Analytics", f"<p>{full}</p>", {
                "office": "Munich", "employmentType": "working-student",
            })
            second = ("43", "Working Student Data", "Other requirements.", {"office": "Munich"})
            empty = personio_xml()
            responses = {"de": empty, "en": personio_xml(position, second)}
            scanner = Scanner(store, lambda source, settings: collect(source, settings, locale_fetch(responses)))
            scanner.scan("test")
            jobs = {job["external_id"]: job["id"] for job in store.all_jobs()}
            store.update_status(jobs["42"], "saved", note="Review later.")
            store.save_draft(jobs["42"], "My letter.", "edited")

            responses["de"] = personio_xml((position[0], position[1], "", {}))
            responses["en"] = URLError("temporarily unavailable")
            scanner.scan("test")
            result, = store.scan_runs()[0]["sources"]
            self.assertEqual((result["scope"], result["returned"], result["eligible"]), ("limited", 1, 1))
            self.assertIn("English feed", result["detail"])
            job = store.get_job(jobs["42"])
            self.assertIn(full, job["description"])
            self.assertEqual((job["location"], job["type_hint"]), ("Munich", "working-student"))
            self.assertTrue(job["personio_coverage_limited"])
            self.assertFalse(job["source_unconfirmed"])
            client = create_app(store, scanner).test_client()
            self.assertIn(b"Battery Analytics", client.get("/").data)
            detail = client.get(f"/jobs/{jobs['42']}").data
            for expected in ("Partial Personio coverage", "Munich", full):
                self.assertIn(expected.encode(), detail)
            job = store.get_job(jobs["43"])
            self.assertTrue(job["source_unconfirmed"])
            self.assertEqual((job["available"], job["misses"]), (True, 0))

            responses["de"] = b"<unreadable>"
            scanner.scan("test")
            result, = store.scan_runs()[0]["sources"]
            self.assertEqual(result["scope"], "failed")
            self.assertIn("German feed", result["detail"])
            self.assertIn("English feed", result["detail"])
            self.assertTrue(store.get_job(jobs["42"])["source_unconfirmed"])
            self.assertEqual(store.get_job(jobs["42"])["misses"], 0)
            self.assertIn(b"Source confirmation needed", client.get("/tracker").data)
            self.assertIn(b"The latest check did not confirm this listing.",
                          client.get(f"/jobs/{jobs['42']}").data)

            responses.update(de=empty, en=empty)
            scanner.scan("test")
            job = store.get_job(jobs["42"])
            self.assertEqual((job["available"], job["misses"], job["source_unconfirmed"]), (True, 1, True))
            scanner.scan("test")
            result, = store.scan_runs()[0]["sources"]
            self.assertEqual((result["scope"], result["returned"]), ("complete", 0))
            self.assertFalse(store.get_job(jobs["42"])["available"])
            self.assertEqual(store.events(jobs["42"])[0]["note"], "Review later.")
            self.assertEqual(store.drafts(jobs["42"])[0]["body"], "My letter.")

    def test_manual_alias_uses_active_employer_confirmation(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_preference("search", store.settings() | {"boards": [BOARD]})
            apply_url = "https://example.jobs.personio.de/job/42/apply"
            job_id = store.import_listing(Listing(
                apply_url, "Working Student", "Example", "Munich", "Manual listing.", apply_url,
            ))
            remote = ("42", "Working Student", "Published listing.", {"office": "Berlin"})
            responses = {"de": personio_xml(), "en": personio_xml(remote)}
            scanner = Scanner(store, lambda source, settings: collect(source, settings, locale_fetch(responses)))
            scanner.scan("test")
            job, = store.all_jobs()
            self.assertEqual((job["id"], job["source"], job["source_unconfirmed"]), (job_id, "manual", False))
            responses.update(de=b"<unreadable>", en=URLError("temporarily unavailable"))
            scanner.scan("test")
            job = store.get_job(job_id)
            self.assertEqual((job["source"], job["available"], job["source_unconfirmed"]), ("manual", True, True))

    def test_legacy_listings_schema_migrates_in_place(self):
        with TemporaryDirectory() as directory:
            stamp = "2026-11-25T13:00:00+00:00"
            url = "https://example.jobs.personio.de/job/42"
            with closing(sqlite3.connect(Path(directory) / "workspace.sqlite3")) as legacy, legacy:
                legacy.executescript(SCHEMA.replace(", last_seen_scan_id INTEGER REFERENCES scans(id)", ""))
                self.assertNotIn("last_seen_scan_id", {column[1] for column in legacy.execute("PRAGMA table_info(listings)")})
                legacy.execute("INSERT INTO jobs (id, created_at, status) VALUES (7, ?, 'saved')", (stamp,))
                legacy.execute("""
                    INSERT INTO listings VALUES (?, '42', 7, 'Working Student', 'Example', 'Munich', '',
                                                 ?, '', '', ?, ?, 0, 1)
                """, (BOARD, url, stamp, stamp))
                legacy.execute("INSERT INTO drafts VALUES (1, 7, 'Prior draft', ?, 'edited', '[]')", (stamp,))

            store = Store(directory)
            self.assertIsNone(store.get_job(7)["last_seen_scan_id"])
            store.save_preference("search", store.settings() | {"boards": [BOARD]})
            listing = ("42", "Working Student", "Published in English.", {"office": "Munich"})
            responses = {"de": personio_xml(), "en": personio_xml(listing)}
            scanner = Scanner(store, lambda source, settings: collect(source, settings, locale_fetch(responses)))
            scan_id, _ = scanner.scan("test")
            job, = store.all_jobs()
            self.assertEqual((job["id"], job["status"], job["url"], job["last_seen_scan_id"]), (7, "saved", url, scan_id))
            self.assertEqual(store.drafts(7)[0]["body"], "Prior draft")


class LanguageReviewTests(unittest.TestCase):
    def test_detects_only_a_clear_german_cefr_minimum(self):
        for statement in (
            "German C1 is required.",
            "You need German at a C1 level.",
            "German proficiency (CEFR C1) is mandatory.",
            "German is required at CEFR C1.",
            "We require German language proficiency at level C1.",
            "C1-level German or above is required.",
            "Deutschkenntnisse auf mindestens C1-Niveau werden vorausgesetzt.",
            "Mindestens C1 in Deutsch.",
            "German (C1) and English (B2) are required.",
            "English is a plus and German C1 is required.",
        ):
            with self.subTest(statement=statement):
                note, = german_language_review(statement, "A2")
                self.assertEqual(note["label"], "German C1 required · Profile A2")
                self.assertEqual(note["evidence"], statement)
                self.assertTrue(note["attention"])
                for level in ("", "C1", "C2"):
                    note, = german_language_review(statement, level)
                    self.assertEqual(note["label"], "German C1 required")
                    self.assertFalse(note["attention"])

        for statement, level in (
            ("German language skills are required at B2 level.", "B2"),
            ("Deutschlevel mind. C2", "C2"),
        ):
            with self.subTest(statement=statement):
                note, = german_language_review(statement, "A2")
                self.assertEqual(note["label"], f"German {level} required · Profile A2")
                self.assertEqual(note["evidence"], statement)

    def test_distinguishes_independent_german_preference_and_minimum(self):
        notes = german_language_review("German C1 is preferred but German B2 is required.", "A2")
        self.assertEqual([note["label"] for note in notes], [
            "German mentioned as optional", "German B2 required · Profile A2",
        ])
        self.assertEqual(notes[1]["evidence"], "German B2 is required.")

    def test_optional_or_unknown_language_does_not_indicate_a_shortfall(self):
        for statement in (
            "You are fluent in English, German is a plus.",
            "Deutschkenntnisse (C1) sind von Vorteil.",
            "Preferred qualifications\nGerman C1",
            "Requirements\nGerman C1 and English B2 are preferred.",
            "Requirements\nGerman at least C1 and English B2 are not required.",
            "Nice to have:\n\nGerman C1 or higher.",
            "Requirements\nGerman C1 is not necessary.",
        ):
            with self.subTest(statement=statement):
                note, = german_language_review(statement, "A2")
                self.assertEqual(note["label"], "German mentioned as optional")
                self.assertFalse(note["attention"])

        for statement in (
            "Fluent German is required.",
            "German C1 or English C2 required.",
            "German C1 or equivalent professional experience is required.",
            "German C1 is required if you work with German clients.",
            "German C1 is only required for roles with client contact.",
            "German C1 is required for client-facing work.",
            "English C1 and fluent German are required.",
            "German proficiency is required at B2/C1.",
            "Excellent German skills (C1).",
            "No German C1 is required.",
        ):
            with self.subTest(statement=statement):
                note, = german_language_review(statement, "A2")
                self.assertEqual(note["label"], "German requirement to confirm")
                self.assertEqual(note["evidence"], statement)

        for text in ("Unser Team arbeitet in München.", "We are a German company.", "Wir bezahlen dein Deutschlandticket."):
            self.assertEqual(german_language_review(text, "A2"), [])

    def test_profile_job_and_tracker_show_live_review_with_older_saved_history(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_preference("profile", {"name": "Applicant", "facts": ["I built a Python dashboard."]})
            required = "Applicants need German C1."
            job_id = store.import_listing(Listing("a", "Working Student", "Example", "Munich",
                                                  required, "https://example.com/jobs/a"))
            missing_id = store.import_listing(Listing("b", "Intern", "Example", "Munich",
                                                      "", "https://example.com/jobs/b"))
            store.update_status(job_id, "applied", note="Original application note.")
            store.save_draft(job_id, "Original draft.", "edited")
            store.update_status(missing_id, "saved")
            client = create_app(store).test_client()
            self.assertIn(b"Original application note.", client.get(f"/jobs/{job_id}").data)
            tracker = client.get("/tracker").data
            self.assertIn(b"Applied", tracker)
            self.assertIn(b"German C1 required", tracker)
            self.assertNotIn(b"Profile A2", tracker)
            self.assertIn(b"Description missing", tracker)
            with client.session_transaction() as session:
                token = session["csrf"]

            def save_profile(**fields):
                return client.post("/preferences/profile", data={
                    "csrf_token": token, "name": "Applicant", "facts": "I built a Python dashboard.", **fields,
                }, follow_redirects=True)

            self.assertIn(b"Profile saved", save_profile(german_cefr="A2").data)
            self.assertEqual(store.profile()["german_cefr"], "A2")
            self.assertIn(b"Profile saved", save_profile().data)
            self.assertIn(b"Choose a valid German CEFR level", save_profile(german_cefr="D1").data)
            self.assertEqual(store.profile()["german_cefr"], "A2")
            for path in ("/", "/tracker", f"/jobs/{job_id}"):
                self.assertIn("German C1 required · Profile A2".encode(), client.get(path).data)
            detail = client.get(f"/jobs/{job_id}").data
            self.assertIn(f"<blockquote>{required}</blockquote>".encode(), detail)
            self.assertIn(b"Original application note.", detail)
            self.assertIn(b"Original draft.", detail)
            self.assertIn(b"Draft history (1)", detail)
            self.assertIn(b"Confirm the requirements on the employer page.", client.get(f"/jobs/{missing_id}").data)
            save_profile(german_cefr="")
            self.assertEqual(store.profile()["german_cefr"], "")
            self.assertNotIn(b"Profile A2", client.get("/tracker").data)


if __name__ == "__main__":
    unittest.main()
