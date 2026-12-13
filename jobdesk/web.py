"""Flask routes for the loopback-only application workspace."""

from datetime import date, datetime
import hmac
import re
import secrets

from flask import (
    Flask, abort, flash, redirect, render_template, request, send_file, session, url_for,
)
from werkzeug.utils import secure_filename

from .activity import activity_snapshot, prepare_tracked, scan_runs_with_state
from .assessment import PROFILE_FIELDS, assess, profile_fields
from .drafting import application_packet, ollama_endpoint
from .matching import CEFR_LEVELS, ROLE_LABELS, classify, fold, german_language_review
from .operations import create_operations_blueprint
from .packets import create_packet_blueprint
from .pipeline import Scanner
from .quality import DECISIONS, create_shortlist_blueprint, latest_feedback
from .source_quality import create_source_quality_blueprint, posting_status
from .sources import BOARD_ID, Listing, configured_sources, url_key, valid_url
from .store import EditConflict, FOLLOW_UP_STAGES, STATUS_LABELS, Store

MAX_CV_BYTES = 10 * 1024 * 1024


def text_lines(value, limit, length):
    lines = list(dict.fromkeys(line.strip() for line in value.splitlines() if line.strip()))
    if len(lines) > limit or any(len(line) > length for line in lines):
        raise ValueError(f"Enter up to {limit} lines with at most {length} characters per line.")
    return lines


def display_date(value):
    if not value:
        return ""
    if len(value) == 10:
        return date.fromisoformat(value).strftime("%d %b %Y").lstrip("0")
    return datetime.fromisoformat(value).astimezone().strftime("%d %b %Y, %H:%M").lstrip("0")


def with_review(job, profile):
    notes = []
    if job["source_unconfirmed"]:
        notes.append({
            "label": "Source confirmation needed",
            "detail": "The latest check did not confirm this listing. Check the employer page for its current status.",
            "attention": True,
        })
    elif job["personio_coverage_limited"]:
        notes.append({
            "label": "Partial Personio coverage",
            "detail": "One language feed was unavailable. Check the employer page for the full requirements.",
            "attention": True,
        })
    if not job["description"].strip():
        notes.append({
            "label": "Description missing",
            "detail": "The source supplied no description. Confirm the requirements on the employer page.",
            "attention": True,
        })
    notes.extend(german_language_review(job["description"], profile["german_cefr"]))
    return job | {"review_notes": notes}


