import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from noms27.data import LABELS, dataset_variants, generate, make_snapshot
from noms27.experiment import run_case, summarize
from noms27.models import SystemOneClient, SystemTwoClient, parse_decision, token_counts, validate_response


def detected(problem=True, confidence=.9):
    return {"has_problem": problem, "confidence": confidence, "evidence": []}


def diagnosed(label="capacity_issue", confidence=.9):
    return {"label": label, "confidence": confidence, "evidence": []}


class FakeModel:
    def __init__(self, role, *answers, tokens=None):
        self.role = role
        self.tokens = tokens
        self.answers = iter(answers)

    def call(self, stage, snapshot, context, records):
        record = {"role": self.role, "stage": stage, "context": context}
        if self.tokens is not None:
            record["tokens"] = dict(self.tokens)
        records.append(record)
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return answer


class DatasetTests(unittest.TestCase):
    def test_balanced_dataset_and_overwrite_protection(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory)
            generate(path)
            manifest = json.loads((path / "manifest.json").read_text())
            self.assertEqual(Counter(item["label"] for item in manifest), dict.fromkeys(LABELS, 5))
            self.assertEqual(len(list((path / "logs").glob("*.json"))), 20)
            for item in manifest:
                snapshot = json.loads((path / item["file"]).read_text())
                self.assertNotIn("label", snapshot)
                self.assertNotIn(item["label"], item["file"])
            with self.assertRaises(FileExistsError):
                generate(path)

    def test_custom_switch_count_covers_every_fault_location(self):
        for switches in (1, 6):
            with self.subTest(switches=switches), tempfile.TemporaryDirectory(dir=".") as directory:
                path = Path(directory)
                generate(path, switches)
                variants = dataset_variants(switches)
                manifest = json.loads((path / "manifest.json").read_text())
                self.assertEqual(Counter(item["label"] for item in manifest),
                                 dict.fromkeys(LABELS, variants))
                self.assertEqual(len(list((path / "logs").glob("*.json"))), variants * len(LABELS))
                for item in manifest:
                    snapshot = json.loads((path / item["file"]).read_text())
                    self.assertEqual(len(snapshot["switches"]), switches)
                    self.assertEqual(len(snapshot["topology"]), switches + 1)
                    self.assertEqual(snapshot["topology"][0], "source->s1eth1")
                    self.assertEqual(snapshot["topology"][-1], f"s{switches}eth2->sink")
                    self.assertEqual(len(snapshot["traffic_intent"][0]["expected_path"]), switches)
                for label in LABELS[1:]:
                    located = {item["switch"] for item in manifest if item["label"] == label}
                    self.assertEqual(located, {f"s{n}" for n in range(1, switches + 1)})

    def test_invalid_switch_and_variant_counts(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory)
            for switches in (0, -1):
                with self.assertRaises(ValueError):
                    generate(path / f"bad{switches}", switches)
                with self.assertRaises(ValueError):
                    make_snapshot("no_error", 0, switches)
            for variants in (0, -2):
                with self.assertRaises(ValueError):
                    generate(path / f"bad{variants}", 3, variants)
            with self.assertRaises(ValueError):
                make_snapshot("no_error", -1)

    def test_variant_count_controls_dataset_size_and_fault_reach(self):
        for switches, variants in ((8, 5), (3, 2), (3, 1)):
            with self.subTest(switches=switches, variants=variants), \
                    tempfile.TemporaryDirectory(dir=".") as directory:
                path = Path(directory)
                generate(path, switches, variants)
                manifest = json.loads((path / "manifest.json").read_text())
                self.assertEqual(Counter(item["label"] for item in manifest),
                                 dict.fromkeys(LABELS, variants))
                self.assertEqual(len(list((path / "logs").glob("*.json"))), variants * len(LABELS))
                for item in manifest:
                    snapshot = json.loads((path / item["file"]).read_text())
                    self.assertEqual(len(snapshot["switches"]), switches)
                expected_reach = {f"s{n}" for n in range(1, min(variants, switches) + 1)}
                for label in LABELS[1:]:
                    located = {item["switch"] for item in manifest if item["label"] == label}
                    self.assertEqual(located, expected_reach)

    def test_all_snapshots_conserve_traffic_and_have_exactly_one_fault(self):
        for switches in (1, 3, 6):
            for label in LABELS:
                for variant in range(dataset_variants(switches)):
                    with self.subTest(switches=switches, label=label, variant=variant):
                        snapshot, truth = make_snapshot(label, variant, switches)
                        previous = snapshot["traffic_intent"][0]["source_offered_mbps"]
                        faults = []
                        for switch in snapshot["switches"]:
                            ingress, egress = switch["interfaces"]
                            self.assertEqual(ingress["rx_mbps"], previous)
                            self.assertLessEqual(egress["tx_mbps"], egress["capacity_mbps"])
                            self.assertLessEqual(egress["tx_mbps"], egress["offered_tx_mbps"])
                            if not switch["forwarding_rules"]:
                                faults.append("invalid_forwarding_rule")
                                self.assertEqual(switch["unmatched_ingress_mbps"], previous)
                            if egress["oper_state"] == "down":
                                faults.append("interface_down")
                                self.assertEqual(egress["tx_mbps"], 0)
                            if egress["offered_tx_mbps"] > egress["capacity_mbps"]:
                                faults.append("capacity_issue")
                            previous = egress["tx_mbps"]
                        self.assertEqual(snapshot["sink_received_mbps"], previous)
                        self.assertEqual(faults, [] if label == "no_error" else [truth["label"]])


