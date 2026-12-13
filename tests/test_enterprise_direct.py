import json
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from jobdesk.enterprise_direct import MAX_PAGES, PAGE_SIZE
from jobdesk.sources import collect


SOURCE = "enterprise:amazon"
SETTINGS = {
    "roles": ["working-student", "internship"],
    "locations": ["Munich", "Garching"],
    "internship_region": "europe",
    "keywords": ["Python"],
}


def place(city, country, name):
    return json.dumps({"city": city, "countryIso2a": country, "normalizedCountryName": name})


def posting(job_id, title, *locations):
    return {
        "id": f"search-{job_id}",
        "id_icims": job_id,
        "title": title,
        "job_path": f"/en/jobs/{job_id}/official-slug",
        "locations": locations,
        "company_name": "Amazon Development Center Germany GmbH",
        "description": "<p>Build internal tools.</p>",
        "description_short": "Short summary",
        "basic_qualifications": "<ul><li>German B2</li><li>Current enrollment</li></ul>",
        "preferred_qualifications": "Experience with &amp; interest in cloud software",
    }


def page(rows, hits=None):
    return json.dumps({"error": None, "jobs": rows, "hits": len(rows) if hits is None else hits})


class AmazonDiscoveryTests(unittest.TestCase):
    def test_official_search_filters_and_preserves_postings(self):
        munich = place("Munich", "DE", "Germany")
        berlin = place("Berlin", "DE", "Germany")
        places = (place("London", "CA", "Canada"), place("Dublin", "IE", "Ireland"))
        intern = posting("10571025", "Network Development Engineer Intern", *places)
        student = posting("10557649", "Working Student 2027 - Solutions Architect", munich)
        requests = []

        def get(url):
            parts = urlsplit(url)
            self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "www.amazon.jobs", "/en/search.json"))
            query = parse_qs(parts.query)
            requests.append((query["base_query"][0], query.get("country"), query["offset"]))
            if "country" in query:
                return page([student, posting("2", "Working Student", berlin)])
            if query["offset"] == ["0"]:
                return page([intern, student, posting("3", "Intern", place("Paris", "US", "United States"))], hits=5)
            return page([intern, posting("4", "Intern", place("Remote", "", ""))], hits=5)

        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual(requests, [("working student", ["DEU"], ["0"]), ("intern", None, ["0"]), ("intern", None, ["3"])])
        self.assertEqual(result.scope, "limited")
        one, two = result.listings
        self.assertEqual(one.external_id, "10557649")
        self.assertEqual(two.external_id, "10571025")
        self.assertEqual(two.url, "https://www.amazon.jobs/en/jobs/10571025/official-slug")
        self.assertEqual(two.location, "London, Canada | Dublin, Ireland")
        self.assertEqual(two.employer, "Amazon Development Center Germany GmbH")
        self.assertEqual(two.description, "Build internal tools.\n\nBasic Qualifications\nGerman B2\nCurrent enrollment"
                         "\n\nPreferred Qualifications\nExperience with & interest in cloud software")

    def test_partial_results_include_query_and_malformed_record_diagnostics(self):
        def get(url):
            query = parse_qs(urlsplit(url).query)
            if query["base_query"] == ["working student"]:
                raise HTTPError(url, 503, "Unavailable", {}, None)
            valid = posting("1", "Internship", place("Paris", "FR", "France"))
            invalid = dict(valid, job_path="//unrelated.example/en/jobs/1")
            return page([valid, invalid, 0])

        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual(result.scope, "limited")
        self.assertEqual([row.external_id for row in result.listings], ["1"])
        self.assertIn("working student at offset 0: Provider returned HTTP 503.", result.detail)
        self.assertIn("intern skipped 2 malformed postings.", result.detail)

    def test_pagination_is_bounded_and_duplicate_ids_are_merged(self):
        offsets = []
        row = posting("1", "Internship", place("Paris", "FR", "France"))

        def get(url):
            query = parse_qs(urlsplit(url).query)
            offsets.append(int(query["offset"][0]))
            self.assertEqual(query["result_limit"], [str(PAGE_SIZE)])
            return page([row] * PAGE_SIZE, hits=10_000)

        result = collect(SOURCE, SETTINGS | {"roles": ["internship"]}, get)
        self.assertEqual(offsets, list(range(0, MAX_PAGES * PAGE_SIZE, PAGE_SIZE)))
        self.assertEqual(len(result.listings), 1)
        self.assertEqual(result.scope, "limited")
        self.assertIn("page limit", result.detail)

    def test_empty_and_unusable_responses_have_distinct_scope(self):
        settings = SETTINGS | {"roles": ["internship"], "internship_region": "local"}

        def get(url):
            self.assertEqual(parse_qs(urlsplit(url).query)["country"], ["DEU"])
            return page([])

        self.assertEqual(collect(SOURCE, settings, get).scope, "limited")
        invalid = collect(SOURCE, settings, lambda _: page([], hits=1))
        self.assertEqual(invalid.scope, "failed")
        self.assertIn("empty page", invalid.detail)
        malformed = collect(SOURCE, settings, lambda _: page([None]))
        self.assertEqual(malformed.scope, "failed")
        self.assertIn("malformed postings", malformed.detail)

    def test_rate_limit_stops_further_requests(self):
        requests = []

        def get(url):
            requests.append(url)
            raise HTTPError(url, 429, "Too Many Requests", {}, None)

        result = collect(SOURCE, SETTINGS, get)
        self.assertEqual(len(requests), 1)
        self.assertEqual(result.scope, "failed")
        self.assertIn("HTTP 429", result.detail)


if __name__ == "__main__":
    unittest.main()
