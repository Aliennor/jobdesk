import io
from http.client import IncompleteRead
import json
import os
import unittest
from unittest.mock import Mock, patch

from jobdesk.drafting import draft_language, ollama_endpoint, prepare


JOB = {
    "title": "Werkstudent Data Analytics",
    "employer": "Example Energy",
    "description": "Deine Aufgaben: Auswertung von Messdaten. Voraussetzungen: Studium und Python-Kenntnisse.",
}
PROFILE = {
    "name": "Sample Applicant",
    "facts": ["Ich habe mit Python Messdaten ausgewertet.", "Ich habe ein fakultätsweites Treffen organisiert."],
}
CONFIG = {"OLLAMA_HOST": "127.0.0.1:11436", "OLLAMA_MODEL": "local-model", "OLLAMA_FALLBACK_MODEL": ""}


def local_reply(data):
    body = {"message": {"content": json.dumps(data)}}
    client = Mock()
    client.open.return_value = io.BytesIO(json.dumps(body).encode())
    return client


class LocalDraftTests(unittest.TestCase):
    def test_model_selects_exact_profile_statements_and_role_focus(self):
        model = local_reply({"evidence_ids": [1], "focus": "die Auswertung von Messdaten"})
        with patch.dict(os.environ, CONFIG), patch("jobdesk.drafting.build_opener", return_value=model):
            letter = prepare(JOB, PROFILE)
        self.assertEqual(draft_language(JOB), "de")
        self.assertEqual(letter.method, "ollama")
        self.assertEqual(letter.evidence, (PROFILE["facts"][0],))
        self.assertIn(PROFILE["facts"][0], letter.body)
        self.assertIn("Besonders interessiert mich die Auswertung von Messdaten.", letter.body)
        self.assertNotIn(PROFILE["facts"][1], letter.body)
        request = model.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:11436/api/chat")
        self.assertNotIn(PROFILE["name"], request.data.decode())
        self.assertFalse(json.loads(request.data)["think"])

    def test_invalid_evidence_ids_fall_back_to_verified_facts(self):
        model = local_reply({"evidence_ids": [99], "focus": "unverified company detail"})
        with patch.dict(os.environ, CONFIG), patch("jobdesk.drafting.build_opener", return_value=model):
            letter = prepare(JOB, PROFILE, language="en")
        self.assertEqual(letter.method, "fallback")
        self.assertCountEqual(letter.evidence, PROFILE["facts"])
        self.assertTrue(letter.body.startswith("Application for"))
        self.assertNotIn("unverified company detail", letter.body)

    def test_focus_without_support_in_listing_is_omitted(self):
        model = local_reply({"evidence_ids": [1], "focus": "the management of social media"})
        with patch.dict(os.environ, CONFIG), patch("jobdesk.drafting.build_opener", return_value=model):
            letter = prepare(JOB, PROFILE, language="en")
        self.assertEqual(letter.method, "ollama")
        self.assertNotIn("social media", letter.body)

    def test_truncated_model_reply_uses_template(self):
        model = Mock()
        model.open.side_effect = IncompleteRead(b'{"message":')
        with patch.dict(os.environ, CONFIG), patch("jobdesk.drafting.build_opener", return_value=model):
            letter = prepare(JOB, PROFILE)
        self.assertEqual(letter.method, "fallback")
        self.assertIn(PROFILE["facts"][0], letter.body)

    def test_excessively_nested_model_reply_uses_template(self):
        model = Mock()
        model.open.return_value = io.BytesIO(b"[" * 3000 + b"0" + b"]" * 3000)
        with patch.dict(os.environ, CONFIG), patch("jobdesk.drafting.build_opener", return_value=model):
            letter = prepare(JOB, PROFILE)
        self.assertEqual(letter.method, "fallback")
        self.assertIn(PROFILE["facts"][0], letter.body)

    def test_bad_primary_response_retries_a_distinct_local_model(self):
        model = local_reply({"evidence_ids": [1], "focus": "die Auswertung von Messdaten"})
        unavailable = OSError("primary model not loaded")
        model.open.side_effect = [
            unavailable,
            io.BytesIO(json.dumps({"message": {"content": '{"evidence_ids":[1],"focus":""}'}}).encode()),
        ]
        with patch.dict(os.environ, CONFIG | {"OLLAMA_FALLBACK_MODEL": "smaller-local-model"}), patch(
            "jobdesk.drafting.build_opener", return_value=model,
        ):
            letter = prepare(JOB, PROFILE)
        self.assertEqual(letter.method, "ollama")
        requests = [json.loads(call.args[0].data)["model"] for call in model.open.call_args_list]
        self.assertEqual(requests, ["local-model", "smaller-local-model"])

    def test_cloud_fallback_is_never_contacted_after_primary_failure(self):
        model = Mock()
        model.open.side_effect = OSError("primary model not loaded")
        with patch.dict(os.environ, CONFIG | {"OLLAMA_FALLBACK_MODEL": "example:cloud"}), patch(
            "jobdesk.drafting.build_opener", return_value=model,
        ):
            letter = prepare(JOB, PROFILE)
        self.assertEqual(letter.method, "fallback")
        self.assertIn(PROFILE["facts"][0], letter.body)
        self.assertEqual(model.open.call_count, 1)

    def test_endpoint_refuses_remote_host_and_cloud_model(self):
        with patch.dict(os.environ, CONFIG | {"OLLAMA_HOST": "https://model.example.org"}):
            self.assertIsNone(ollama_endpoint())
        with patch.dict(os.environ, CONFIG | {"OLLAMA_MODEL": "example:cloud"}):
            self.assertIsNone(ollama_endpoint())
