"""Local applicant feedback and evidence-driven review queues."""

from statistics import median

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .assessment import assess, rank_assessed
from .matching import ROLE_LABELS
from .source_quality import posting_statuses
from .store import now

DECISIONS = {"worth-applying": "Worth applying", "maybe": "Maybe", "skip": "Skip"}


def latest_feedback(store):
    with store.connection() as db:
        rows = db.execute("""
            SELECT f.*, COALESCE(r.job_id, f.job_id) AS resolved_id
            FROM fit_feedback AS f LEFT JOIN job_redirects AS r ON r.old_id = f.job_id
            ORDER BY f.id
        """)
        return {row["resolved_id"]: dict(row) for row in rows}


def feedback_summary(jobs, feedback, count=5):
    result = {}
    for role, title in ROLE_LABELS.items():
        group = [job for job in jobs if job["role"] == role][:count]
        labels = [feedback.get(job["id"], {}).get("decision") for job in group]
        binary = [label for label in labels if label in {"worth-applying", "skip"}]
        result[role] = {"title": title, "ranked": len(group), "labeled": len(binary),
                        "worth_applying": binary.count("worth-applying")}
    edits = [row["edit_minutes"] for row in feedback.values() if row["edit_minutes"] is not None]
    return {"groups": result, "labels": sum(bool(row["decision"]) for row in feedback.values()),
            "median_edit_minutes": median(edits) if edits else None, "edit_samples": len(edits)}


def create_shortlist_blueprint(store):
    board = Blueprint("shortlist", __name__)

    @board.get("/shortlist")
    def index():
        settings = store.settings()
        profile = store.profile()
        feedback = latest_feedback(store)
        candidates = [job for job in store.inbox(settings, profile["facts"]) if job["status"] in {"new", "saved"}]
        postings = posting_statuses(store, candidates)
        ranked = rank_assessed(
            (job for job in candidates if (postings[job["id"]] or {}).get("state") != "closed"),
            profile, settings["locations"],
        )
        groups = {}
        dismissed = request.args.get("skipped") == "1"
        for role, label in ROLE_LABELS.items():
            matching = [job for job in ranked if job["role"] == role
                        and (feedback.get(job["id"], {}).get("decision") == "skip") == dismissed]
            groups[label] = [job | {"posting": postings[job["id"]]} for job in matching[:5]]
        return render_template("shortlist.html", groups=groups, feedback=feedback, decisions=DECISIONS,
                               dismissed=dismissed, metrics=feedback_summary(ranked, feedback))

    @board.post("/jobs/<int:job_id>/fit-feedback")
    def save_feedback(job_id):
        if store.get_job(job_id) is None:
            abort(404)
        destination = url_for("shortlist.index") if request.form.get("from") == "shortlist" else url_for("job_detail", job_id=job_id)
        decision = request.form.get("decision", "")
        time_spent = request.form.get("edit_minutes", "").strip()
        if decision not in DECISIONS | {"": ""} or (time_spent and (
            not time_spent.isascii() or not time_spent.isdigit() or len(time_spent) > 3 or int(time_spent) > 180
        )):
            flash("Choose a fit decision and optionally enter 0 to 180 minutes of editing.", "error")
            return redirect(destination, code=303)
        with store.connection(write=True) as db:
            job_id = store._resolve_job_id(db, job_id)
            current = db.execute("""
                SELECT f.id FROM fit_feedback AS f LEFT JOIN job_redirects AS r ON r.old_id = f.job_id
                WHERE COALESCE(r.job_id, f.job_id) = ? ORDER BY f.id DESC LIMIT 1
            """, (job_id,)).fetchone()
            expected = request.form.get("feedback_version", type=int)
            if expected != (current["id"] if current else 0):
                flash("Fit feedback changed. Review the latest entry before saving.", "error")
            else:
                db.execute("INSERT INTO fit_feedback (job_id, decision, edit_minutes, created_at) VALUES (?, ?, ?, ?)",
                           (job_id, decision, int(time_spent) if time_spent else None, now()))
                flash("Fit feedback saved.")
        return redirect(destination, code=303)

    return board
