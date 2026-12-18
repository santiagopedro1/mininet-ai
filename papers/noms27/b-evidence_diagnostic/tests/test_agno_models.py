import json
import importlib.util
import unittest
from unittest.mock import patch

AGNO_INSTALLED = importlib.util.find_spec("agno") is not None
if AGNO_INSTALLED:
    from ollama import ChatResponse
    from noms27.agno_models import AgnoSystemTwoClient, Detection, Diagnosis

from noms27.experiment import run_case


@unittest.skipUnless(AGNO_INSTALLED, "Install the agno extra to test the optional backend")
class AgnoOutputTests(unittest.TestCase):
    def response(self, answer, **kwargs):
        return ChatResponse(model="test", message={"role": "assistant", "content": json.dumps(answer)},
                            done=True, done_reason="stop", prompt_eval_count=100, eval_count=20,
                            **kwargs)

    def test_chat_uses_native_stage_schema_and_records_actual_request(self):
        for stage in ("detect", "diagnose"):
            with self.subTest(stage=stage):
                answer = {"evidence": ["s1: offered 20 Mbps exceeds capacity 10 Mbps"]}
                answer.update({"has_problem": True} if stage == "detect" else {"label": "capacity_issue"})
                records = []
                snapshot, context = {"switches": []}, {"detection": {"has_problem": True}}
                client = AgnoSystemTwoClient("http://example.test", "test", 12, 128,
                                             think=True, num_ctx=4096)
                with patch("ollama.Client.chat", return_value=self.response(answer)) as chat:
                    result = client.call(stage, snapshot, context, records)
                chat.assert_called_once()
                request = chat.call_args.kwargs
                self.assertEqual(request["format"],
                                 (Detection if stage == "detect" else Diagnosis).model_json_schema())
                self.assertFalse(request["format"]["additionalProperties"])
                self.assertEqual(request["options"], {"temperature": 0, "num_predict": 128, "num_ctx": 4096})
                self.assertTrue(request["think"])
                self.assertEqual(request["model"], "test")
                user = [m for m in request["messages"] if m["role"] == "user"]
                self.assertEqual(len(user), 1)
                self.assertEqual(json.loads(user[0]["content"]),
                                 {"telemetry": snapshot, "previous_stage": context})
                self.assertEqual(result, {**answer, "tokens": {"input": 100, "output": 20}})
                self.assertEqual(records[0]["request"], request)
                self.assertEqual(records[0]["parsed"], result)
                self.assertGreaterEqual(records[0]["latency_seconds"], 0)
                json.dumps(records)

    def test_calls_have_no_conversation_history(self):
        client = AgnoSystemTwoClient("http://example.test", "test")
        with patch("ollama.Client.chat", return_value=self.response({"label": "no_error", "evidence": []})) as chat:
            for index in range(2):
                client.call("diagnose", {"index": index}, None, [])
        for index, call in enumerate(chat.call_args_list):
            users = [m for m in call.kwargs["messages"] if m["role"] == "user"]
            self.assertEqual(len(users), 1)
            self.assertEqual(json.loads(users[0]["content"])["telemetry"], {"index": index})

    def test_truncated_response_is_failed_even_when_parseable(self):
        raw = self.response({"label": "no_error", "evidence": []})
        raw.done_reason = "length"
        records = []
        with patch("ollama.Client.chat", return_value=raw) as chat:
            with self.assertRaisesRegex(Exception, "Ollama response truncated"):
                AgnoSystemTwoClient("http://example.test", "test").call("diagnose", {}, None, records)
        chat.assert_called_once()
        self.assertEqual(records[0]["raw_response"]["done_reason"], "length")
        self.assertEqual(records[0]["tokens"], {"input": 100, "output": 20})
        self.assertIn("error", records[0])
        self.assertNotIn("parsed", records[0])

    def test_invalid_outputs_fail_without_retry_and_preserve_usage(self):
        for answer in ({"label": "unknown", "evidence": []},
                       {"label": "no_error", "evidence": ["x" * 241]},
                       {"label": "no_error", "evidence": ["x"] * 4},
                       {"label": "no_error", "evidence": [], "confidence": 1}):
            with self.subTest(answer=answer):
                records = []
                with patch("ollama.Client.chat", return_value=self.response(answer)) as chat:
                    with self.assertRaises(ValueError):
                        AgnoSystemTwoClient("http://example.test", "test").call("diagnose", {}, None, records)
                chat.assert_called_once()
                self.assertIn("raw_response", records[0])
                self.assertEqual(records[0]["tokens"], {"input": 100, "output": 20})
                self.assertIn("error", records[0])

    def test_transport_failure_is_counted_as_s2_attempt(self):
        with patch("ollama.Client.chat", side_effect=RuntimeError("offline")) as chat:
            row = run_case(1, {}, None, AgnoSystemTwoClient("http://example.test", "test"))
        chat.assert_called_once()
        self.assertEqual(row["s2_calls"], 1)
        self.assertIsNone(row["prediction"])
        self.assertIn("offline", row["error"])
        self.assertIn("latency_seconds", row["calls"][0])
