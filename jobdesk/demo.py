"""A disposable Jobdesk workspace seeded with fictional application data."""

from datetime import date
from io import BytesIO

from reportlab.pdfgen.canvas import Canvas

from .pipeline import Scanner
from .sources import Listing, SourceResult
from .store import Store
from .web import create_app


FIXTURES = {
    "greenhouse:jobdesk-demo": (
        Listing(
            "workflow", "Working Student, AI Workflow Automation", "Example Systems", "Munich, Germany",
            "Use Python and APIs to build internal workflow tools. Collaborate with engineers to test changes. "
            "An academic transcript is required. English is required.",
            "https://jobs.example/workflow",
        ),
        Listing(
            "data", "Data Engineering Internship", "Example Systems", "Vienna, Austria",
            "Build and test Python and SQL pipelines. Use Git to review changes and document data quality checks.",
            "https://jobs.example/data",
        ),
    ),
    "personio:jobdesk-demo": (
        Listing(
            "software", "Working Student, Python Software Engineering", "Sample Works", "Munich, Germany",
            "Develop internal Python web tools and test integrations with REST APIs. German B2 is required.",
            "https://sample.example/software",
        ),
        Listing(
            "test", "Working Student, Test Automation", "Sample Works", "Munich, Germany",
            "Automate integration tests for Python tooling. Review results with the software engineering team.",
            "https://sample.example/test",
        ),
    ),
}


def fixture_source(source, _settings):
    listings = FIXTURES.get(source)
    if listings is None:
        return SourceResult(source, scope="failed", detail="This source has no fixtures in the demo.")
    return SourceResult(source, listings, detail="Fictional demo postings.")


def sample_cv():
    stream = BytesIO()
    pdf = Canvas(stream)
    pdf.setTitle("Alex Example - Sample CV")
    text = pdf.beginText(72, 754)
    text.setFont("Helvetica", 12)
    text.setLeading(22)
    for line in (
        "Alex Example", "Fictional demo profile", "M.Sc. Informatics student",
        "Python and SQL automation | Test tooling | REST API integrations",
    ):
        text.textLine(line)
    pdf.drawText(text)
    pdf.save()
    return stream.getvalue()


def create_demo_app(directory):
    store = Store(directory)
    store.save_preference("profile", {
        "name": "Alex Example",
        "facts": [
            "I built Python and SQL workflows to validate data before it reached reporting tools.",
            "I developed a Python web application that integrated REST APIs and logged test results.",
            "I am pursuing an M.Sc. in Informatics.",
        ],
        "german_cefr": "A2",
    })
    store.save_preference("search", store.settings() | {
        "boards": list(FIXTURES), "internship_region": "europe", "auto_draft": True, "demo": True,
    })
    store.save_cv("Alex Example - Sample CV.pdf", sample_cv())

    scanner = Scanner(store, collector=fixture_source, allow_model=False)
    scanner.scan("demo")
    for job in store.all_jobs():
        if job["external_id"] == "workflow":
            store.update_status(job["id"], "saved", note="Review the draft and document checklist.")
        if job["external_id"] == "data":
            store.update_status(job["id"], "applied", today=date.today(), note="Fictional application for the demo.")
    return create_app(store, scanner, demo=True)
