"""Local application packets, with job-scoped answers and PDF attachments."""

from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
import re
from pathlib import Path
from tempfile import SpooledTemporaryFile
from threading import Lock
from unicodedata import normalize
from urllib.parse import urlsplit
from uuid import uuid4
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from werkzeug.utils import secure_filename

from .application_forms import application_target, cached_form, check_application_form, upload_evidence
from .store import EditConflict

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_DOCUMENTS = 12
MAX_ANSWER_LENGTH = 500
MAX_CUSTOM_QUESTIONS = 12
MAX_SQLITE_ID = 2 ** 63 - 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS packet_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    section TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL,
    confirmed INTEGER NOT NULL,
    UNIQUE(job_id, section, field)
);
CREATE TABLE IF NOT EXISTS packet_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    kind TEXT NOT NULL, filename TEXT NOT NULL, content BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS packet_documents_by_job ON packet_documents(job_id);
"""

# Store merges keep old IDs as aliases. Reading across them keeps both jobs' files
# available and takes the newest explicit edit for each checklist item or answer.
JOB_SCOPE = "job_id IN (SELECT old_id FROM job_redirects WHERE job_id = ? UNION ALL SELECT ?)"

DOCUMENTS = {
    "transcript": "Academic transcript",
    "employment_reference": "Employment reference",
    "certificates": "Certificates",
    "enrollment": "Proof of enrollment",
    "other": "Other documents",
}
REQUIREMENTS = {
    "unknown": "Check employer requirements",
    "required": "Required",
    "optional": "Optional",
    "unneeded": "Not requested",
}
PROFILE_ANSWERS = {
    "available_from": "Earliest start date",
    "weekly_hours": "Weekly availability (hours)",
    "available_months": "Availability (months)",
    "expected_graduation": "Expected graduation date",
    "work_authorization": "Work authorization",
    "salary_expectation": "Salary expectation",
}
ADDITIONAL_ANSWERS = {
    "munich_weekly": "Can you work from the Munich office weekly?",
    "munich_relocation": "Are you based in Munich or willing to relocate?",
    "degree_program": "Current degree program",
    "bachelor_degree": "Bachelor’s degree type",
    "battery_experience": "Renewable energy, battery storage or battery industry experience",
    "english_level": "English level",
    "german_level": "German level",
}
DOCUMENT_EVIDENCE = {
    "transcript": r"\b(?:academic transcripts?|transcripts?(?: of records)?|notenspiegel|leistungsübersicht(?:en)?)\b",
    "employment_reference": r"\b(?:employment references?|reference letters?|arbeitszeugnis(?:se)?)\b",
    "certificates": r"\b(?:recent certificates?|degree certificates?|abschlusszeugnis(?:se)?)\b",
    "enrollment": r"\b(?:proof of enro[ll]{1,2}ment|enro[ll]{1,2}ment certificates?|immatrikulationsbescheinigung(?:en)?)\b",
}
NOT_REQUESTED = re.compile(r"\b(?:not required|not needed|not requested|do not|no need|nicht erforderlich|nicht benötigt|kein(?:e|en)?)\b")
OPTIONAL = re.compile(r"\b(?:optional|if available|if applicable|if you have|where available|freiwillig|falls vorhanden|gegebenenfalls|ggf)\b")
SUBMISSION_REQUEST = re.compile(
    r"\b(?:must (?:include|provide|submit|attach|upload)|please (?:include|provide|submit|attach|upload|send)|"
    r"include.+\bwith your application|"
    r"reich(?:e|en)\s+.+\bein|bitte\s+.+(?:hochladen|beifügen|einreichen|mitsenden))\b"
)
REQUIRED = re.compile(r"\b(?:required|mandatory|pflicht|erforderlich)\b")
DOCUMENT_LIST_ITEM = re.compile(
    rf"(?:(?:a|an|the|your|recent|official|current|relevant|dein|deine)\s+)*"
    rf"(?:{'|'.join(DOCUMENT_EVIDENCE.values())})(?:\s+\(?pdf\)?)?"
)

# Guidance from the public application forms for these exact postings.
ROLE_GUIDANCE = {
    ("connic.co", "/careers/working-student-software-engineering"): {
        "source": "https://connic.co/careers/working-student-software-engineering#apply",
        "note": "The application form offers an optional short message. Reference calls are a later hiring step.",
        "format": "message",
        "answers": ("work_authorization", "available_from"),
        "optional_answers": ("salary_expectation",),
    },
    ("www.avelios.com", "/careers/working-student-machine-learning-all-genders"): {
        "source": "https://www.avelios.com/careers/working-student-machine-learning-all-genders",
        "note": "The application form asks for a transcript of records.",
        "documents": {"transcript": "required"},
        "answers": ("salary_expectation", "available_from", "expected_graduation", "munich_relocation", "bachelor_degree"),
    },
    ("twaice.jobs.personio.de", "/job/2709378"): {
        "source": "https://twaice.jobs.personio.de/job/2709378/apply?language=en",
        "note": "The application instructions ask for recent certificates and a brief cover letter. The form offers an optional Other upload.",
        "documents": {"other": "optional"},
        "answers": ("available_from", "available_months", "salary_expectation", "work_authorization",
                    "munich_weekly", "degree_program", "battery_experience", "english_level", "german_level"),
    },
    ("tmh.jobs.personio.de", "/job/2879212"): {
        "source": "https://tmh.jobs.personio.de/job/2879212/apply?language=en",
        "note": "The application form requires an employment reference and a one-page letter. Other documents are optional.",
        "documents": {"employment_reference": "required", "other": "optional"},
        "answers": ("salary_expectation", "available_from"),
        "max_letter_pages": 1,
    },
}


def _guidance(job):
    for listing in job["sources"]:
        url = urlsplit(listing["url"])
        identity = (url.hostname, url.path.rstrip("/").removesuffix("/apply"))
        if identity in ROLE_GUIDANCE:
            return ROLE_GUIDANCE[identity]
    return {}


def _listing_requirements(job):
    evidence = {}
    for listing in job["sources"]:
        # Restrict interpretation to statements which name the document and
        # expressly mark it optional, mandatory or unnecessary.
        for line in re.split(r"[\n;.!?]+", listing["description"]):
            statement = " ".join(line.split())
            line = statement.casefold()
            if re.search(r"\b(?:or|oder)\b", line) and len(_document_kinds(line)) > 1:
                continue
            # Preserve prefixed qualifiers such as “and, if available, a reference”.
            line = re.sub(r"\b(and|und|sowie)\s*,\s*", r"\1 ", line)
            line = re.sub(rf",\s*({OPTIONAL.pattern})(?=\s*(?:,?\s*(?:and|und|sowie)\b|$))", r" \1", line)
            line = re.sub(rf"({OPTIONAL.pattern})\s*,\s*", r"\1 ", line)
            clauses = re.split(
                r",\s*|\s+(?:and|but|while|whereas|plus|as well as|along with|together with|"
                r"und|sowie|aber|während)\s+", line,
            )
            lead = SUBMISSION_REQUEST.search(clauses[0]) or re.match(
                r"(?:required|mandatory) documents?\s*:", clauses[0],
            )
            optional = OPTIONAL.search(clauses[0])
            list_request = lead and not NOT_REQUESTED.search(clauses[0]) and (not optional or lead.start() < optional.start())
            for index, clause in enumerate(clauses):
                kinds = _document_kinds(clause)
                if len(kinds) > 1 and OPTIONAL.search(clause) and (
                    REQUIRED.search(clause) or SUBMISSION_REQUEST.search(clause)
                ):
                    continue
                status = _document_status(clause)
                if not status and index and list_request and DOCUMENT_LIST_ITEM.fullmatch(clause):
                    status = "required"
                if status:
                    for kind in kinds:
                        evidence.setdefault(kind, {}).setdefault(status, statement)
    return {
        kind: next(iter(states.items()))
        for kind, states in evidence.items()
        if len(states) == 1
    }


def _document_kinds(clause):
    return [kind for kind, pattern in DOCUMENT_EVIDENCE.items() if re.search(pattern, clause)]


def _document_status(clause):
    if NOT_REQUESTED.search(clause):
        return "unneeded"
    if OPTIONAL.search(clause):
        return "optional"
    if REQUIRED.search(clause) or SUBMISSION_REQUEST.search(clause):
        return "required"
    return None


def _fields(db, job_id, section):
    return {row["field"]: row for row in db.execute(
        f"""SELECT id, field, value, confirmed FROM packet_fields
            WHERE {JOB_SCOPE} AND section = ? ORDER BY id""", (job_id, job_id, section),
    )}


def _revision(fields, form=None):
    parts = [str(row["id"]) for row in fields.values()]
    if form and form["fields"]:
        parts.append(json.dumps(form["fields"], sort_keys=True))
    return sha256(",".join(parts).encode()).hexdigest()


def _save_fields(db, job_id, section, fields, edits):
    for field, (value, confirmed) in edits.items():
        prior = fields.get(field)
        if prior is None or (prior["value"], prior["confirmed"]) != (value, confirmed):
            db.execute(
                """INSERT OR REPLACE INTO packet_fields (job_id, section, field, value, confirmed)
                   VALUES (?, ?, ?, ?, ?)""", (job_id, section, field, value, int(confirmed)),
            )


def _documents(db, job_id):
    return list(db.execute(
        f"""SELECT id, kind, filename FROM packet_documents WHERE {JOB_SCOPE} ORDER BY id""",
        (job_id, job_id),
    ))


def _document(db, job_id, document_id):
    if not 0 < document_id <= MAX_SQLITE_ID:
        abort(404)
    row = db.execute(
        f"SELECT * FROM packet_documents WHERE id = ? AND {JOB_SCOPE}", (document_id, job_id, job_id),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def _requirements(checklist, guidance, evidence, form=None):
    defaults = guidance.get("documents", {})
    observed = {kind: item for kind, item in upload_evidence(form).items() if item[0] != "unknown"}
    return [
        {
            "kind": kind,
            "label": label,
            "status": (checklist[kind]["value"] if kind in checklist else
                       observed.get(kind, (defaults.get(kind, evidence.get(kind, ("unknown", ""))[0]), ""))[0]),
            "evidence": observed[kind][1] if kind in observed else (
                evidence[kind][1] if kind not in defaults and kind in evidence else ""
            ),
            "evidence_origin": "Application form" if kind in observed else "Listing evidence",
        }
        for kind, label in DOCUMENTS.items()
    ]


def _answers(fields, profile, guidance):
    preferences = profile.get("search_preferences", {})
    required = guidance.get("answers", ())
    optional = guidance.get("optional_answers", ())
    questions = {key.removeprefix("question-"): row for key, row in fields.items()
                 if key.startswith("question-custom-") and row["value"]}
    labels = (PROFILE_ANSWERS | {key: ADDITIONAL_ANSWERS[key] for key in required if key in ADDITIONAL_ANSWERS}
              | {key: row["value"] for key, row in questions.items()})
    answers = []
    for key, label in labels.items():
        value = fields[key]["value"] if key in fields else ""
        confirmed = bool(key in fields and fields[key]["confirmed"])
        custom = key in questions
        is_required = key in required or (custom and bool(questions[key]["confirmed"]))
        answers.append({
            "field": key,
            "label": label,
            "value": value,
            "suggestion": preferences.get(key, "") if key in PROFILE_ANSWERS else "",
            "confirmed": confirmed,
            "required": is_required,
            "custom": custom,
            "pending": not confirmed and bool(is_required or custom or key in optional or value),
        })
    return answers


def _answer_line(value):
    value = value.strip()
    if len(value) > MAX_ANSWER_LENGTH or any(ord(char) < 32 for char in value):
        raise ValueError(f"Use one line of up to {MAX_ANSWER_LENGTH} characters for each question or answer.")
    return value


def _answer_edits(answers):
    edits = {}
    custom_count = 0
    for answer in answers:
        field = answer["field"]
        question_key = f"question-{field}"
        if answer["custom"]:
            question = _answer_line(request.form.get(question_key, answer["label"]))
            if question_key in request.form:
                # On a question row the flag records whether the employer requires it.
                edits[question_key] = (question, request.form.get(f"required-{field}") == "1")
                if not question:
                    edits[field] = ("", False)
                    continue
            custom_count += 1
        if f"answer-{field}" not in request.form:
            continue
        value = request.form[f"answer-{field}"]
        confirmed = request.form.get(f"confirm-{field}") == "1"
        if request.form.get(f"profile-{field}") == "1":
            suggestion = answer["suggestion"]
            if not suggestion or request.form.get(f"profile-value-{field}") != suggestion:
                raise EditConflict("The profile suggestion changed. Review the current profile value before copying it.")
            value = suggestion
        value = _answer_line(value)
        if confirmed and not value:
            raise ValueError("Enter an answer before confirming it.")
        if value or answer["value"]:
            edits[field] = (value, confirmed)
    question = _answer_line(request.form.get("new_question", ""))
    if question:
        if custom_count >= MAX_CUSTOM_QUESTIONS:
            raise ValueError(f"Each application can hold up to {MAX_CUSTOM_QUESTIONS} custom questions.")
        field = f"custom-{uuid4().hex}"
        edits[f"question-{field}"] = (question, request.form.get("new_question_required") == "1")
    return edits


def _checklist_edits(requirements):
    edits = {}
    for document in requirements:
        field = document["kind"]
        if field not in request.form:
            continue
        status = request.form[field]
        if status not in REQUIREMENTS:
            raise ValueError("Choose a valid document requirement.")
        if status != document["status"]:
            edits[field] = (status, False)
    return edits


def _safe_pdf_name(filename, fallback):
    name = secure_filename(Path(filename.replace("\\", "/")).name)
    stem = name[:-4].rstrip("._-") if name.lower().endswith(".pdf") else fallback
    if re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", stem.split(".")[0]):
        stem = fallback
    return (stem[:115] or fallback) + ".pdf"


def _read_upload(upload):
    if not upload or not upload.filename.lower().endswith(".pdf"):
        raise ValueError("Choose a PDF document.")
    content = upload.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise ValueError("Choose a PDF up to 10 MB.")
    if not re.match(rb"%PDF-\d\.\d(?:\r|\n)", content) or not content.rstrip().endswith(b"%%EOF"):
        raise ValueError("Choose a valid PDF document.")
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted or not len(reader.pages):
            raise PdfReadError("The document is locked or empty.")
    except (PdfReadError, ValueError, TypeError, AttributeError, KeyError, IndexError, OSError, OverflowError,
            RecursionError):
        raise ValueError("Choose a readable PDF with at least one page and no password.") from None
    return _safe_pdf_name(upload.filename, "document"), content


_FONT_LOCK = Lock()
_FONT_PATHS = (
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
    Path("/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf"),
    Path("C:/Windows/Fonts/arial.ttf"),
)


@lru_cache(maxsize=1)
def _letter_font():
    for path in _FONT_PATHS:
        if path.is_file():
            font = TTFont("JobdeskLetter", str(path))
            if all(ord(char) in font.face.charToGlyph for char in "ÄÖÜäöüßÇĞİÖŞÜçğıöşü"):
                pdfmetrics.registerFont(font)
                return font
    raise ValueError("Install a Unicode TrueType font such as Arial or DejaVu Sans to export the letter PDF.")


def render_letter_pdf(body, *, max_pages=None):
    """Wrap and paginate the selected saved text without interpreting markup."""
    output = BytesIO()
    body = normalize("NFC", body)
    with _FONT_LOCK:
        font = _letter_font()
        unsupported = {ord(char) for char in body if not char.isspace() and not font.face.charToGlyph.get(ord(char))}
        if unsupported:
            codes = ", ".join(f"U+{code:04X}" for code in sorted(unsupported)[:5])
            raise ValueError(f"The installed PDF font cannot display {codes}. Edit the draft or export it as text.")
        style = ParagraphStyle("Letter", fontName=font.fontName, fontSize=11, leading=16)
        document = SimpleDocTemplate(
            output, pagesize=A4, title="Application letter", author="",
            leftMargin=62, rightMargin=62, topMargin=65, bottomMargin=65,
        )
        paragraphs = [
            Paragraph(escape(line), style) if line.strip() else Spacer(1, 11)
            for line in body.splitlines()
        ]
        document.build(paragraphs or [Spacer(1, 11)])
        if max_pages is not None and document.page > max_pages:
            raise ValueError("This employer requires a one-page letter. Shorten the saved draft and export again.")
    return output.getvalue()


def _draft_file(draft, format_name, guidance):
    if format_name == "message":
        return "application-message.txt", "text/plain", draft["body"].encode()
    return "cover-letter.pdf", "application/pdf", render_letter_pdf(draft["body"], max_pages=guidance.get("max_letter_pages"))


def _build_zip(db, job_id, draft_file, cv, checklist, documents, answers, selected_answers, selected_documents, form=None):
    output = SpooledTemporaryFile(max_size=2 * 1024 * 1024)
    try:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            draft_filename, _, content = draft_file
            archive.writestr(draft_filename, content)
            if cv:
                filename = _safe_pdf_name(cv["filename"], "CV")
                if filename.casefold() == "cover-letter.pdf":
                    filename = "CV.pdf"
                archive.writestr(filename, cv["content"])

            for document_id in sorted(selected_documents):
                row = _document(db, job_id, document_id)
                archive.writestr(f"attachments/{document_id}-{row['filename']}", row["content"])
            if selected_answers:
                content = [
                    f"{answer['label']}: {answer['value']}" for answer in answers
                    if answer["field"] in selected_answers
                ]
                archive.writestr("screening-answers.txt", "\n".join(content) + "\n")
            pending = [
                f"Confirm screening answer: {answer['label']}" for answer in answers if answer["pending"]
            ]
            pending.extend(
                f"Select required screening answer for export: {answer['label']}" for answer in answers
                if answer["required"] and answer["confirmed"] and answer["field"] not in selected_answers
            )
            if not cv:
                pending.append("Attach a CV in Preferences.")
            required_uploads = {}
            for field in form["fields"] if form else ():
                if field["status"] == "required":
                    required_uploads.setdefault(field["kind"], []).append(field["label"])
            if draft_filename == "application-message.txt" and "cover_letter" in required_uploads:
                pending.append("Export a cover letter PDF for the employer’s required cover letter upload.")
            for kind, labels in required_uploads.items():
                if len(labels) > 1 or kind == "other":
                    pending.extend(f"Verify the required upload on the employer’s form: {label}." for label in labels)
            if form and form["fields"] and (form["stale"] or form["state"] == "unavailable"):
                pending.append("Recheck uploads on the employer’s form before applying.")
            for item in checklist:
                if item["status"] != "required":
                    continue
                matches = [doc for doc in documents if doc["kind"] == item["kind"]]
                if not matches:
                    pending.append(f"Attach required document: {item['label']}.")
                elif not selected_documents.intersection(doc["id"] for doc in matches):
                    pending.append(f"Select required document for export: {item['label']}.")
            if pending:
                summary = "Applicant checklist\n\n" + "\n".join(f"- {item}" for item in pending) + "\n"
                archive.writestr("applicant-checklist.txt", summary)
    except BaseException:
        output.close()
        raise
    output.seek(0)
    return output


def create_packet_blueprint(store):
    with store.connection() as db:
        db.executescript(SCHEMA)
    blueprint = Blueprint("packets", __name__, url_prefix="/jobs/<int:job_id>/application-packet")

    def find_job(job_id):
        if not 0 < job_id <= MAX_SQLITE_ID:
            abort(404)
        job = store.get_job(job_id)
        if job is None:
            abort(404)
        return job

    def get_draft(job_id, version, *, required=False):
        drafts = store.drafts(job_id)
        if version is None and not required:
            return (drafts[0] if drafts else None), drafts
        draft = next((item for item in drafts if str(item["id"]) == version), None)
        if draft is None:
            abort(404)
        return draft, drafts

    def render_packet(job, version=None):
        draft, drafts = get_draft(job["id"], version)
        guidance = _guidance(job)
        profile = store.profile()
        with store.connection() as db:
            db.execute("BEGIN")
            checklist = _fields(db, job["id"], "checklist")
            fields = _fields(db, job["id"], "answers")
            documents = _documents(db, job["id"])
            form = cached_form(db, job)
        requirements = _requirements(checklist, guidance, _listing_requirements(job), form)
        target = application_target(job)
        return render_template(
            "packet.html", job=job, draft=draft, drafts=drafts, cv=store.cv(), guidance=guidance,
            requirements=requirements, statuses=REQUIREMENTS, documents=documents,
            answers=_answers(fields, profile, guidance), max_answer_length=MAX_ANSWER_LENGTH,
            form_check=form, form_target=target.url if target else None,
            form_requires_letter=upload_evidence(form).get("cover_letter", ("", ""))[0] == "required",
            revisions={"checklist": _revision(checklist, form), "answers": _revision(fields)},
        )

    def validate_target(db, job_id):
        if request.form.get("job_id") != str(job_id) or db.execute(
            "SELECT 1 FROM job_redirects WHERE old_id = ?", (job_id,),
        ).fetchone():
            raise EditConflict("The job ID changed. Reopen the application packet before continuing.")

    def review_after_save(job_id, anchor):
        version = request.form.get("view_version") or None
        return redirect(url_for("packets.review", job_id=job_id, version=version, _anchor=anchor), code=303)

    @blueprint.get("")
    def review(job_id):
        job = find_job(job_id)
        version = request.args.get("version")
        if job["id"] != job_id:
            return redirect(url_for("packets.review", job_id=job["id"], version=version))
        return render_packet(job, version)

    @blueprint.post("/check-form")
    def check_form(job_id):
        job = find_job(job_id)
        if job["id"] != job_id or request.form.get("job_id") != str(job_id):
            abort(409)
        check_application_form(store, job, refresh=True)
        return review_after_save(job_id, "form-evidence")

    @blueprint.post("/review/<section>")
    def save_fields(job_id, section):
        if section not in {"checklist", "answers"}:
            abort(404)
        job = find_job(job_id)
        guidance = _guidance(job)
        try:
            with store.connection(write=True) as db:
                validate_target(db, job_id)
                fields = _fields(db, job_id, section)
                form = cached_form(db, job) if section == "checklist" else None
                if request.form.get("revision") != _revision(fields, form):
                    raise EditConflict("This section changed in another tab. Review the latest saved values before editing.")
                if section == "checklist":
                    edits = _checklist_edits(_requirements(fields, guidance, _listing_requirements(job), form))
                else:
                    row = db.execute("SELECT value FROM preferences WHERE key = 'profile'").fetchone()
                    profile = json.loads(row["value"]) if row else {}
                    edits = _answer_edits(_answers(fields, profile, guidance))
                _save_fields(db, job_id, section, fields, edits)
        except EditConflict as error:
            flash(str(error), "error")
            return render_packet(find_job(job_id)), 409
        except ValueError as error:
            flash(str(error), "error")
            return render_packet(job), 400
        flash("Document checklist saved." if section == "checklist" else "Screening answers saved.")
        return review_after_save(job_id, section)

    @blueprint.post("/documents")
    def upload_document(job_id):
        job = find_job(job_id)
        try:
            kind = request.form.get("kind")
            if kind not in DOCUMENTS:
                raise ValueError("Choose a document type.")
            filename, content = _read_upload(request.files.get("document"))
            with store.connection(write=True) as db:
                validate_target(db, job_id)
                if len(_documents(db, job_id)) >= MAX_DOCUMENTS:
                    raise ValueError(f"Each application can hold up to {MAX_DOCUMENTS} attached documents.")
                db.execute(
                    "INSERT INTO packet_documents (job_id, kind, filename, content) VALUES (?, ?, ?, ?)",
                    (job_id, kind, filename, content),
                )
        except EditConflict as error:
            flash(str(error), "error")
            return render_packet(find_job(job_id)), 409
        except ValueError as error:
            flash(str(error), "error")
            return render_packet(job), 400
        flash("Document attached.")
        return review_after_save(job_id, "documents")

    @blueprint.get("/documents/<int:document_id>")
    def download_document(job_id, document_id):
        job = find_job(job_id)
        with store.connection() as db:
            row = _document(db, job["id"], document_id)
        return send_file(BytesIO(row["content"]), mimetype="application/pdf", as_attachment=True,
                         download_name=row["filename"])

    @blueprint.post("/documents/<int:document_id>/remove")
    def remove_document(job_id, document_id):
        find_job(job_id)
        try:
            with store.connection(write=True) as db:
                validate_target(db, job_id)
                _document(db, job_id, document_id)
                db.execute("DELETE FROM packet_documents WHERE id = ?", (document_id,))
        except EditConflict as error:
            flash(str(error), "error")
            return render_packet(find_job(job_id)), 409
        flash("Document removed.")
        return review_after_save(job_id, "documents")

    @blueprint.post("/export")
    def export(job_id):
        job = find_job(job_id)
        draft, _ = get_draft(job_id, request.form.get("version"), required=True)
        format_name = request.form.get("format")
        download_kind = request.form.get("download", "zip")
        if format_name not in {"letter", "message"} or download_kind not in {"zip", "draft"}:
            abort(400)
        try:
            selected_documents = {int(value) for value in request.form.getlist("document_id")}
        except ValueError:
            abort(400)
        selected_answers = set(request.form.getlist("answer"))
        guidance = _guidance(job)
        profile = store.profile()
        cv = store.cv(include_content=True) if download_kind == "zip" else None
        try:
            with store.connection() as db:
                db.execute("BEGIN")
                validate_target(db, job_id)
                if download_kind == "draft":
                    name, mimetype, content = _draft_file(draft, format_name, guidance)
                    return send_file(BytesIO(content), mimetype=mimetype, as_attachment=True,
                                     download_name=f"draft-{draft['id']}-{name}")
                fields = _fields(db, job_id, "answers")
                answers = _answers(fields, profile, guidance)
                if selected_answers and (
                    request.form.get("answers_revision") != _revision(fields)
                    or selected_answers - {answer["field"] for answer in answers if answer["confirmed"]}
                ):
                    raise EditConflict("Review the saved screening answers before exporting them.")
                documents = _documents(db, job_id)
                if selected_documents - {row["id"] for row in documents}:
                    abort(404)
                form = cached_form(db, job)
                checklist = _requirements(_fields(db, job_id, "checklist"), guidance, _listing_requirements(job), form)
                output = _build_zip(db, job_id, _draft_file(draft, format_name, guidance), cv, checklist, documents, answers,
                                    selected_answers, selected_documents, form)
        except EditConflict as error:
            flash(str(error), "error")
            return render_packet(find_job(job_id)), 409
        except ValueError as error:
            flash(str(error), "error")
            return render_packet(job, str(draft["id"])), 400
        basename = secure_filename(f"{job['employer']}-{job['title']}")[:95] or "application"
        size = output.seek(0, 2)
        output.seek(0)
        response = send_file(output, mimetype="application/zip", as_attachment=True,
                             download_name=f"{basename}-draft-{draft['id']}.zip")
        response.content_length = size
        return response

    return blueprint
