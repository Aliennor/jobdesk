from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from jobdesk.demo import create_demo_app


class DemoTest(unittest.TestCase):
    def test_demo_runs_the_sample_workflow_and_exports_without_a_model(self):
        with TemporaryDirectory() as directory:
            demo_path = Path(directory) / "demo"
            personal_path = Path(directory) / "personal"
            with patch.dict("os.environ", {
                "JOBDESK_DATA_DIR": str(personal_path), "ADZUNA_APP_ID": "fixture",
                "ADZUNA_APP_KEY": "fixture", "OLLAMA_MODEL": "fixture",
            }):
                with patch("jobdesk.drafting.ollama_endpoint", side_effect=AssertionError("Model called")):
                    app = create_demo_app(demo_path)
                    client = app.test_client()
                    run = client.get("/activity/latest").json["scan"]
                    self.assertEqual((run["completed_sources"], run["matches"], run["saved_drafts"]), (2, 4, 3))

            self.assertFalse(personal_path.exists())
            self.assertTrue(client.get("/").headers["Set-Cookie"].startswith("jobdesk_demo="))
            store = app.extensions["jobdesk_scanner"].store
            job = next(item for item in store.all_jobs() if item["external_id"] == "workflow")
            packet = f"/jobs/{job['id']}/application-packet"
            page = client.get(packet).get_data(as_text=True)
            self.assertIn("Fictional listings and applicant details", page)
            self.assertIn("Academic transcript", page)
            self.assertIn("Upload missing", page)
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
            self.assertNotIn("Enable source", client.get("/sources").get_data(as_text=True))
            blocked = client.post("/sources/enable-expanded", data={"csrf_token": csrf})
            self.assertEqual(blocked.status_code, 403)
            result = client.post(packet + "/export", data={
                "csrf_token": csrf, "job_id": str(job["id"]), "format": "letter",
                "version": str(store.drafts(job["id"])[0]["id"]),
            })
            self.addCleanup(result.close)
            self.assertEqual(result.status_code, 200)
            with ZipFile(BytesIO(result.data)) as archive:
                self.assertIn("cover-letter.pdf", archive.namelist())
                self.assertIn(b"Academic transcript", archive.read("applicant-checklist.txt"))
