import json
import tempfile
import unittest
from pathlib import Path

from noms27.challenging import make_challenging_snapshot
from noms27.data import DEMANDS
from noms27.experiment import run_case
from noms27.validation import confidence_diagnostics, generate_splits, select_threshold
from test_experiment import FakeModel, diagnosed


class ValidationTests(unittest.TestCase):
    def test_split_loads_and_snapshots_are_disjoint(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            root = Path(directory)
            generate_splits(root, 2718, 12)
            loads, snapshots = [], []
            for split in ("validation", "heldout"):
                manifest = json.loads((root / split / "manifest.json").read_text())
                self.assertEqual(len(manifest), 48)
                loads.append({row["demand_mbps"] for row in manifest})
                self.assertFalse(loads[-1] & set(DEMANDS))
                snapshots.append({(root / split / row["file"]).read_text() for row in manifest})
                self.assertEqual(len(snapshots[-1]), 48)
                for row in manifest:
                    snapshot = json.loads((root / split / row["file"]).read_text())
                    for key in ("label", "mechanism", "scenario", "difficulty"):
                        self.assertNotIn(key, snapshot)
                    losses = [sum(w["source_offered_mbps"].values()) -
                              sum(w["sink_received_mbps"].values()) for w in snapshot["telemetry_windows"]]
                    self.assertEqual(any(losses), row["label"] != "no_error")
            self.assertFalse(loads[0] & loads[1])
            self.assertFalse(snapshots[0] & snapshots[1])

    def test_case6_strict_boundary_and_independent_fallback(self):
        for confidence in (.69, .7, .71):
            row = run_case(6, {}, FakeModel("s1", diagnosed("no_error", confidence)),
                           FakeModel("s2", diagnosed("interface_down")), .7)
            escalated = confidence < .7
            self.assertIsNone(row["error"])
            self.assertEqual(row["prediction"], "interface_down" if escalated else "no_error")
            self.assertEqual(row["s2_calls"], int(escalated))
            self.assertTrue(all(call["context"] is None for call in row["calls"]))
        with self.assertRaises(ValueError):
            run_case(6, {}, None, None)

    def test_threshold_selection_and_error_ranking(self):
        rows = []
        for index, (confidence, correct) in enumerate(((.9, True), (.6, False), (.8, True))):
            for case in (1, 5):
                prediction = "capacity_issue" if case == 1 or correct else "no_error"
                rows.append({"case": case, "sample_id": str(index), "repeat": 1,
                             "truth": "capacity_issue", "prediction": prediction,
                             "error": None, "answer": {"confidence": confidence},
                             "s2_calls": int(case == 1), "latency_seconds": 2 if case == 1 else .5})
        selection = select_threshold(rows)
        self.assertGreater(selection["chosen"]["threshold"], .6)
        self.assertLessEqual(selection["chosen"]["threshold"], .8)
        self.assertEqual(selection["chosen"]["accuracy"], 1)
        self.assertEqual(selection["chosen"]["s2_calls"], 1)
        self.assertEqual(confidence_diagnostics(rows)["error_ranking_auc"], 1)
        rows[0]["error"] = "timeout"
        with self.assertRaises(ValueError):
            select_threshold(rows)

    def test_demand_validation(self):
        for demand in (0, -10, 21, 10.0, True):
            with self.assertRaises(ValueError):
                make_challenging_snapshot("no_error", 0, 3, medium=True, demand_mbps=demand)
