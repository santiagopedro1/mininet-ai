import json
import tempfile
import unittest
from pathlib import Path

from noms27.data import LABELS, generate, make_snapshot
from noms27.topology import random_graph


class RandomTopologyTests(unittest.TestCase):
    def test_graph_is_connected_unique_and_reproducible(self):
        for count in (1, 2, 20):
            for probability in (0, .12, 1):
                edges = random_graph(count, 27, probability)
                self.assertEqual(edges, random_graph(count, 27, probability))
                self.assertEqual(len(edges), len(set(edges)))
                self.assertTrue(all(a < b for a, b in edges))
                reached = {1}
                while True:
                    expanded = reached | {b for a, b in edges if a in reached}
                    expanded |= {a for a, b in edges if b in reached}
                    if expanded == reached:
                        break
                    reached = expanded
                self.assertEqual(reached, set(range(1, count + 1)))
                if probability == 0:
                    self.assertEqual(len(edges), count - 1)
                if probability == 1:
                    self.assertEqual(len(edges), count * (count - 1) // 2)
        self.assertNotEqual(random_graph(20, 27, .12), random_graph(20, 28, .12))

    def test_routes_links_conservation_and_fault_coverage(self):
        for count in (1, 20):
            locations = {label: set() for label in LABELS[1:]}
            for variant in range(count):
                class_topologies = []
                for label in LABELS:
                    snapshot, truth = make_snapshot(label, variant, count, "challenging", "random")
                    self.assertEqual(len(snapshot["switches"]), count)
                    class_topologies.append(snapshot["topology"])
                    if label != "no_error":
                        locations[label].add(truth["switch"])
                    path = snapshot["traffic_intent"][0]["expected_path"]
                    nodes = [hop.split("eth")[0] for hop in path]
                    self.assertEqual(len(nodes), len(set(nodes)))
                    if label != "no_error":
                        self.assertIn(truth["switch"], nodes)
                    links = set()
                    for link in snapshot["topology"]:
                        if "<->" in link:
                            a, b = link.split("<->")
                            links.update(((a, b), (b, a)))
                    for previous, following in zip(path, path[1:]):
                        self.assertIn((previous.split("->")[1], following.split("->")[0]), links)
                    for window in snapshot["telemetry_windows"]:
                        ports = {p["name"]: p for s in window["switches"] for p in s["interfaces"]}
                        for a, b in links:
                            self.assertEqual(ports[a]["tx_mbps"], ports[b]["rx_mbps"])
                        source_port = path[0].split("->")[0]
                        sink_port = path[-1].split("->")[1]
                        self.assertEqual(ports[source_port]["rx_mbps"], sum(window["source_offered_mbps"].values()))
                        self.assertEqual(ports[sink_port]["tx_mbps"], sum(window["sink_received_mbps"].values()))
                        total_drops = 0
                        collector_rx = 0
                        for switch in window["switches"]:
                            total_drops += sum(f["dropped_mbps"] for f in switch["flows"])
                            collector_rx += ports[f"{switch['name']}eth3"]["tx_mbps"]
                            for flow in switch["flows"]:
                                self.assertEqual(flow["rx_mbps"], flow["forwarded_mbps"] + flow["dropped_mbps"])
                        loss = sum(window["source_offered_mbps"].values()) - sum(window["sink_received_mbps"].values())
                        self.assertEqual(loss, total_drops + collector_rx)
                        if label == "no_error":
                            self.assertEqual(loss, 0)
                    if label != "no_error":
                        self.assertTrue(any(w["source_offered_mbps"] != w["sink_received_mbps"]
                                            for w in snapshot["telemetry_windows"]))
                self.assertTrue(all(t == class_topologies[0] for t in class_topologies))
            for located in locations.values():
                self.assertEqual(located, {f"s{i}" for i in range(1, count + 1)})

    def test_generation_and_invalid_options(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory)
            generate(path, 20, 1, "challenging", "random", 42, .2)
            self.assertEqual(len(json.loads((path / "manifest.json").read_text())), 4)
            with self.assertRaises(FileExistsError):
                generate(path, 20, 1, "challenging", "random", 42, .2)
        for options in ({"topology": "unknown"}, {"topology": "random"},
                        {"link_probability": -1}, {"link_probability": float("nan")},
                        {"link_probability": 1.1}):
            with self.assertRaises(ValueError):
                make_snapshot("no_error", 0, **options)
        a, _ = make_snapshot("capacity_issue", 2, 20, "challenging", "random", 42)
        b, _ = make_snapshot("capacity_issue", 2, 20, "challenging", "random", 42)
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
