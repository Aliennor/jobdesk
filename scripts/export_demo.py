"""Export an interactive-navigation, read-only snapshot of the fictional demo."""

import argparse
from html import escape, unescape
from pathlib import Path
import re
from shutil import copyfile
from tempfile import TemporaryDirectory

from jobdesk.demo import create_demo_app


def snapshot(html, routes):
    def display_form(match):
        classes = re.search(r'\bclass="([^"]*)"', match[0])
        extra = f" {classes[1]}" if classes else ""
        return f'<div class="form-snapshot{extra}" inert>'

    def public_link(match):
        destination = unescape(match[1])
        path, fragment, anchor = destination.partition("#")
        if not path and fragment:
            return match[0]
        if path.startswith("/static/") and path.endswith(".css"):
            return f'href="{escape(path.removeprefix("/"), quote=True)}"'
        if path in routes:
            target = routes[path] + (fragment + anchor if fragment else "")
            return f'href="{escape(target, quote=True)}"'
        return 'aria-disabled="true"'

    html = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.DOTALL)
    html = re.sub(r'<input\b(?=[^>]*\btype="hidden")[^>]*>', "", html)
    html = re.sub(r"<form\b[^>]*>", display_form, html)
    html = html.replace("</form>", "</div>")
    html = re.sub(r'href="([^"]*)"', public_link, html)
    html = html.replace("</head>", '<link rel="stylesheet" href="static/showcase.css">\n</head>')
    html = html.replace(
        "Demo workspace · Fictional listings and applicant details",
        'Read-only walkthrough · Fictional listings and applicant details · '
        '<a href="https://github.com/Aliennor/jobdesk">Source and local demo</a>',
    )
    return "\n".join(line.rstrip() for line in html.splitlines()) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    destination = parser.parse_args().destination
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="jobdesk-showcase-") as directory:
        app = create_demo_app(directory)
        store = app.extensions["jobdesk_scanner"].store
        routes = {
            "/": "inbox.html", "/activity": "index.html", "/shortlist": "shortlist.html",
            "/tracker": "tracker.html", "/tracker?stage=review": "review.html",
            "/sources": "sources.html", "/scans": "scans.html", "/operations": "operations.html",
        }
        for job in store.all_jobs():
            path = f"/jobs/{job['id']}"
            routes[path] = f"job-{job['id']}.html"
            routes[path + "/application-packet"] = f"packet-{job['id']}.html"
        with app.test_client() as client:
            for path, filename in routes.items():
                response = client.get(path)
                if response.status_code != 200:
                    raise RuntimeError(f"Could not export {path}: HTTP {response.status_code}")
                page = snapshot(response.get_data(as_text=True), routes)
                (destination / filename).write_text(page, encoding="utf-8")
        static = destination / "static"
        static.mkdir(exist_ok=True)
        for filename in ("jobdesk.css", "activity.css"):
            copyfile(Path(app.static_folder) / filename, static / filename)
        (static / "showcase.css").write_text(
            ".rail nav a[aria-disabled=true], .form-snapshot button { display: none; }\n"
            "a[aria-disabled=true] { color: inherit; text-decoration: none; }\n",
            encoding="utf-8",
        )
        (destination / ".nojekyll").touch()


if __name__ == "__main__":
    main()
