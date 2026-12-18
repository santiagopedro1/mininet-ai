import unittest

from noms27.plots import aggregate


def call(role, stage, parsed, latency=1., tokens=None, error=None):
    return {"role": role, "stage": stage, "parsed": parsed,
            "latency_seconds": latency, "tokens": tokens, "error": error}


def trial(case, truth, prediction, calls, error=None):
    return {"case": case, "truth": truth, "prediction": prediction,
            "calls": calls, "error": error,
            "latency_seconds": sum(c["latency_seconds"] for c in calls) + .1}


class PlotMetricsTests(unittest.TestCase):
    def test_stage_denominators_and_skipped_diagnoses(self):
        rows = [
            trial(2, "capacity_issue", "no_error", [
                call("s1", "detect", {"has_problem": False})]),
            trial(2, "capacity_issue", "capacity_issue", [
                call("s1", "detect", {"has_problem": True}),
                call("s1", "diagnose", {"label": "capacity_issue"})]),
        ]
        m = aggregate(rows)[0]
        self.assertEqual(m["accuracy"], .5)
        self.assertEqual(m["detection_accuracy"], .5)
        self.assertEqual(m["diagnosis_accuracy"], 1.)
        self.assertEqual(m["diagnosis_trials"], 1)
        self.assertEqual(m["components"]["s1_diagnose"]["latency_seconds"], .5)
        self.assertAlmostEqual(m["mean_overhead_seconds"], .1)

    def test_direct_case_does_not_invent_detection_and_counts_fallback_once(self):
        rows = [trial(6, "no_error", "no_error", [
            call("s1", "diagnose", {"label": "capacity_issue"},
                 tokens={"input": 100, "output": 0}),
            call("s2", "diagnose", {"label": "no_error"},
                 tokens={"input": 200, "output": 10}),
        ])]
        m = aggregate(rows)[0]
        self.assertIsNone(m["detection_accuracy"])
        self.assertIsNone(m["detection_false_positive_rate"])
        self.assertIsNone(m["detection_false_negative_rate"])
        self.assertEqual(m["diagnosis_accuracy"], 1)
        self.assertEqual(m["diagnosis_trials"], 1)
        self.assertEqual(m["s2_calls"], 1)
        self.assertEqual(m["s2_trials"], 1)
        self.assertEqual(m["components"]["s1_diagnose"]["output"], 0)
        self.assertEqual(m["components"]["s2_diagnose"]["input"], 200)

    def test_failures_are_in_denominator_and_missing_tokens_are_not_zero(self):
        rows = [
            trial(1, "no_error", "no_error", [
                call("s2", "diagnose", {"label": "no_error"},
                     tokens={"input": 100, "output": 10})]),
            trial(1, "no_error", None, [
                call("s2", "diagnose", None, error="timeout")], error="timeout"),
        ]
        m = aggregate(rows)[0]
        self.assertEqual(m["accuracy"], .5)
        self.assertEqual(m["diagnosis_accuracy"], .5)
        self.assertEqual(m["errors"], 1)
        self.assertEqual(m["s2_calls"], 2)
        self.assertIsNone(m["components"]["s2_diagnose"]["input"])
        self.assertEqual(m["components"]["s2_diagnose"]["input_reported_calls"], 1)
        self.assertEqual(m["components"]["s1_detect"]["input"], 0)

    def test_detection_errors_use_class_denominators_and_pre_fallback_decision(self):
        rows = [
            trial(4, "no_error", "no_error", [
                call("s1", "detect", {"has_problem": True}),
                call("s2", "diagnose", {"label": "no_error"})]),
            trial(4, "no_error", "no_error", [
                call("s1", "detect", {"has_problem": False})]),
            trial(4, "capacity_issue", "capacity_issue", [
                call("s1", "detect", {"has_problem": False}),
                call("s2", "diagnose", {"label": "capacity_issue"})]),
            trial(4, "capacity_issue", None, [
                call("s1", "detect", None, error="timeout")], error="timeout"),
            trial(4, "capacity_issue", None, [
                call("s1", "detect", {"has_problem": "false"})], error="invalid"),
        ]
        m = aggregate(rows)[0]
        self.assertEqual(m["detection_false_positives"], 1)
        self.assertEqual(m["detection_false_negatives"], 1)
        self.assertEqual(m["detection_healthy_trials"], 2)
        self.assertEqual(m["detection_faulty_trials"], 3)
        self.assertEqual(m["detection_false_positive_rate"], .5)
        self.assertAlmostEqual(m["detection_false_negative_rate"], 1 / 3)
        self.assertEqual(m["detection_failures"], 2)
        self.assertEqual(m["detection_correct"], 1)
        self.assertEqual(m["detection_trials"], 5)


if __name__ == "__main__":
    unittest.main()
