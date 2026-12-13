import unittest

from jobdesk.sources import STARTER_BOARDS, TUM_RSS_URL, collect


class TumFeedTests(unittest.TestCase):
    def test_default_rss_maps_categories_and_preserves_source(self):
        fixture = b"""<rss version="2.0"><channel>
            <item>
                <title>Software Engineering</title>
                <description>&lt;p&gt;Write Python.&lt;/p&gt;</description>
                <link>https://jobportal.community.tum.de/show/123</link>
                <guid>job-123</guid>
                <category>Werkstudent</category><category>Example Research</category>
                <category>Munich</category><category>Germany</category>
            </item>
        </channel></rss>"""

        def fetch(url):
            self.assertEqual(url, TUM_RSS_URL)
            return fixture

        result = collect("tum-rss", {}, fetch)
        self.assertIn("tum-rss", STARTER_BOARDS)
        self.assertEqual(result.scope, "limited")
        self.assertEqual(len(result.listings), 1)
        job = result.listings[0]
        self.assertEqual((job.external_id, job.type_hint), ("job-123", "Werkstudent"))
        self.assertEqual((job.employer, job.location), ("Example Research", "Munich"))
        self.assertEqual(job.description, "Write Python.")
        self.assertEqual(job.url, "https://jobportal.community.tum.de/show/123")

    def test_feed_rejects_dtd_even_in_utf16(self):
        doc = '<!DOCTYPE rss [<!ENTITY x "unexpected">]><rss><channel>&x;</channel></rss>'
        result = collect("tum-rss", {}, lambda _: doc.encode("utf-16"))
        self.assertEqual(result.scope, "failed")
        self.assertIn("document type", result.detail)
