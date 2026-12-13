import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import os

from jobdesk.assessment import assess, rank_assessed
from jobdesk.drafting import excerpted_focus, prepare, responsibility_text, role_focus_supported
from jobdesk.pipeline import Scanner
from jobdesk.quality import feedback_summary, latest_feedback
from jobdesk.sources import Listing, SourceResult
from jobdesk.store import Store, now
from jobdesk.web import create_app

BOARD = "greenhouse:example"
FACT = "I used Python to build a data quality checker."


def posting(external_id, description, title="Working Student Data Engineering"):
    return Listing(external_id, title, "Fixture Employer", "Munich, Germany", description,
                   f"https://example.com/jobs/{external_id}")


class AssessmentTests(unittest.TestCase):
    def test_explicit_conflicts_and_professional_evidence_are_quoted(self):
        description = (
            "Requirements\nPython or TypeScript\nAt least 18 hours per week\nAt least 6 months\n"
            "German C1 is required.\nRequired work authorization.\nStart date: 2026-12-01."
        )
        result = assess(vars(posting("a", description)), {
            "facts": [FACT, "I have never used TypeScript."], "german_cefr": "A2",
            "search_preferences": {"weekly_hours": "14", "available_months": "5", "work_authorization": "no",
                                   "available_from": "2026-12-15"},
        }, ["Munich"])
        self.assertTrue(result["blocked"])
        findings = {item["label"]: item for item in result["requirements"]}
        for label in ("Weekly hours", "Minimum duration", "Start date", "Work authorization"):
            self.assertEqual(findings[label]["status"], "conflict")
            self.assertIn(findings[label]["quote"], description)
        self.assertEqual(findings["German C1 required · Profile A2"]["status"], "conflict")
        self.assertEqual(findings["Python / TypeScript"]["status"], "match")
        self.assertEqual(findings["Python / TypeScript"]["evidence"], FACT)

    def test_uncertain_values_do_not_block_and_alternatives_are_scoped(self):
        result = assess(vars(posting("a", "Up to 20 hours per week. Python and React experience required, remote or hybrid.")),
                        {"facts": [FACT], "search_preferences": {"weekly_hours": "10"}})
        self.assertFalse(result["blocked"])
        findings = {item["label"]: item for item in result["requirements"]}
        self.assertEqual(findings["Python / React"]["status"], "confirm")
        self.assertEqual(findings["Weekly hours"]["status"], "confirm")

    def test_negated_preferred_and_conditional_requirements_do_not_block(self):
        profile = {"facts": [FACT], "search_preferences": {
            "weekly_hours": "10", "available_months": "3", "work_authorization": "no",
        }}
        for description in (
            "Work authorization is not required. No requirement to work at least 20 hours per week.",
            "If applying from abroad, work authorization is required. At least six months or 3 months for interns.",
            "Requirements\nPython experience\nPreferred qualifications\nAt least 20 weekly hours\nAt least six months",
        ):
            with self.subTest(description=description):
                self.assertFalse(assess(vars(posting("a", description)), profile)["blocked"])
        result = assess(vars(posting("b", "Requirements\nAt least 20 weekly hours\nAt least six months")), profile)
        self.assertEqual(sum(row["hard"] for row in result["requirements"]), 2)
        result = assess(vars(posting("c", "Experience with Python, SQL, or Java. German B2 required. Fluent German for some assignments.")),
                        profile | {"german_cefr": "C1"})
        self.assertTrue(any(row["status"] == "match" and "B2" in row["label"] for row in result["requirements"]))
        self.assertTrue(any(row["status"] == "match" and "Python" in row["label"] for row in result["requirements"]))
        self.assertFalse(assess(vars(posting("d", "Python is not used in this role.")), profile)["strong"])
        self.assertFalse(assess(vars(posting("e", "Python is required.")), {"facts": ["I have no hands-on Python experience."]})["strong"])

    def test_contiguous_focus_rejects_invented_relationships(self):
        description = "Build automated testing tools. Work alongside the kernel team."
        self.assertTrue(role_focus_supported("building automated testing tools", description, "en"))
        self.assertFalse(role_focus_supported("building automated kernel tools", description, "en"))
        self.assertTrue(role_focus_supported("die Auswertung von Messdaten", "Aufgaben: Auswertung von Messdaten.", "de"))
        self.assertEqual(excerpted_focus("Help build Python tools for data tests.", [FACT], "en"),
                         "helping build Python tools for data tests")
        self.assertEqual(excerpted_focus("Help build a swimming pool.", [FACT], "en"), "")
        self.assertEqual(excerpted_focus("Use Python to e.g. build prototypes.", [FACT], "en"), "")
        text = "Responsibilities\nBuild Python testing tools\nBenefits\nUse Python training credits."
        self.assertNotIn("credits", responsibility_text(text))
        self.assertEqual(excerpted_focus(text, [FACT], "en"), "building Python testing tools")

    def test_feedback_is_local_and_uses_latest_decision(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            job_id = store.import_listing(posting("a", "Python experience is required."))
            app = create_app(store)
            client = app.test_client()
            self.assertEqual(client.get(f"/jobs/{job_id}").status_code, 200)
            with client.session_transaction() as session:
                token = session["csrf"]
            response = client.post(f"/jobs/{job_id}/fit-feedback", data={
                "decision": "worth-applying", "edit_minutes": "12", "feedback_version": "0", "csrf_token": token,
            })
            self.assertEqual(response.status_code, 303)
            feedback = latest_feedback(store)
            self.assertEqual(feedback[job_id]["edit_minutes"], 12)
            self.assertEqual(store.get_job(job_id)["status"], "new")
            self.assertEqual(store.events(job_id), [])
            profile = store.profile() | {"facts": [FACT]}
            ranked = rank_assessed(store.inbox(store.settings(), profile["facts"]), profile)
            self.assertEqual(feedback_summary(ranked, feedback)["groups"]["working-student"]["worth_applying"], 1)
            self.assertEqual(client.get("/shortlist").status_code, 200)
            client.post(f"/jobs/{job_id}/fit-feedback", data={
                "decision": "skip", "edit_minutes": "20", "feedback_version": "0", "csrf_token": token,
            })
            self.assertEqual(latest_feedback(store)[job_id]["decision"], "worth-applying")

    def test_scan_keeps_confirmed_conflict_in_inbox_without_drafting_it(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "ADZUNA_APP_ID": "", "ADZUNA_APP_KEY": "", "OLLAMA_MODEL": "",
        }):
            store = Store(directory)
            store.save_preference("search", store.settings() | {"boards": [BOARD], "auto_draft": True})
            store.save_preference("profile", {"name": "Fixture", "facts": [FACT], "search_preferences": {"weekly_hours": "12"}})
            records = (posting("a", "Python experience. At least 18 hours per week."),
                       posting("b", "Build Python applications. Flexible hours."))
            scan_id, started = Scanner(store, lambda source, _: SourceResult(source, records)).scan("test")
            self.assertTrue(started)
            self.assertEqual(store.scan_runs(scan_id=scan_id)[0]["status"], "complete")
            jobs = {job["external_id"]: job for job in store.all_jobs()}
            self.assertEqual(set(jobs), {"a", "b"})
            self.assertFalse(jobs["a"]["has_draft"])
            self.assertTrue(jobs["b"]["has_draft"])

    def test_profile_route_and_english_opening_reach_job_and_packet(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"OLLAMA_MODEL": ""}):
            store = Store(directory)
            job_id = store.import_listing(posting("a", "Build Python tools for data validation. At least 20 hours per week."))
            client = create_app(store).test_client()
            client.get("/preferences")
            with client.session_transaction() as session:
                form = {"csrf_token": session["csrf"], "name": "Fixture", "facts": FACT}
            for update in ({"weekly_hours": "15"}, {"weekly_hours": "1a"}, {}):
                self.assertEqual(client.post("/preferences/profile", data=form | update).status_code, 303)
                self.assertEqual(store.profile()["search_preferences"]["weekly_hours"], "15")
            self.assertIn(b"Saved availability is up to 15 hours", client.get(f"/jobs/{job_id}").data)
            self.assertIn(b"Use profile value", client.get(f"/jobs/{job_id}/application-packet").data)
            response = client.post(f"/jobs/{job_id}/draft", data=form | {
                "action": "prepare", "version": "0", "language": "en",
            })
            self.assertEqual(response.status_code, 303)
            self.assertIn("building Python tools for data validation", store.drafts(job_id)[0]["body"])
            self.assertEqual(client.post(f"/jobs/{2**70}/fit-feedback", data=form).status_code, 404)

    def test_skip_saved_during_generation_wins_the_draft_transaction(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"ADZUNA_APP_ID": "", "ADZUNA_APP_KEY": ""}):
            store = Store(directory)
            store.save_preference("search", store.settings() | {"boards": [BOARD], "auto_draft": True})
            store.save_preference("profile", {"name": "Fixture", "facts": [FACT]})
            client = create_app(store).test_client()
            client.get("/preferences")
            with client.session_transaction() as session:
                token = session["csrf"]

            def skip_during_draft(job, profile, **options):
                response = client.post(f"/jobs/{job['id']}/fit-feedback", data={
                    "decision": "skip", "feedback_version": "0", "csrf_token": token,
                })
                self.assertEqual(response.status_code, 303)
                return prepare(job, profile, allow_model=False, **options)

            source = lambda source, _: SourceResult(source, (posting("a", "Build Python data tools."),))
            with patch("jobdesk.activity.prepare", side_effect=skip_during_draft):
                scan_id, _ = Scanner(store, source).scan("test")
            self.assertEqual(store.scan_checkpoint(scan_id)["drafts"][0]["outcome"], "unchanged")
            self.assertFalse(store.all_jobs()[0]["has_draft"])
            self.assertNotIn(b"Fixture Employer", client.get("/shortlist").data)
            self.assertIn(b"Fixture Employer", client.get("/shortlist?skipped=1").data)

    def test_workspace_cli_reports_ranking_change_separately_from_labels(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.save_preference("profile", {"name": "Fixture", "facts": [FACT]})
            strong = store.import_listing(posting("strong", "Python required.", "Working Student Strong Role"))
            for index in range(5):
                store.import_listing(posting(str(index), "Develop specialized data quality checker tools."))
            with store.connection(write=True) as db:
                db.execute("INSERT INTO fit_feedback (job_id, decision, created_at) VALUES (?, ?, ?)",
                           (strong, "worth-applying", now()))
            cli = Path(__file__).resolve().parents[1] / "scripts/evaluate-drafting-models.py"
            result = subprocess.run([sys.executable, str(cli), "--workspace", directory], capture_output=True,
                                    text=True, check=True, timeout=10)
            audit = json.loads(result.stdout)["workspace_audit"]
            self.assertEqual(audit["baseline"]["groups"]["working-student"]["labeled"], 0)
            self.assertEqual(audit["evidence_ranking"]["groups"]["working-student"]["worth_applying"], 1)
            page = create_app(store).test_client().get("/shortlist").data
            self.assertLess(page.index(b"Working Student Strong Role"), page.index(b"Working Student Data Engineering"))