class RoutingTests(unittest.TestCase):
    def test_case1_single_s2_call(self):
        row = run_case(1, {}, FakeModel("s1"), FakeModel("s2", diagnosed()))
        self.assertEqual([(c["role"], c["stage"]) for c in row["calls"]], [("s2", "diagnose")])

    def test_case2_two_s1_calls(self):
        row = run_case(2, {}, FakeModel("s1", detected(), diagnosed()), FakeModel("s2"))
        self.assertEqual([c["stage"] for c in row["calls"]], ["detect", "diagnose"])
        self.assertEqual(row["s2_calls"], 0)

    def test_case3_context_transfer(self):
        row = run_case(3, {}, FakeModel("s1", detected()), FakeModel("s2", diagnosed()))
        self.assertEqual(row["calls"][1]["context"], {"detection": detected()})
        self.assertEqual(row["s2_calls"], 1)

    def test_healthy_decision_stops_cases_2_3_4(self):
        for case in (2, 3, 4):
            row = run_case(case, {}, FakeModel("s1", detected(False, .9)), FakeModel("s2"), .8)
            self.assertEqual(row["prediction"], "no_error")
            self.assertEqual(len(row["calls"]), 1)

    def test_uncertain_negatives_escalate_only_in_case4(self):
        for case in (2, 3, 4):
            for confidence in (.6, .8, .9):
                row = run_case(case, {}, FakeModel("s1", detected(False, confidence)),
                               FakeModel("s2", diagnosed()), .8)
                escalated = case == 4 and confidence < .8
                self.assertEqual(row["prediction"], "capacity_issue" if escalated else "no_error")
                self.assertEqual(row["s2_calls"], int(escalated))

    def test_case5_single_s1_classification(self):
        row = run_case(5, {}, FakeModel("s1", diagnosed()), FakeModel("s2"))
        self.assertEqual(row["prediction"], "capacity_issue")
        self.assertEqual([(c["role"], c["stage"]) for c in row["calls"]], [("s1", "diagnose")])

    def test_case4_threshold_boundary_and_fallback(self):
        for confidence, expected in ((.49, 1), (.5, 0), (.51, 0)):
            row = run_case(4, {}, FakeModel("s1", detected(), diagnosed(confidence=confidence)),
                           FakeModel("s2", diagnosed("interface_down")), .5)
            self.assertEqual(row["s2_calls"], expected)
            self.assertEqual(row["prediction"], "interface_down" if expected else "capacity_issue")

    def test_case2_totals_tokens_across_calls(self):
        s1 = FakeModel("s1", detected(), diagnosed(), tokens={"input": 10, "output": 2})
        row = run_case(2, {}, s1, FakeModel("s2"), .5)
        self.assertEqual(row["input_tokens"], 20)
        self.assertEqual(row["output_tokens"], 4)

    def test_summary_token_metrics(self):
        rows = [
            {"case": 1, "truth": "no_error", "prediction": "no_error", "error": None,
             "latency_seconds": 1.0, "s2_calls": 1, "input_tokens": 10, "output_tokens": 5},
            {"case": 1, "truth": "no_error", "prediction": "no_error", "error": None,
             "latency_seconds": 2.0, "s2_calls": 1, "input_tokens": 30, "output_tokens": 15},
            {"case": 1, "truth": "no_error", "prediction": None, "error": "ValueError: x",
             "latency_seconds": 3.0, "s2_calls": 0, "input_tokens": None, "output_tokens": None},
        ]
        summary = summarize(rows)["1"]
        self.assertEqual(summary["input_tokens"],
                         {"total": 40, "mean": 20.0, "median": 20.0, "p95": 30})
        self.assertEqual(summary["output_tokens"],
                         {"total": 20, "mean": 10.0, "median": 10.0, "p95": 15})
        empty = summarize([{"case": 2, "truth": "no_error", "prediction": "no_error",
                            "error": None, "latency_seconds": 1.0, "s2_calls": 0}])["2"]
        self.assertEqual(empty["input_tokens"],
                         {"total": 0, "mean": None, "median": None, "p95": None})

    def test_threshold_required(self):
        for threshold in (None, -.1, 1.1, float("nan")):
            with self.assertRaises(ValueError):
                run_case(4, {}, None, None, threshold)

    def test_failure_is_not_a_diagnosis(self):
        row = run_case(1, {}, FakeModel("s1"), FakeModel("s2", ValueError("bad JSON")))
        row["truth"] = "no_error"
        summary = summarize([row])["1"]
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["accuracy"], 0)
        self.assertIsNone(summary["accuracy_completed"])
        self.assertEqual(summary["s2_calls"], 1)


