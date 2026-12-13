from io import BytesIO
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from jobdesk.application_forms import check_application_form
from jobdesk.sources import Listing, SourceResult
from jobdesk.store import Store
from jobdesk.web import create_app


def fixture_pdf(text):
    stream = BytesIO()
    canvas = Canvas(stream)
    canvas.drawString(72, 750, text)
    canvas.save()
    return stream.getvalue()


class PacketTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.store.save_preference("search", self.store.settings() | {"boards": []})
        self.app = create_app(self.store)
        self.client = self.app.test_client()
        self.job = self.add_job("manual-job")
        self.route = f"/jobs/{self.job}/application-packet"
        self.other = self.add_job("other-job")
        self.cv = fixture_pdf("Applicant CV")
        self.document = fixture_pdf("Applicant transcript")
        self.store.save_cv("My_CV.pdf", self.cv)
        self.letter = "Bewerbung für München\n\nMit freundlichen Grüßen, Özge Işık Çelik\nÇağrı ve Şükrü"
        self.store.save_draft(self.job, self.letter, "edited")
        self.earlier = self.store.drafts(self.job)[0]["id"]
        self.store.save_draft(self.job, "A newer saved message.\n", "edited")
        self.latest = self.store.drafts(self.job)[0]["id"]

    def add_job(self, key, *, url=None, description="Analyze battery data."):
        url = url or f"https://example.com/jobs/{key}"
        return self.store.import_listing(Listing(
            key, "Working Student Data Analysis", "Example", "Munich, Germany", description, url,
        ))

    def post(self, path, data=None, **kwargs):
        with self.client.session_transaction() as session:
            csrf = session.get("csrf")
        route = kwargs.pop("route", self.route)
        with self.client.post(
            f"{route}/{path}", data={"csrf_token": csrf, "job_id": str(self.job)} | (data or {}),
            buffered=True, **kwargs,
        ) as response:
            response.request.input_stream.close()
            return response

    def page(self, suffix=""):
        return self.client.get(self.route + suffix).get_data(as_text=True)

    def revision(self, section, page=None):
        page = self.page() if page is None else page
        return re.search(rf'/review/{section}"[\s\S]*?name="revision" value="([a-f0-9]+)"', page)[1]

    def export(self, format_name="letter", version=None, **extra):
        return self.post("export", {
            "format": format_name,
            "version": str(self.earlier if version is None else version),
        } | extra)

    def test_selected_saved_letter_pdf_and_cv_archive(self):
        page = self.page(f"?version={self.earlier}")
        self.assertIn("My_CV.pdf", page)
        self.assertIn("Bewerbung für München", page)
        self.assertNotIn("Decision pending", page)
        self.assertIn(f"Draft {self.latest}", page)
        response = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(f"-draft-{self.earlier}.zip", response.headers["Content-Disposition"])
        with ZipFile(BytesIO(response.data)) as archive:
            self.assertEqual(archive.read("My_CV.pdf"), self.cv)
            letter = PdfReader(BytesIO(archive.read("cover-letter.pdf")), strict=True)
            self.assertEqual(len(letter.pages), 1)
            self.assertIn("Mit freundlichen Grüßen, Özge Işık Çelik", letter.pages[0].extract_text())
            self.assertIn("Çağrı ve Şükrü", letter.pages[0].extract_text())
            self.assertNotIn("newer", letter.pages[0].extract_text())
            self.assertNotIn("applicant-checklist.txt", archive.namelist())

    def test_message_format_supports_zip_or_text_download(self):
        self.page()
        response = self.export("message", self.latest)
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.data)) as archive:
            self.assertEqual(archive.read("application-message.txt"), b"A newer saved message.\n")
            self.assertNotIn("cover-letter.pdf", archive.namelist())
        standalone = self.export("message", self.latest, download="draft")
        self.assertEqual(standalone.mimetype, "text/plain")
        self.assertEqual(standalone.data, b"A newer saved message.\n")
        self.assertIn(f"draft-{self.latest}-application-message.txt", standalone.headers["Content-Disposition"])

    def test_document_requirements_upload_opt_in_and_isolation(self):
        page = self.page()
        response = self.post("review/checklist", {
            "revision": self.revision("checklist", page),
            "transcript": "required", "employment_reference": "optional",
        })
        self.assertEqual(response.status_code, 303)
        self.assertIn("Upload missing", self.page())

        saved = self.post("documents", {
            "kind": "transcript", "document": (BytesIO(self.document), "..\\transcript.pdf"),
        })
        self.assertEqual(saved.status_code, 303)
        page = self.page()
        self.assertIn("1 attached", page)
        self.assertIn("transcript.pdf", page)
        document_id = re.search(r'name="document_id" value="(\d+)"', page)[1]
        download = self.client.get(f"{self.route}/documents/{document_id}")
        self.assertEqual(download.data, self.document)
        self.assertIn("filename=transcript.pdf", download.headers["Content-Disposition"])
        self.assertEqual(self.client.get(f"/jobs/{self.other}/application-packet/documents/{document_id}").status_code, 404)
        cross_job = self.post(f"documents/{document_id}/remove", {"job_id": str(self.other)},
                              route=f"/jobs/{self.other}/application-packet")
        self.assertEqual(cross_job.status_code, 404)
        with ZipFile(BytesIO(self.export().data)) as archive:
            self.assertIn(b"Select required document for export: Academic transcript",
                          archive.read("applicant-checklist.txt"))
            self.assertFalse(any(name.startswith("attachments/") for name in archive.namelist()))
        with ZipFile(BytesIO(self.export(document_id=document_id).data)) as archive:
            self.assertEqual(archive.read(f"attachments/{document_id}-transcript.pdf"), self.document)
            self.assertNotIn("applicant-checklist.txt", archive.namelist())
        self.assertEqual(self.post(f"documents/{document_id}/remove").status_code, 303)
        self.assertEqual(self.client.get(f"{self.route}/documents/{document_id}").status_code, 404)
        self.assertIn("Upload missing", self.page())

    def test_invalid_uploads_wrong_job_or_stale_version_do_not_mutate(self):
        self.page()
        for filename, content in (
            ("script.html", self.document),
            ("script.pdf", b"<script>alert(1)</script>"),
            ("invalid.pdf", b"%PDF-1.4\nFake\n%%EOF\n"),
            ("large.pdf", b"%PDF-1.4\n" + b"0" * (10 * 1024 * 1024)),
        ):
            with self.subTest(filename=filename):
                response = self.post("documents", {
                    "kind": "transcript", "document": (BytesIO(content), filename),
                })
                self.assertEqual(response.status_code, 400)
        changed_id = self.post("documents", {
            "job_id": str(self.other), "kind": "enrollment",
            "document": (BytesIO(self.document), "document.pdf"),
        })
        self.assertEqual(changed_id.status_code, 409)
        self.assertEqual(self.client.post(f"{self.route}/documents", data={"job_id": self.job}).status_code, 403)
        self.assertEqual(self.client.get("/jobs/9223372036854775808/application-packet").status_code, 404)
        self.assertEqual(self.client.get(f"{self.route}/documents/9223372036854775808").status_code, 404)
        self.store.save_draft(self.other, "Other job's letter.", "edited")
        foreign_version = self.store.drafts(self.other)[0]["id"]
        self.assertEqual(self.export(version=foreign_version).status_code, 404)
        self.assertEqual(self.export(document_id="9999").status_code, 404)
        self.assertNotIn('name="document_id"', self.page())

    def test_answers_are_copied_confirmed_and_included_independently(self):
        self.store.save_preference("profile", {"search_preferences": {"weekly_hours": "16 hours"}})
        page = self.page()
        self.assertIn("Use profile value · 16 hours", page)
        self.assertIn('name="answer-weekly_hours" type="text" value=""', page)
        self.assertIn('name="answer-work_authorization" type="text" value=""', page)
        answers_revision = self.revision("answers", page)
        checklist_revision = self.revision("checklist", page)
        saved = self.post("review/answers", {
            "revision": answers_revision, "answer-weekly_hours": "", "profile-weekly_hours": "1",
            "profile-value-weekly_hours": "16 hours", "confirm-weekly_hours": "1",
            "answer-available_months": "At least six months",
        })
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(self.post("review/checklist", {
            "revision": checklist_revision, "transcript": "optional",
        }).status_code, 303)
        self.assertEqual(self.post("review/answers", {
            "revision": answers_revision, "answer-weekly_hours": "999",
        }).status_code, 409)
        page = self.page()
        self.assertIn('name="answer-weekly_hours" type="text" value="16 hours"', page)
        answer_token = re.search(r'name="answers_revision" value="([a-f0-9]+)"', page)[1]
        with ZipFile(BytesIO(self.export().data)) as archive:
            self.assertNotIn("screening-answers.txt", archive.namelist())
        with ZipFile(BytesIO(self.export(answer="weekly_hours", answers_revision=answer_token).data)) as archive:
            self.assertEqual(archive.read("screening-answers.txt"), b"Weekly availability (hours): 16 hours\n")
            self.assertIn(b"Confirm screening answer: Availability (months)", archive.read("applicant-checklist.txt"))
        self.assertEqual(self.export(answer="available_months", answers_revision=answer_token).status_code, 409)
        self.assertEqual(self.export(answer="weekly_hours", answers_revision=answers_revision).status_code, 409)
        self.assertNotIn('name="answer-weekly_hours" type="text" value="16 hours"',
                         self.client.get(f"/jobs/{self.other}/application-packet").get_data(as_text=True))

    def test_recent_profile_change_requires_review_before_copying(self):
        old_profile = {"search_preferences": {"available_from": "January"}}
        self.store.save_preference("profile", old_profile)
        prior = self.revision("answers")
        self.store.save_preference("profile", {"search_preferences": {"available_from": "March"}})
        with patch.object(self.store, "profile", return_value=old_profile):
            response = self.post("review/answers", {
                "revision": prior, "answer-available_from": "", "profile-available_from": "1",
                "profile-value-available_from": "January", "confirm-available_from": "1",
            })
        self.assertEqual(response.status_code, 409)
        self.assertIn("Use profile value · March", self.page())
        self.assertIn('name="answer-available_from" type="text" value=""', self.page())

    def test_document_guidance_checks_exact_roles_or_explicit_listing_evidence(self):
        cases = (
            ("https://www.avelios.com/careers/working-student-machine-learning-all-genders",
             "Analyze data.", "transcript", "required"),
            ("https://tmh.jobs.personio.de/job/2879212",
             "Analyze data.", "employment_reference", "required"),
            ("https://twaice.jobs.personio.de/job/2709378",
             "Analyze data.", "certificates", "unknown"),
            ("https://example.com/job/2879212", "Analyze data.", "employment_reference", "unknown"),
            ("https://example.com/employment",
             "A transcript is required and an employment reference is optional.", "transcript", "required"),
            ("https://example.com/employment",
             "A transcript is required and an employment reference is optional.", "employment_reference", "optional"),
            ("https://example.com/coordinated",
             "Please upload your transcript and, if available, an employment reference.", "transcript", "required"),
            ("https://example.com/coordinated",
             "Please upload your transcript and, if available, an employment reference.", "employment_reference", "optional"),
            ("https://example.com/trailing",
             "Please attach your transcript, if available.", "transcript", "optional"),
            ("https://example.com/alternative",
             "Please upload a transcript or an employment reference.", "transcript", "unknown"),
            ("https://example.com/checklist",
             "Required documents: CV, transcript and employment reference.", "employment_reference", "required"),
        )
        for url, description, field, expected in cases:
            with self.subTest(url=url, field=field):
                job = self.add_job(url, url=url, description=description)
                page = self.client.get(f"/jobs/{job}/application-packet").get_data(as_text=True)
                section = re.search(rf'id="requirement-{field}"[\s\S]*?</select>', page)[0]
                self.assertRegex(section, rf'value="{expected}"\s+selected')
        connic = self.add_job("connic", url="https://connic.co/careers/working-student-software-engineering")
        self.store.save_draft(connic, "I'd like to work here.", "edited")
        page = self.client.get(f"/jobs/{connic}/application-packet").get_data(as_text=True)
        self.assertRegex(page, r'value="message"\s+selected')
        self.assertIn("Reference calls are a later hiring step", page)

    def test_form_evidence_updates_checklist_and_zip_without_overwriting_edits(self):
        self.job = self.add_job("public", url="https://example.jobs.personio.de/job/42?language=en",
                                description="An academic transcript is optional.")
        self.route = f"/jobs/{self.job}/application-packet"
        self.store.save_draft(self.job, "A saved draft.", "edited")
        self.earlier = self.store.drafts(self.job)[0]["id"]
        html = """
        <h1>Working Student Data Analysis</h1>
        <form id="apply">
            <label for="records">Transcript of records</label><input id="records" type="file" required>
            <label for="letter">Cover letter</label><input id="letter" type="file" required>
            <label for="cv">CV</label><input id="cv" type="file" aria-required="true">
        </form>
        """
        refresh = f"{self.route}/check-form"
        with patch("jobdesk.application_forms._request_posting", return_value=(200, html)) as fetch:
            unchecked = self.page()
            original = self.revision("checklist", unchecked)
            self.assertIn(f'action="{refresh}"', unchecked)
            self.assertIn(">Check form</button>", unchecked)
            self.assertEqual(self.client.post(refresh).status_code, 403)
            self.assertEqual(self.post("check-form", {"job_id": str(self.other)}).status_code, 409)
            fetch.assert_not_called()
            self.assertEqual(self.post("check-form").status_code, 303)
            self.assertEqual(fetch.call_args.args[0].url, "https://example.jobs.personio.de/job/42/apply?language=en")
            check_application_form(self.store, self.store.get_job(self.job))
            fetch.assert_called_once()

        page = self.page()
        self.assertIn("Application form · Transcript of records", page)
        self.assertRegex(page, r"Cover letter <span[^>]*>Required</span>")
        self.assertRegex(page, r'id="requirement-transcript"[\s\S]*?value="required" selected')
        self.assertEqual(self.post("review/checklist", {
            "revision": original, "transcript": "optional",
        }).status_code, 409)
        with ZipFile(BytesIO(self.export("message").data)) as archive:
            warnings = archive.read("applicant-checklist.txt").decode()
            self.assertIn("Attach required document: Academic transcript", warnings)
            self.assertIn("required cover letter upload", warnings)
        self.assertEqual(self.post("review/checklist", {
            "revision": self.revision("checklist"), "transcript": "optional",
        }).status_code, 303)
        updated = html.replace('Cover letter</label><input id="letter" type="file" required',
                               'Cover letter (optional)</label><input id="letter" type="file"')
        with patch("jobdesk.application_forms._request_posting", return_value=(200, updated)):
            self.assertEqual(self.post("check-form").status_code, 303)
        page = self.page()
        self.assertRegex(page, r'id="requirement-transcript"[\s\S]*?value="optional" selected')
        self.assertRegex(page, r"Cover letter <span[^>]*>Optional</span>")
        with patch("jobdesk.application_forms._request_posting", return_value=(503, "")):
            self.assertEqual(self.post("check-form").status_code, 303)
        page = self.page()
        self.assertIn("These uploads are from the previous check.", page)
        self.assertRegex(page, r"Cover letter <span[^>]*>Optional</span>")

    def test_form_cache_keeps_targets_separate_when_checks_overlap(self):
        def update_listing(language):
            return self.store.import_listing(Listing(
                "public", "Working Student Data Analysis", "Example", "Munich, Germany", "Analyze battery data.",
                f"https://example.jobs.personio.de/job/42?language={language}",
            ))

        self.job = update_listing("de")
        self.route = f"/jobs/{self.job}/application-packet"
        old = self.store.get_job(self.job)
        html = '<h1>Working Student Data Analysis</h1><form id="apply">{}</form>'
        old_fields = "<label>Academic transcript<input type='file' required></label>"
        new_fields = ("<label>Portfolio<input type='file' required></label>"
                      "<label>Work samples<input type='file' required></label>"
                      "<label>Writing sample (optional)<input type='file'></label>")

        def fetch(target):
            if target.url.endswith("language=de"):
                self.assertEqual(update_listing("en"), self.job)
                check_application_form(self.store, self.store.get_job(self.job))
                return 200, html.format(old_fields)
            return 200, html.format(new_fields)

        with patch("jobdesk.application_forms._request_posting", side_effect=fetch):
            check_application_form(self.store, old)
        self.store.save_draft(self.job, "Saved letter.", "edited")
        self.earlier = self.store.drafts(self.job)[0]["id"]
        page = self.page()
        self.assertIn("Portfolio", page)
        self.assertNotIn("Application form · Academic transcript", page)
        with ZipFile(BytesIO(self.export().data)) as archive:
            warnings = archive.read("applicant-checklist.txt").decode()
            self.assertIn("required upload on the employer’s form: Portfolio", warnings)
            self.assertIn("required upload on the employer’s form: Work samples", warnings)
            self.assertNotIn("Academic transcript", warnings)
            self.assertNotIn("Writing sample", warnings)

        with self.store.connection(write=True) as db:
            db.execute("UPDATE application_form_checks SET attempted_at = ?, checked_at = ?",
                       ("2000-01-01T00:00:00+00:00",) * 2)
        self.assertIn("Recheck the form before applying", self.page())
        wrong_job = '<link rel="canonical" href="/job/77/apply">' + html.format(old_fields)
        with patch("jobdesk.application_forms._request_posting", return_value=(200, wrong_job)) as fetch:
            check_application_form(self.store, self.store.get_job(self.job))
            fetch.assert_called_once()
        self.assertIn("did not expose any readable upload fields", self.page())

    def test_unsupported_form_check_makes_no_request(self):
        with patch("jobdesk.application_forms._request_posting") as fetch:
            self.page()
            self.assertEqual(self.post("check-form").status_code, 303)
            fetch.assert_not_called()

    def test_custom_question_requires_confirmation_and_explicit_export_selection(self):
        question = "When can you attend the on-site interview?"
        self.assertEqual(self.post("review/answers", {
            "revision": self.revision("answers"), "new_question": question, "new_question_required": "1",
        }).status_code, 303)
        page = self.page()
        field = re.search(r'name="question-(custom-[a-f0-9]+)"', page)[1]
        self.assertIn("Decision pending", page)
        self.assertIn(question, page)
        self.assertNotIn(question, self.client.get(f"/jobs/{self.other}/application-packet").get_data(as_text=True))
        with ZipFile(BytesIO(self.export().data)) as archive:
            pending = archive.read("applicant-checklist.txt").decode()
            self.assertIn(f"Confirm screening answer: {question}", pending)
            self.assertNotIn("Earliest start date", pending)
        self.assertEqual(self.post("review/answers", {
            "revision": self.revision("answers", page), f"answer-{field}": "Monday", f"confirm-{field}": "1",
        }).status_code, 303)
        with ZipFile(BytesIO(self.export().data)) as archive:
            self.assertNotIn("screening-answers.txt", archive.namelist())
            self.assertIn(f"Select required screening answer for export: {question}",
                          archive.read("applicant-checklist.txt").decode())
        page = self.page()
        token = re.search(r'name="answers_revision" value="([a-f0-9]+)"', page)[1]
        with ZipFile(BytesIO(self.export(answer=field, answers_revision=token).data)) as archive:
            self.assertEqual(archive.read("screening-answers.txt").decode(), f"{question}: Monday\n")
            self.assertNotIn("applicant-checklist.txt", archive.namelist())
        self.assertEqual(self.post("review/answers", {
            "revision": self.revision("answers"), f"question-{field}": "",
        }).status_code, 303)
        self.assertNotIn(question, self.page())

    def test_verified_one_page_rule_applies_to_pdf_zip_and_standalone(self):
        letter = "\n".join(f"Application line {i}" for i in range(70))
        self.store.save_draft(self.job, letter, "edited")
        generic_version = self.store.drafts(self.job)[0]["id"]
        self.page()
        generic = self.export(version=generic_version, download="draft")
        self.assertEqual(generic.status_code, 200)
        self.assertGreater(len(PdfReader(BytesIO(generic.data)).pages), 1)
        self.job = self.add_job("tmh", url="https://tmh.jobs.personio.de/job/2879212")
        self.route = f"/jobs/{self.job}/application-packet"
        self.store.save_draft(self.job, letter, "edited")
        role_version = self.store.drafts(self.job)[0]["id"]
        for kind in ("zip", "draft"):
            response = self.export(version=role_version, download=kind)
            self.assertEqual(response.status_code, 400)
            self.assertIn("requires a one-page letter", response.get_data(as_text=True))
        self.store.save_draft(self.job, "A concise application.", "edited")
        short_version = self.store.drafts(self.job)[0]["id"]
        response = self.export(version=short_version, download="draft")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(PdfReader(BytesIO(response.data)).pages), 1)

    def test_pdf_checks_font_coverage_and_text_fallback_preserves_unicode(self):
        self.page()
        body = "Renderer fixture \U0010FFFD"
        self.store.save_draft(self.job, body, "edited")
        version = self.store.drafts(self.job)[0]["id"]
        response = self.export(version=version)
        self.assertEqual(response.status_code, 400)
        self.assertIn("installed PDF font cannot display U+10FFFD", response.get_data(as_text=True))
        message = self.export("message", version, download="draft")
        self.assertEqual(message.data.decode(), body)

    def test_packet_materials_survive_job_id_merge(self):
        source = "greenhouse:example"
        original = Listing("abc", "Working Student", "Example", "Munich", "Data science",
                           "https://example.com/jobs/abc")
        changed = Listing("abc", original.title, original.employer, original.location, original.description,
                          "https://example.com/jobs/manual-job")
        scan = self.store.start_scan("test")
        scanned_id, = self.store.apply_result(scan, SourceResult(source, (original,), "complete"), self.store.settings())
        self.route = f"/jobs/{scanned_id}/application-packet"
        body = "Saved from feed."
        self.store.save_draft(scanned_id, body, "edited")
        self.page()
        response = self.post("documents", {
            "job_id": str(scanned_id), "kind": "transcript", "document": (BytesIO(self.document), "transcript.pdf"),
        })
        self.assertEqual(response.status_code, 303)
        document_id = re.search(r'name="document_id" value="(\d+)"', self.page())[1]
        answers_revision = self.revision("answers")
        self.assertEqual(self.post("review/answers", {
            "job_id": str(scanned_id), "revision": answers_revision,
            "answer-available_from": "January", "confirm-available_from": "1",
        }).status_code, 303)
        scan = self.store.start_scan("test")
        self.store.apply_result(scan, SourceResult(source, (changed,), "complete"), self.store.settings())
        old = self.client.get(self.route)
        self.assertEqual(old.status_code, 302)
        self.assertTrue(old.location.endswith(f"/jobs/{self.job}/application-packet"))
        self.assertEqual(self.post("review/answers", {"job_id": str(scanned_id), "revision": answers_revision,
                                                    "answer-available_from": "Overwrite"}).status_code, 409)
        self.route = old.location
        self.assertIn('name="answer-available_from" type="text" value="January"', self.page())
        self.assertEqual(self.client.get(f"{self.route}/documents/{document_id}").data, self.document)
        self.assertIn(body, [draft["body"] for draft in self.store.drafts(self.job)])


if __name__ == "__main__":
    unittest.main()
