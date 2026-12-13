import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from jobdesk.enterprise_smart import collect_smartrecruiters
from jobdesk.matching import match
from jobdesk.sources import collect


BOARD = "BoschGroup"
SOURCE = f"smartrecruiters:{BOARD}"
SETTINGS = {
    "roles": ["working-student", "internship"],
    "locations": ["Munich", "Garching"],
    "internship_region": "europe",
    "keywords": ["Python"],
}


def posting(job_id, title, city, country, employment="full-time"):
    return {
        "id": str(job_id), "name": title, "location": {"city": city, "country": country},
        "typeOfEmployment": {"id": employment, "label": "Full-time"},
    }


def details(summary):
    url = f"https://jobs.smartrecruiters.com/{BOARD}/{summary['id']}"
    return summary | {
        "company": {"name": "Bosch Group"}, "postingUrl": url, "applyUrl": url + "/apply",
        "jobAd": {"sections": {
            "companyDescription": {"text": "<p>About Bosch</p>"},
            "jobDescription": {"title": "Job Description", "text": "<p>Build data pipelines.</p>"},
            "qualifications": {"title": "Qualifications", "text": "<ul><li>Experience with Python</li></ul>"},
        }},
    }


class SmartRecruitersTest(unittest.TestCase):
    def test_public_entry_point_enriches_deduplicates_and_applies_country_evidence(self):
        student = posting(1, "Working Student in Data Engineering", "Garching", "de", "intern")
        intern = posting(2, "Data Engineering Internship", "Gliwice", "pl")
        stage = posting(3, "Stage 6 mois - ingénierie logicielle", "Lyon", "fr")
        queries = {
            "Werkstudent": [student, posting(4, "Werkstudent Software", "Garching", "jp")],
            "working student": [student, posting(5, "Working Student in AI", "Berlin", "de")],
            "internship": [intern, posting(6, "Data Internship", "Paris", "us"),
                           posting(7, "Data Internship", "Remote", "")],
            "intern": [intern, posting(8, "Senior Software Engineer", "Munich", "de")],
            "stage": [stage],
        }
        originals = {summary["id"]: summary for summary in (student, intern, stage)}
        detail_requests = []

        def get(url):
            parts = urlsplit(url)
            self.assertEqual(parts.netloc, "api.smartrecruiters.com")
            self.assertTrue(parts.path.startswith(f"/v1/companies/{BOARD}/postings"))
            if parts.query:
                params = parse_qs(parts.query)
                term, = params["q"]
                self.assertEqual(params["destination"], ["PUBLIC"])
                self.assertNotIn("city", params)
                if term in {"Werkstudent", "working student"}:
                    self.assertEqual(params["country"], ["de"])
                else:
                    self.assertNotIn("country", params)
                rows = queries.get(term, [])
                return json.dumps({"offset": 0, "totalFound": len(rows), "content": rows})
            job_id = parts.path.rsplit("/", 1)[-1]
            detail_requests.append(job_id)
            return json.dumps(details(originals[job_id]))

        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual((result.source, result.scope), (SOURCE, "limited"))
        self.assertCountEqual(detail_requests, originals)
        listings = {listing.external_id: listing for listing in result.listings}
        self.assertEqual([listings[job_id].location for job_id in ("1", "2", "3")],
                         ["Garching, Germany", "Gliwice, Poland", "Lyon, France"])
        self.assertEqual(listings["3"].title, stage["name"])
        for listing in listings.values():
            self.assertEqual(listing.employer, "Bosch Group")
            self.assertIn("Qualifications\nExperience with Python", listing.description)
            self.assertEqual(listing.apply_url, listing.url + "/apply")
            self.assertIsNotNone(match(vars(listing), SETTINGS))

    def test_request_budget_with_each_role_scope(self):
        for roles, expected_search_requests in (
            (["working-student", "internship"], 22), (["working-student"], 4), (["internship"], 18),
        ):
            with self.subTest(roles=roles):
                search_requests = []
                detail_requests = []
                title = "Working Student in Software" if "working-student" in roles else "Software Internship"

                def get(url):
                    parts = urlsplit(url)
                    if parts.query:
                        params = parse_qs(parts.query)
                        search_requests.append(params)
                        offset = int(params["offset"][0])
                        self.assertEqual(params["country"], ["de"])
                        self.assertEqual(params["limit"], ["100"])
                        self.assertIn(offset, {0, 100})
                        rows = [posting(index, title, "Munich", "de") for index in range(offset, offset + 100)]
                        return json.dumps({"offset": offset, "totalFound": 999, "content": rows})
                    job_id = parts.path.rsplit("/", 1)[-1]
                    detail_requests.append(job_id)
                    return json.dumps(details(posting(job_id, title, "Munich", "de")))

                settings = SETTINGS | {"roles": roles, "internship_region": "local"}
                with patch("jobdesk.enterprise_smart.monotonic", return_value=0):
                    result = collect_smartrecruiters(SOURCE, BOARD, "Bosch Group", settings, get)
                self.assertEqual((result.scope, len(result.listings)), ("limited", 16))
                self.assertEqual(len(search_requests), expected_search_requests)
                self.assertEqual(len(set(detail_requests)), 16)
                self.assertIn(f"{expected_search_requests // 2} searches reached the page limit.", result.detail)

    def test_first_rate_limit_stops_public_searches(self):
        def get(url):
            calls.append(url)
            raise HTTPError(url, 429, "rate limit", None, None)

        calls = []
        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual(len(calls), 1)
        self.assertEqual((result.scope, result.listings), ("failed", ()))
        self.assertIn("HTTP 429", result.detail)

    def test_search_deadline_preserves_time_to_fetch_found_postings(self):
        clock = [0]
        calls = []
        student = posting(1, "Working Student in Software", "Garching", "de")

        def get(url):
            calls.append(url)
            if urlsplit(url).query:
                clock[0] = 26
                return json.dumps({"offset": 0, "totalFound": 1, "content": [student]})
            return json.dumps(details(student))

        with patch("jobdesk.enterprise_smart.monotonic", side_effect=lambda: clock[0]):
            result = collect(SOURCE, SETTINGS, get)
        self.assertEqual(len(calls), 2)
        self.assertEqual([listing.external_id for listing in result.listings], ["1"])
        self.assertIn("Reached the time limit.", result.detail)

    def test_wholly_invalid_pages_report_failed_coverage(self):
        for content in ([], [None]):
            with self.subTest(content=content):
                result = collect(SOURCE, SETTINGS, lambda _: json.dumps({"offset": 0, "totalFound": 4, "content": content}))
                self.assertEqual((result.scope, result.listings), ("failed", ()))

    def test_detail_budget_covers_working_students_on_an_internship_heavy_board(self):
        student = posting(1, "Working Student in Software", "Garching", "de")
        interns = [posting(index, "Python Internship", "Lyon", "fr") for index in range(2, 25)]
        summaries = {summary["id"]: summary for summary in (student, *interns)}

        def get(url):
            parts = urlsplit(url)
            if parts.query:
                term, = parse_qs(parts.query)["q"]
                rows = {"working student": [student], "internship": interns}.get(term, [])
                return json.dumps({"offset": 0, "totalFound": len(rows), "content": rows})
            return json.dumps(details(summaries[parts.path.rsplit("/", 1)[-1]]))

        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual(result.scope, "limited")
        self.assertEqual(len(result.listings), 16)
        self.assertEqual(result.listings[0].external_id, "1")

    def test_detail_errors_preserve_good_listings_from_a_partial_search(self):
        rows = [posting(index, "Python Internship", "Paris", "fr") for index in range(1, 5)]
        requests = []

        def get(url):
            requests.append(url)
            parts = urlsplit(url)
            if parts.query:
                params = parse_qs(parts.query)
                if params["q"] == ["internship"]:
                    return json.dumps({"offset": 0, "totalFound": len(rows), "content": rows})
                if params["q"] == ["intern"]:
                    return json.dumps({"offset": 1, "totalFound": 1, "content": []})
                return json.dumps({"offset": 0, "totalFound": 0, "content": []})
            index = int(parts.path.rsplit("/", 1)[-1])
            if index == 3:
                raise HTTPError(url, 429, "rate limit", None, None)
            result = details(rows[index - 1])
            if index == 2:
                result["jobAd"]["sections"].pop("jobDescription")
                result["jobAd"]["sections"].pop("qualifications")
            return json.dumps(result)

        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual((result.scope, [listing.external_id for listing in result.listings]), ("limited", ["1"]))
        self.assertIn("Checked details for 3 of 4 student postings", result.detail)
        self.assertIn("3 feed or posting errors", result.detail)
        self.assertIn("HTTP 429", result.detail)
        self.assertEqual(requests[-1].rsplit("/", 1)[-1], "3")


if __name__ == "__main__":
    unittest.main()