class ResponseTests(unittest.TestCase):
    def test_explicit_ollama_context(self):
        client = SystemTwoClient("http://example.test", "model", num_ctx=32768)
        _, body = client._request("diagnose", {}, None)
        self.assertEqual(body["options"]["num_ctx"], 32768)

    def test_token_counts_per_backend(self):
        self.assertIsNone(token_counts("ollama", {}))
        self.assertIsNone(token_counts("ollama", {"prompt_eval_count": "x", "eval_count": 1}))
        self.assertIsNone(token_counts("ollama", {"prompt_eval_count": -1, "eval_count": 1}))
        self.assertIsNone(token_counts("llamacpp", {}))
        self.assertEqual(token_counts("ollama", {"prompt_eval_count": 922, "eval_count": 2680}),
                         {"input": 922, "output": 2680})
        self.assertEqual(token_counts("llamacpp", {"usage": {"input_tokens": 850, "output_tokens": 0}}),
                         {"input": 850, "output": 0})

    def test_decision_only_server_uses_systemone_for_both_stages(self):
        class StubTransport:
            def post_json(self, url, payload, *, headers, timeout_seconds, max_response_bytes):
                if url != "http://example.test/v1/systemone":
                    raise RuntimeError(
                        "This model is a decision model without text generation, use /v1/systemone"
                    )
                self_test.assertNotIn("messages", payload)
                self_test.assertNotIn("format", payload)
                self_test.assertNotIn("options", payload)
                self_test.assertEqual(payload["state"], {"telemetry": {"switches": []}, "previous_stage": None})
                question = payload["questions"]["decision"]
                for text in ("JSON", "evidence", "Return only", "confidence"):
                    self_test.assertNotIn(text, question["instructions"])
                if question["type"] == "noul":
                    answer = {"type": "noul", "noul": .2}
                else:
                    self_test.assertEqual(set(question["criteria"]), set(LABELS))
                    answer = {"type": "choice", "choice": "capacity_issue", "confidence": .6,
                              "probabilities": {"no_error": .05, "invalid_forwarding_rule": .1,
                                                "capacity_issue": .7, "interface_down": .15}}
                return {"model": "h2oai/x", "answers": {"decision": answer},
                        "usage": {"input_tokens": 7, "output_tokens": 3}}

        self_test = self
        client = SystemOneClient("http://example.test/v1", "h2o-lightning-4b", transport=StubTransport())
        records = []
        detection = client.call("detect", {"switches": []}, None, records)
        self.assertFalse(detection["has_problem"])
        self.assertAlmostEqual(detection["confidence"], .8)
        self.assertEqual(detection["tokens"], {"input": 7, "output": 3})
        diagnosis = client.call("diagnose", {"switches": []}, None, records)
        self.assertEqual(diagnosis["label"], "capacity_issue")
        self.assertEqual(diagnosis["confidence"], .6)
        self.assertEqual(diagnosis["evidence"], [])
        self.assertEqual(diagnosis["tokens"], {"input": 7, "output": 3})
        self.assertEqual(records[-1]["raw_response"]["answers"]["decision"]["probabilities"]["capacity_issue"], .7)

    def test_detection_criteria_compare_offered_load_to_capacity(self):
        seen = {}

        class StubTransport:
            def post_json(self, url, payload, *, headers, timeout_seconds, max_response_bytes):
                question = payload["questions"]["decision"]
                seen[question["type"]] = question
                answer = ({"type": "noul", "noul": .2} if question["type"] == "noul"
                          else {"type": "choice", "choice": "no_error", "confidence": .9})
                return {"answers": {"decision": answer}}

        client = SystemOneClient("http://example.test/v1", "h2o-lightning-4b", transport=StubTransport())
        client.call("detect", {"switches": []}, None, [])
        client.call("diagnose", {"switches": []}, None, [])

        for criterion in ("true", "false"):
            self.assertIn("offered_tx_mbps", seen["noul"]["criteria"][criterion])
            self.assertIn("capacity_mbps", seen["noul"]["criteria"][criterion])
            self.assertIn("sink_received_mbps", seen["noul"]["criteria"][criterion])
            self.assertIn("source_offered_mbps", seen["noul"]["criteria"][criterion])
        self.assertIn("offered_tx_mbps greater than capacity_mbps",
                      seen["choice"]["criteria"]["capacity_issue"])

    def test_invalid_responses(self):
        for value in (None, [], {}, diagnosed(confidence=True), diagnosed(confidence=float("nan")),
                      diagnosed(confidence=2), diagnosed("unknown"), {**diagnosed(), "evidence": "oops"}):
            with self.assertRaises(ValueError):
                validate_response(value, "diagnose")
        with self.assertRaises(ValueError):
            validate_response({**detected(), "has_problem": "false"}, "detect")

    def test_decision_probability_validation(self):
        for probability in (True, "0.9", -.1, 1.1, float("nan")):
            with self.assertRaises(ValueError):
                parse_decision({"answers": {"decision": {"noul": probability}}}, "detect")
        for probability, expected in ((0, False), (.5, True), (1, True)):
            result = parse_decision({"answers": {"decision": {"noul": probability}}}, "detect")
            self.assertEqual(result["has_problem"], expected)

    def test_think_switch_reaches_ollama_payload(self):
        payload = {"message": {"content": json.dumps(diagnosed())}}
        seen = []

        class StubTransport:
            def post_json(self, url, body, *, headers, timeout_seconds, max_response_bytes):
                seen.append(body)
                return payload

        client = SystemTwoClient("http://example.test", "test", think=True, transport=StubTransport())
        client.call("diagnose", {"switches": []}, None, [])
        self.assertTrue(seen[-1]["think"])
        client = SystemTwoClient("http://example.test", "test", transport=StubTransport())
        client.call("diagnose", {"switches": []}, None, [])
        self.assertFalse(seen[-1]["think"])

    def test_transports_and_request_label_isolation(self):
        for backend in ("ollama",):
            payload = {"message": {"content": json.dumps(diagnosed())},
                       "prompt_eval_count": 100, "eval_count": 5}
            seen = []

            class StubTransport:
                def post_json(self, url, body, *, headers, timeout_seconds, max_response_bytes):
                    seen.append(body)
                    return payload

            records = []
            client = SystemTwoClient("http://example.test", "test", transport=StubTransport())
            self.assertEqual(client.call("diagnose", {"switches": []}, None, records),
                              {"label": "capacity_issue", "evidence": [],
                               "tokens": {"input": 100, "output": 5}})
            body = seen[0]
            self.assertFalse(body["think"])
            context = json.loads(body["messages"][1]["content"])
            self.assertEqual(context, {"telemetry": {"switches": []}, "previous_stage": None})
            self.assertGreaterEqual(records[0]["latency_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
