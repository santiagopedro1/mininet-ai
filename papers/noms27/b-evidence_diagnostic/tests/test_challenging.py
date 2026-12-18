import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from noms27.data import LABELS, generate, make_snapshot


class ChallengingDatasetTests(unittest.TestCase):
    def test_balanced_deterministic_and_label_isolated(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory)
            generate(path, variants=9, difficulty="challenging")
            manifest = json.loads((path / "manifest.json").read_text())
            self.assertEqual(Counter(row["label"] for row in manifest), dict.fromkeys(LABELS, 9))
            for index, row in enumerate(manifest):
                actual = json.loads((path / row["file"]).read_text())
                expected, truth = make_snapshot(row["label"], index // 4, difficulty="challenging")
                self.assertEqual(actual, expected)
                self.assertEqual(row["mechanism"], truth["mechanism"])
                for key in ("label", "mechanism", "difficulty"):
                    self.assertNotIn(key, actual)
            with self.assertRaises(FileExistsError):
                generate(path, difficulty="challenging")

    def test_medium_causal_invariants(self):
        self.test_causal_invariants_and_independently_recoverable_root("medium")

    def test_medium_is_compact_and_isolates_reasoning_challenges(self):
        for label in LABELS:
            snapshot, _ = make_snapshot(label, 0, difficulty="medium")
            self.assertEqual(len(snapshot["traffic_intent"]), 2)
            self.assertEqual(len(snapshot["telemetry_windows"]), 2)
            self.assertNotIn('"readable"', json.dumps(snapshot))
            hard, _ = make_snapshot(label, 0, difficulty="challenging")
            self.assertLess(len(json.dumps(snapshot)), len(json.dumps(hard)) / 2)
            first, last = snapshot["telemetry_windows"]
            if label in ("no_error", "interface_down", "capacity_issue"):
                self.assertEqual(last["source_offered_mbps"], last["sink_received_mbps"])
            if label == "capacity_issue":
                queue = first["switches"][0]["queues"][0]
                self.assertTrue(all(rate <= queue["service_limit_mbps"]
                                    for rate in first["source_offered_mbps"].values()))
                self.assertGreater(queue["offered_mbps"], queue["service_limit_mbps"])
            if label == "invalid_forwarding_rule":
                rules = snapshot["switches"][0]["forwarding_rules"]
                matches = [rule for rule in rules if rule["match"]["flow_id"] == "flow2"]
                self.assertTrue(any(rule["action"] == "forward" for rule in matches))
                self.assertEqual(max(matches, key=lambda rule: rule["priority"])["action"], "drop")

    def test_causal_invariants_and_independently_recoverable_root(self, difficulty="challenging"):
        for count in (1, 3, 8):
            for label in LABELS:
                for variant in range(12):
                    with self.subTest(switches=count, label=label, variant=variant):
                        snapshot, truth = make_snapshot(label, variant, count, difficulty)
                        roots = set()
                        losses = []
                        for window in snapshot["telemetry_windows"]:
                            incoming = window["source_offered_mbps"]
                            for inventory, observed in zip(snapshot["switches"], window["switches"]):
                                name = inventory["name"]
                                ports = {p["name"]: p for p in observed["interfaces"]}
                                egress = ports[f"{name}eth2"]
                                self.assertEqual(ports[f"{name}eth1"]["rx_mbps"], sum(incoming.values()))
                                next_incoming = {}
                                unmatched = 0
                                for flow in observed["flows"]:
                                    fid = flow["flow_id"]
                                    self.assertEqual(flow["rx_mbps"], incoming[fid])
                                    self.assertEqual(flow["rx_mbps"],
                                                     flow["forwarded_mbps"] + flow["dropped_mbps"])
                                    matches = [r for r in inventory["forwarding_rules"]
                                               if r["match"]["flow_id"] == fid]
                                    winner = max(matches, key=lambda r: r["priority"]) if matches else None
                                    self.assertEqual(flow["selected_rule_id"], winner["id"] if winner else None)
                                    if winner is None:
                                        unmatched += incoming[fid]
                                    if incoming[fid] and (winner is None or
                                            winner.get("egress") != f"{name}eth2"):
                                        roots.add(("invalid_forwarding_rule", name))
                                    next_incoming[fid] = (flow["forwarded_mbps"]
                                                         if flow["egress"] == f"{name}eth2" else 0)
                                self.assertEqual(observed["unmatched_ingress_mbps"], unmatched)
                                self.assertEqual(egress["tx_mbps"], sum(next_incoming.values()))
                                self.assertEqual(sum(p["tx_mbps"] for p in ports.values()),
                                                 sum(f["forwarded_mbps"] for f in observed["flows"]))
                                self.assertLessEqual(egress["tx_mbps"], egress["capacity_mbps"])
                                if egress["oper_state"] == "down" and sum(incoming.values()):
                                    self.assertEqual(egress["tx_mbps"], 0)
                                    roots.add(("interface_down", name))
                                if egress["offered_tx_mbps"] > egress["capacity_mbps"]:
                                    roots.add(("capacity_issue", name))
                                for queue in observed["queues"]:
                                    self.assertEqual(queue["offered_mbps"],
                                                     queue["tx_mbps"] + queue["dropped_mbps"])
                                    self.assertLessEqual(queue["tx_mbps"], queue["service_limit_mbps"])
                                    if queue["offered_mbps"] > queue["service_limit_mbps"]:
                                        roots.add(("capacity_issue", name))
                                incoming = next_incoming
                            self.assertEqual(window["sink_received_mbps"], incoming)
                            losses.append(sum(window["source_offered_mbps"].values()) - sum(incoming.values()))
                        self.assertEqual(roots, set() if label == "no_error" else {(label, truth["switch"])})
                        self.assertEqual(any(losses), label != "no_error")

    def test_decoys_exist_in_every_class(self):
        for label in LABELS:
            snapshot, _ = make_snapshot(label, 1, difficulty="challenging")
            for inventory in snapshot["switches"]:
                self.assertTrue(any(r["action"] == "drop" and r["priority"] == 1
                                    for r in inventory["forwarding_rules"]))
            for window in snapshot["telemetry_windows"]:
                for switch in window["switches"]:
                    self.assertEqual(switch["interfaces"][-1]["oper_state"], "down")
                    self.assertEqual(switch["queues"][-1]["offered_mbps"], 0)

    def test_recovery_and_subcapacity_queue_loss(self):
        snapshot, _ = make_snapshot("interface_down", 0, difficulty="challenging")
        windows = snapshot["telemetry_windows"]
        self.assertNotEqual(windows[1]["source_offered_mbps"], windows[1]["sink_received_mbps"])
        self.assertEqual(windows[-1]["source_offered_mbps"], windows[-1]["sink_received_mbps"])
        snapshot, _ = make_snapshot("capacity_issue", 0, difficulty="challenging")
        middle = snapshot["telemetry_windows"][1]["switches"][0]
        port = middle["interfaces"][1]
        queue = middle["queues"][0]
        self.assertLess(port["offered_tx_mbps"], port["capacity_mbps"])
        self.assertGreater(queue["offered_mbps"], queue["service_limit_mbps"])
        self.assertGreater(queue["dropped_mbps"], 0)
        self.assertEqual(sum(f["dropped_mbps"] > 0 for f in middle["flows"]), 2)

    def test_bad_difficulty_does_not_create_directory(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory) / "invalid"
            with self.assertRaises(ValueError):
                generate(path, difficulty="unknown")
            self.assertFalse(path.exists())
        with self.assertRaises(ValueError):
            make_snapshot("no_error", 0, difficulty="unknown")


class MixedDifficultyTests(unittest.TestCase):
    def test_alternates_profiles_and_records_them_in_manifest(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory)
            generate(path, variants=5, difficulty="mixed")
            manifest = json.loads((path / "manifest.json").read_text())
            self.assertEqual(Counter(row["label"] for row in manifest), dict.fromkeys(LABELS, 5))
            self.assertEqual(Counter(row["difficulty"] for row in manifest),
                             {"simple": 10, "challenging": 10})
            for variant in range(5):
                for index, label in enumerate(LABELS):
                    row = manifest[variant * len(LABELS) + index]
                    actual = json.loads((path / row["file"]).read_text())
                    profile = ("simple", "challenging")[
                        (variant * len(LABELS) + index) % 2]
                    expected, _ = make_snapshot(label, variant, difficulty=profile)
                    self.assertEqual(row["difficulty"], profile)
                    self.assertEqual(actual, expected)
                    self.assertNotIn("difficulty", actual)
                    if row["difficulty"] == "challenging":
                        self.assertIn("mechanism", row)
                    else:
                        self.assertNotIn("mechanism", row)

    def test_mixed_rejects_random_topology(self):
        with self.assertRaises(ValueError):
            make_snapshot("no_error", 1, difficulty="mixed", topology="random")


if __name__ == "__main__":
    unittest.main()