def create_app(store=None, scanner=None, *, demo=False):
    app = Flask(__name__)
    store = store or Store()
    scanner = scanner or Scanner(store)
    app.config.update(
        SECRET_KEY=store.session_key(),
        MAX_CONTENT_LENGTH=MAX_CV_BYTES + 65536,
        TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"],
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_NAME="jobdesk_demo" if demo else "session",
        JOBDESK_DEMO=demo,
    )
    app.jinja_env.filters["display_date"] = display_date
    app.extensions["jobdesk_scanner"] = scanner
    app.register_blueprint(create_shortlist_blueprint(store))
    app.register_blueprint(create_packet_blueprint(store))
    app.register_blueprint(create_source_quality_blueprint(store))
    app.register_blueprint(create_operations_blueprint(store))

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(32)
        return session["csrf"]

    @app.before_request
    def validate_post():
        if request.method == "POST":
            origin = request.headers.get("Origin")
            site = request.headers.get("Sec-Fetch-Site")
            # The no-referrer policy masks Origin on same-origin browser form posts.
            same_origin_form = origin == "null" and site == "same-origin"
            if site in {"same-site", "cross-site"} or (
                origin is not None and origin != request.host_url.rstrip("/") and not same_origin_form
            ):
                abort(403)
            supplied = request.form.get("csrf_token", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
                abort(403)
            if demo and request.endpoint in {
                "source_quality.enable", "source_quality.enable_expanded", "source_quality.confirm_queue",
                "source_quality.confirm_job", "packets.check_form",
            }:
                abort(403)

    @app.after_request
    def local_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
            "object-src 'none'"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(413)
    def larger_than_limit(error):
        return render_template("error.html", title="Upload too large",
                               detail="Attach a PDF up to 10 MB."), 413

    @app.context_processor
    def navigation():
        jobs = store.all_jobs()
        today = date.today().isoformat()
        counts = {
            "new": sum(job["status"] == "new" for job in store.inbox(store.settings(), (), jobs)),
            "tracking": sum(job["status"] != "new" or job["has_draft"] for job in jobs),
            "due": sum(is_due(job, today) for job in jobs),
        }
        return {
            "counts": counts, "csrf_token": csrf_token, "status_labels": STATUS_LABELS,
            "role_labels": ROLE_LABELS, "today": today, "is_due": is_due,
        }

    def find_job(job_id, *, facts=()):
        job = store.get_job(job_id, facts=facts)
        if job is None:
            abort(404)
        return job

    @app.get("/")
    def inbox():
        settings = store.settings()
        profile = store.profile()
        jobs = store.inbox(settings, profile["facts"])
        role = request.args.get("role", "")
        search = request.args.get("q", "").strip()[:200]
        if role in ROLE_LABELS:
            jobs = [job for job in jobs if job["role"] == role]
        if search:
            jobs = [job for job in jobs if fold(search) in fold(
                " ".join(job[name] for name in ("title", "employer", "location", "description"))
            )]
        runs = scan_runs_with_state(store, limit=1)
        return render_template("inbox.html", jobs=[with_review(job, profile) for job in jobs],
                               search=search, role=role, settings=settings,
                               latest=runs[0] if runs else None)

    @app.route("/import", methods=["GET", "POST"])
    def import_job():
        if request.method == "POST":
            fields = {
                "title": request.form.get("title", "").strip(),
                "employer": request.form.get("employer", "").strip(),
                "url": request.form.get("url", "").strip(),
                "location": request.form.get("location", "").strip(),
                "description": request.form.get("description", "").strip(),
            }
            if not all(fields.values()):
                flash("Add the job link, title, employer, location and listing text.", "error")
            elif any(len(fields[field]) > limit for field, limit in (
                ("title", 250), ("employer", 200), ("url", 2048), ("location", 200), ("description", 40000),
            )):
                flash("One or more fields exceed the character limit.", "error")
            elif not valid_url(fields["url"]):
                flash("Enter a valid HTTP or HTTPS job link.", "error")
            else:
                hint = request.form.get("role", "")
                job_id = store.import_listing(Listing(
                    url_key(fields["url"]), **fields, type_hint=ROLE_LABELS.get(hint, ""),
                ))
                flash("Listing saved to your inbox.")
                return redirect(url_for("job_detail", job_id=job_id), code=303)
            return render_template("import.html", fields=fields, selected_role=request.form.get("role", "")), 400
        return render_template("import.html", fields={}, selected_role="")

    @app.get("/jobs/<int:job_id>")
    def job_detail(job_id):
        return render_job(job_id)

    def render_job(job_id, *, unsaved_body=None):
        profile = store.profile()
        job = with_review(find_job(job_id, facts=profile["facts"]), profile)
        versions = store.drafts(job_id)
        return render_template(
            "job.html", job=job, profile=profile, versions=versions,
            draft=versions[0] if versions else None, events=store.events(job_id), cv=store.cv(),
            fit=job["fit"], role=job["role_override"] or classify(job["title"], job["type_hint"]),
            unsaved_body=unsaved_body, assessment=assess(job, profile, store.settings()["locations"]),
            fit_feedback=latest_feedback(store).get(job["id"]), fit_decisions=DECISIONS,
            posting=posting_status(store, job),
        )

    @app.post("/jobs/<int:job_id>/draft")
    def save_draft(job_id):
        job = find_job(job_id)
        entered_body = request.form.get("body", "")
        try:
            version = int(request.form.get("version", "0"))
            if request.form.get("action") == "prepare":
                language = request.form.get("language", "auto")
                if language not in {"auto", "de", "en"}:
                    raise ValueError("Choose a valid draft language.")
                draft, saved = prepare_tracked(
                    store, job, store.profile(), language=None if language == "auto" else language,
                    expected_id=version, allow_model=not demo,
                )
                if saved and draft.method == "fallback":
                    flash("Cover letter prepared from your profile. Ollama’s response could not be used.")
                elif saved:
                    flash("Cover letter prepared.")
                else:
                    flash("Your saved cover letter already matches this draft.")
            else:
                body = entered_body.strip()
                if not 1 <= len(body) <= 20000:
                    raise ValueError("Enter a cover letter of up to 20,000 characters.")
                saved = store.save_draft(job_id, body + "\n", "edited", expected_id=version)
                flash("Cover letter saved." if saved else "Your cover letter is up to date.")
        except EditConflict as error:
            flash(str(error), "error")
            return render_job(job_id, unsaved_body=entered_body), 409
        except ValueError as error:
            flash(str(error), "error")
        return redirect(url_for("job_detail", job_id=job_id, _anchor="letter"), code=303)

    def saved_letter(job_id):
        job = find_job(job_id)
        drafts = store.drafts(job_id)
        version = request.args.get("version", type=int)
        if version is None and "version" in request.args:
            abort(404)
        selected = next((draft for draft in drafts if draft["id"] == version), None) if version is not None else (
            drafts[0] if drafts else None
        )
        if selected is None:
            abort(404)
        return job, selected

    @app.get("/jobs/<int:job_id>/packet")
    def packet(job_id):
        job, draft = saved_letter(job_id)
        filename = secure_filename(f"{job['employer']}-{job['title']}")[:100] or "application"
        return send_file(application_packet(draft["body"], store.cv(include_content=True)),
                         mimetype="application/zip", as_attachment=True, download_name=f"{filename}.zip")

    @app.get("/jobs/<int:job_id>/letter")
    def letter(job_id):
        job, draft = saved_letter(job_id)
        return render_template("letter.html", job=job, draft=draft)

    @app.post("/jobs/<int:job_id>/status")
    def status(job_id):
        find_job(job_id)
        from_tracker = request.form.get("from") == "tracker"
        try:
            stage = request.form.get("status")
            revision = request.form.get("revision", type=int)
            if revision is None:
                raise ValueError("Reload the current application before saving.")
            note = request.form.get("note", "").strip()
            if len(note) > 2000:
                raise ValueError("Use up to 2,000 characters for a tracker note.")
            store.update_status(job_id, stage, request.form.get("follow_up") or None, note,
                                expected_status=stage if from_tracker else None, expected_revision=revision)
            flash("Application tracker updated.")
        except ValueError as error:
            flash(str(error), "error")
        if from_tracker:
            return redirect(url_for("tracker"), code=303)
        return redirect(url_for("job_detail", job_id=job_id, _anchor="track"), code=303)

    @app.get("/tracker")
    def tracker():
        today = date.today().isoformat()
        jobs = [job for job in store.all_jobs() if job["status"] != "new" or job["has_draft"]]
        jobs.sort(key=lambda job: (
            job["status"] not in FOLLOW_UP_STAGES, job["follow_up"] is None,
            job["follow_up"] or "", job["id"],
        ))
        selected = request.args.get("stage", "")
        if selected == "due":
            jobs = [job for job in jobs if is_due(job, today)]
        elif selected == "review":
            waiting = store.waiting_review_ids()
            jobs = [job for job in jobs if job["id"] in waiting]
        elif selected in STATUS_LABELS:
            jobs = [job for job in jobs if job["status"] == selected]
        profile = store.profile()
        return render_template("tracker.html", jobs=[with_review(job, profile) for job in jobs], selected=selected)

    @app.get("/activity")
    def activity():
        return render_template("activity.html", snapshot=activity_snapshot(store))

    @app.get("/activity/latest")
    def latest_activity():
        return activity_snapshot(store)

    @app.get("/scans")
    def scans():
        return render_template("scans.html", runs=scan_runs_with_state(store), settings=store.settings())

    @app.get("/scans/latest")
    def latest_scan():
        runs = scan_runs_with_state(store, limit=1)
        run = runs[0] if runs else None
        return {
            "id": run["id"] if run else None, "status": run["status"] if run else "",
            "completed_sources": len(run["sources"]) if run else 0,
            "planned_drafts": run["planned_drafts"] if run else None,
            "completed_drafts": run["completed_drafts"] if run else 0,
        }

    @app.post("/scans")
    def start_scan():
        previous = store.scan_runs(limit=1)
        scan_id, started = scanner.scan("manual", background=True)
        if not started:
            flash("A scan is already running.")
        elif previous and previous[0]["id"] == scan_id:
            flash("Scan resumed.")
        else:
            flash("Scan started.")
        return redirect(url_for("activity" if request.form.get("from") == "activity" else "scans"), code=303)

    @app.get("/preferences")
    def preferences():
        settings = store.settings()
        return render_template(
            "preferences.html", settings=settings, profile=store.profile(), cv=store.cv(),
            search_profile_fields=PROFILE_FIELDS,
            adzuna_enabled="adzuna" in configured_sources(settings),
            ollama_enabled=(not demo and bool(ollama_endpoint())),
            cefr_levels=CEFR_LEVELS,
        )

    @app.post("/preferences/search")
    def save_search():
        try:
            current = store.settings()
            roles = [role for role in ROLE_LABELS if role in request.form.getlist("roles")]
            if not roles:
                raise ValueError("Select at least one role type.")
            board_ids = current["boards"] if demo else text_lines(request.form.get("boards", ""), 50, 110)
            if any(board != "tum-rss" and not BOARD_ID.fullmatch(board) for board in board_ids):
                raise ValueError("Enter each board as provider:board-id, or enter tum-rss.")
            hours = request.form.get("scan_hours", "")
            if not re.fullmatch(r"[0-9]{1,3}", hours) or not 1 <= int(hours) <= 168:
                raise ValueError("Set the scan interval between 1 and 168 hours.")
            internship_region = request.form.get("internship_region", current["internship_region"])
            if internship_region not in {"local", "europe"}:
                raise ValueError("Choose a listed internship area.")
            store.save_preference("search", current | {
                "roles": roles,
                "locations": text_lines(request.form.get("locations", ""), 50, 100),
                "internship_region": internship_region,
                "keywords": text_lines(request.form.get("keywords", ""), 30, 100),
                "boards": board_ids, "scan_hours": int(hours),
                "auto_draft": request.form.get("auto_draft") == "1",
            })
            flash("Search preferences saved.")
        except ValueError as error:
            flash(str(error), "error")
        return redirect(url_for("preferences", _anchor="search"), code=303)

    @app.post("/preferences/profile")
    def save_profile():
        try:
            name = request.form.get("name", "").strip()
            if len(name) > 150:
                raise ValueError("Use up to 150 characters for your name.")
            facts = text_lines(request.form.get("facts", ""), 100, 1000)
            profile = store.profile()
            german_cefr = request.form.get("german_cefr", profile["german_cefr"]).strip().upper()
            if german_cefr and german_cefr not in CEFR_LEVELS:
                raise ValueError("Choose a valid German CEFR level.")
            search_preferences = profile_fields(profile.get("search_preferences", {}), request.form)
            store.save_preference("profile", profile | {"name": name, "facts": facts, "german_cefr": german_cefr,
                                                        "search_preferences": search_preferences})
            flash("Profile saved.")
        except ValueError as error:
            flash(str(error), "error")
        return redirect(url_for("preferences", _anchor="profile"), code=303)

    @app.post("/preferences/cv")
    def save_cv():
        if request.form.get("action") == "remove":
            store.remove_cv()
            flash("CV removed.")
        else:
            upload = request.files.get("cv")
            content = upload.read(MAX_CV_BYTES + 1) if upload else b""
            if not re.match(rb"%PDF-\d\.\d", content) or not content.rstrip().endswith(b"%%EOF"):
                flash("Choose a PDF CV.", "error")
            elif len(content) > MAX_CV_BYTES:
                flash("Choose a PDF CV up to 10 MB.", "error")
            else:
                filename = secure_filename(upload.filename or "")[:125]
                filename = filename if filename.lower().endswith(".pdf") else "CV.pdf"
                store.save_cv(filename, content)
                flash("CV attached.")
        return redirect(url_for("preferences", _anchor="cv"), code=303)

    return app


def is_due(job, today):
    return bool(job["status"] in FOLLOW_UP_STAGES and job["follow_up"] and job["follow_up"] <= today)
