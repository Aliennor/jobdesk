import unittest

from jobdesk.form_fields import MAX_DEPTH, MAX_HTML_CHARS, MAX_UPLOADS, parse_upload_fields


TITLE = "Working Student – Data & Reporting"
HEADING = "<h1>Working Student - Data &amp; Reporting</h1>"


def upload(label, status, kind):
    return {"label": label, "status": status, "kind": kind}


class ApplicationUploadFieldTests(unittest.TestCase):
    def test_native_uploads_keep_scoped_labels_and_field_order(self):
        page = HEADING + """
        <form id="newsletter"><label>Email <input required type="email"></label></form>
        <form id="apply" novalidate>
          <label for="resume">Lebenslauf</label>
          <label for="resume">Choose a PDF or drop it here<input type="file" id="resume" required></label>
          <label><span>Transcript of records<span aria-hidden="true"> *</span></span><input type="FILE"></label>
          <span id="letter">Anschreiben</span><span id="needed">(Pflichtfeld)</span>
          <input type="file" aria-labelledby="letter needed">
          <label>Employment reference (optional)<input type="file"></label>
          <label>Immatrikulationsbescheinigung (freiwillig)<input type="file"></label>
          <label>Certificates<input type="file"></label>
          <label>Portfolio<input type="file" aria-required="false"></label>
          <label>Enrollment certificate<input type="file" aria-required="true"></label>
          <label>Case study<input type="file" required="false"></label>
        </form>
        """
        self.assertEqual(parse_upload_fields(page, TITLE), [
            upload("Lebenslauf", "required", "cv"),
            upload("Transcript of records", "required", "transcript"),
            upload("Anschreiben", "required", "cover_letter"),
            upload("Employment reference", "optional", "employment_reference"),
            upload("Immatrikulationsbescheinigung", "optional", "enrollment"),
            upload("Certificates", "unknown", "certificates"),
            upload("Portfolio", "optional", "other"),
            upload("Enrollment certificate", "required", "enrollment"),
            upload("Case study", "required", "other"),
        ])

    def test_ambiguous_or_unassociated_markers_leave_status_unknown(self):
        page = HEADING + """
        <form id="apply">
          <p>All candidates must provide work samples and certificates.</p>
          <label>Work samples<input type="file"></label>
          <label>Certificates (optional)<input type="file" required></label>
          <label>Writing sample (required/optional)<input type="file" aria-required="true"></label>
          <label>Project description **<input type="file"></label>
          <label>Academic transcript (not required)<input type="file"></label>
          <label>CV or cover letter<input type="file"></label>
          <label>Work permit (required for residents abroad)<input type="file"></label>
        </form>
        """
        fields = parse_upload_fields(page, TITLE)
        self.assertEqual([field["status"] for field in fields], [
            "unknown", "unknown", "unknown", "unknown", "optional", "unknown", "unknown",
        ])
        self.assertEqual(fields[5]["kind"], "other")

    def test_personio_uses_the_group_label_and_a_specific_pseudo_picker(self):
        page = HEADING + """
        <h2 data-test-id="application-header">Deine Bewerbung</h2>
        <form>
          <div class="document-field-wrapper" role="group" aria-labelledby="doc-label-cv">
            <div id="doc-label-cv">Lebenslauf<span aria-hidden="true">*</span><span class="sr-only"> (Pflichtfeld)</span></div>
            <button type="button" class="add-file-button">Datei hinzufügen</button>
            <input id="doc-input-cv" name="documents.cv" type="file" aria-label="Lebenslauf hochladen">
          </div>
          <div class="document-field-wrapper" role="group" aria-labelledby="doc-label-ref">
            <div id="doc-label-ref">Arbeitszeugnis (Optional)</div>
            <button type="button" class="add-file-button">Datei hinzufügen</button>
            <input id="doc-input-ref" name="documents.ref" type="text">
          </div>
          <div class="document-field-wrapper" role="group" aria-labelledby="doc-label-note">
            <div id="doc-label-note">Certificates *</div>
            <button type="button">Add file</button>
            <input id="doc-input-note" name="documents.note" type="text">
          </div>
          <label>Other attachment *<input type="text" name="attachment"></label>
        </form>
        """
        self.assertEqual(parse_upload_fields(page, TITLE), [
            upload("Lebenslauf", "required", "cv"),
            upload("Arbeitszeugnis", "optional", "employment_reference"),
        ])

    def test_requires_matching_heading_and_labeled_real_form(self):
        form = '<form id="apply"><label>CV <input required type="file"></label></form>'
        for page, title in (
            (HEADING + form, "Different role"),
            (HEADING + form, ""),
            (f"<title>{TITLE}</title>" + form, TITLE),
            (f"<section hidden>{HEADING}</section>" + form, TITLE),
            (HEADING + '<label>CV <input type="file"></label>', TITLE),
            (HEADING + '<form id="apply"><div>CV *</div><input type="file"></form>', TITLE),
            (HEADING + f"<script>{form}</script>", TITLE),
            (HEADING + f"<template>{form}</template>", TITLE),
            (HEADING + form.removesuffix("</form>"), TITLE),
            (HEADING + form + form, TITLE),
        ):
            with self.subTest(page=page, title=title):
                self.assertEqual(parse_upload_fields(page, title), [])

    def test_requires_application_markup_scoped_to_the_upload_form(self):
        unrelated = '<form id="media"><label>Portfolio <input required type="file"></label></form>'
        application = """
        <section><h2>Apply for this role</h2>
          <form><label>CV <input required type="file"></label></form>
        </section>
        """
        self.assertEqual(parse_upload_fields(HEADING + unrelated, TITLE), [])
        self.assertEqual(parse_upload_fields(HEADING + '<h2>Apply for this role</h2>' + unrelated, TITLE), [])
        self.assertEqual(parse_upload_fields(HEADING + unrelated + application, TITLE), [
            upload("CV", "required", "cv"),
        ])

    def test_localized_title_requires_visible_h1_and_personio_application(self):
        heading = "<h1>Werkstudent Datenanalyse</h1>"
        form = """
        <form>
          <div class="document-field-wrapper" role="group" aria-labelledby="doc-label-cv">
            <div id="doc-label-cv">Lebenslauf *</div>
            <input id="doc-input-cv" name="documents.cv" type="file">
          </div>
        </form>
        """
        self.assertEqual(parse_upload_fields(heading + form, TITLE), [])
        self.assertEqual(parse_upload_fields(heading + form, TITLE, allow_localized=True), [
            upload("Lebenslauf", "required", "cv"),
        ])
        for page in (
            heading.replace("h1", "h2") + form,
            f'<div hidden>{heading}</div>' + form,
            f'<div class="hidden">{heading}</div>' + form,
            heading + '<form id="apply"><label>CV <input required type="file"></label></form>',
        ):
            with self.subTest(page=page):
                self.assertEqual(parse_upload_fields(page, TITLE, allow_localized=True), [])

    def test_visible_required_files_without_document_labels_remain_listed(self):
        page = HEADING + """
        <form id="apply">
          <input type="file" required>
          <input type="file" aria-required="true" aria-label="Upload a file">
          <input type="file" aria-label="Choose a file">
          <input type="file" aria-label="Work sample">
          <input type="file" required hidden>
          <input type="file" required class="sr-only">
          <input type="file" required disabled>
          <div style="display: none"><input type="file" required></div>
        </form>
        """
        self.assertEqual(parse_upload_fields(page, TITLE), [
            upload("Unlabeled upload", "required", "other"),
            upload("Unlabeled upload", "required", "other"),
            upload("Work sample", "unknown", "other"),
        ])

    def test_parenthesized_markers_before_format_hints_preserve_format(self):
        page = HEADING + """
        <form id="apply">
          <label>CV(required)(PDF, up to 10 MB)<input type="file"></label>
          <label>Arbeitszeugnis (freiwillig) [DOCX]<input type="file"></label>
          <label>Portfolio (optional) if your degree requires it<input type="file"></label>
        </form>
        """
        self.assertEqual(parse_upload_fields(page, TITLE), [
            upload("CV (PDF, up to 10 MB)", "required", "cv"),
            upload("Arbeitszeugnis [DOCX]", "optional", "employment_reference"),
            upload("Portfolio (optional) if your degree requires it", "unknown", "other"),
        ])

    def test_handles_form_owner_and_visible_labels_for_hidden_native_picker(self):
        page = HEADING + """
        <form id="apply">
          <fieldset disabled><label>CV <input type="file" required></label></fieldset>
          <label for="disabled-upload">CV</label><input type="file" id="disabled-upload" disabled>
          <label for="proof">Notenspiegel [erforderlich]</label>
          <input type="file" id="proof" hidden>
          <input hidden type="file" aria-label="Unassociated upload">
          <div style="display: none"><label>Hidden CV <input type="file" required></label></div>
        </form>
        <label for="samples">Work samples (if available)</label>
        <input type="file" id="samples" form="apply">
        """
        self.assertEqual(parse_upload_fields(page, TITLE), [
            upload("Notenspiegel", "required", "transcript"),
            upload("Work samples", "optional", "other"),
        ])

    def test_html_depth_size_and_upload_count_are_bounded(self):
        control = '<label>CV <input required type="file"></label>'
        for page in (
            HEADING + f'<form id="apply">{control}</form>' + " " * MAX_HTML_CHARS,
            HEADING + "<div>" * MAX_DEPTH + f'<form id="apply">{control}</form>' + "</div>" * MAX_DEPTH,
            HEADING + f'<form id="apply">{control * (MAX_UPLOADS + 1)}</form>',
        ):
            with self.subTest(length=len(page)):
                self.assertEqual(parse_upload_fields(page, TITLE), [])
