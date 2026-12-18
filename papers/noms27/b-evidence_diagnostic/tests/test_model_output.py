import json
import unittest

from noms27.data import LABELS
from noms27.models import SystemTwoClient


class _StubTransport:
    def __init__(self, response):
        self.response = response
        self.payloads = []

    def post_json(self, url, payload, *, headers, timeout_seconds, max_response_bytes):
        self.payloads.append(payload)
        return self.response


class OllamaOutputTests(unittest.TestCase):
    def test_request_constrains_output_to_stage_schema(self):
        for stage in ("detect", "diagnose"):
            answer = {"evidence": []}
            answer.update({"has_problem": True} if stage == "detect" else {"label": "capacity_issue"})
            raw = {"message": {"content": json.dumps(answer)}, "done_reason": "stop"}
            transport = _StubTransport(raw)
            result = SystemTwoClient("http://example.test", "test", transport=transport).call(
                stage, {}, None, []
            )
            body = transport.payloads[0]
            schema = body["format"]
            self.assertNotIn("confidence", body["messages"][0]["content"].lower())
            self.assertNotIn("confidence", schema["properties"])
            self.assertEqual(result, {**answer, "tokens": None})
            self.assertIsInstance(schema, dict)
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["required"]), set(answer))
            if stage == "diagnose":
                self.assertEqual(schema["properties"]["label"]["enum"], list(LABELS))
            self.assertEqual(schema["properties"]["evidence"]["maxItems"], 3)

    def test_truncation_is_explicit_and_raw_response_and_usage_survive(self):
        # Minimal replay of an unterminated string with Ollama's actual finish metadata.
        raw = {"message": {"content": '{"evidence":["unfinished'},
               "done": True, "done_reason": "length", "eval_count": 4096,
               "prompt_eval_count": 16386}
        records = []
        with self.assertRaisesRegex(ValueError, "Ollama response truncated.*4096"):
            SystemTwoClient("http://example.test", "test", transport=_StubTransport(raw)).call(
                "diagnose", {}, None, records
            )
        self.assertEqual(records[0]["raw_response"], raw)
        self.assertEqual(records[0]["tokens"], {"input": 16386, "output": 4096})
        self.assertNotIn("parsed", records[0])

    def test_length_finish_rejects_even_parseable_partial_answer(self):
        raw = {"message": {"content": json.dumps({"label": "no_error", "evidence": []})},
               "done_reason": "length"}
        with self.assertRaisesRegex(ValueError, "Ollama response truncated"):
            SystemTwoClient("http://example.test", "test", transport=_StubTransport(raw)).call(
                "diagnose", {}, None, []
            )

    def test_nontruncation_malformed_json_remains_an_error(self):
        raw = {"message": {"content": '{"evidence":["unfinished'}, "done_reason": "stop"}
        with self.assertRaises(json.JSONDecodeError):
            SystemTwoClient("http://example.test", "test", transport=_StubTransport(raw)).call(
                "diagnose", {}, None, []
            )
