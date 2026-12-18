"""Seeded connected random graphs and routed challenging telemetry."""

import random
import re

from noms27.challenging import make_challenging_snapshot


def _remap(value, mapping: dict[str, str]):
    """Copy telemetry while substituting complete switch/port/rule tokens once."""
    if isinstance(value, dict):
        return {key: _remap(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_remap(item, mapping) for item in value]
    if isinstance(value, str):
        return re.sub(r"s\d+(?:eth\d+|-r\d+)?", lambda m: mapping.get(m[0], m[0]), value)
    return value


def random_graph(switches: int, seed: int, link_probability: float) -> list[tuple[int, int]]:
    """A random spanning tree plus independently sampled non-tree edges."""
    rng = random.Random(seed)
    order = list(range(1, switches + 1))
    rng.shuffle(order)
    edges = {tuple(sorted((node, rng.choice(order[:index]))))
             for index, node in enumerate(order) if index}
    for left in range(1, switches + 1):
        for right in range(left + 1, switches + 1):
            if (left, right) not in edges and rng.random() < link_probability:
                edges.add((left, right))
    return sorted(edges)


def _route(neighbors: dict[int, list[int]], target: int, rng: random.Random) -> list[int]:
    """Grow a loop-free route around the target, without forcing a full-network tour."""
    route = [target]
    while True:
        options = [(side, node) for side in (0, -1) for node in neighbors[route[side]]
                   if node not in route]
        if not options:
            return route
        side, node = rng.choice(options)
        if side == 0:
            route.insert(0, node)
        else:
            route.append(node)


def make_random_snapshot(kind: str, variant: int, switches: int, seed: int,
                         link_probability: float) -> tuple[dict, dict]:
    edges = random_graph(switches, seed, link_probability)
    neighbors = {node: [] for node in range(1, switches + 1)}
    for left, right in edges:
        neighbors[left].append(right)
        neighbors[right].append(left)
    ports = {(node, peer): f"s{node}eth{index + 5}"
             for node in neighbors for index, peer in enumerate(sorted(neighbors[node]))}
    target = variant % switches + 1
    route = _route(neighbors, target, random.Random(f"{seed}:{variant}"))
    snapshot, truth = make_challenging_snapshot(kind, variant, len(route), route.index(target) + 1)

    # Map the chain simulator's logical ports onto the graph's actual neighbor ports.
    mapping = {}
    for index, node in enumerate(route):
        logical = f"s{index + 1}"
        mapping[logical] = f"s{node}"
        mapping[f"{logical}eth1"] = ports[node, route[index - 1]] if index else f"s{node}eth1"
        mapping[f"{logical}eth2"] = (ports[node, route[index + 1]]
                                     if index + 1 < len(route) else f"s{node}eth2")
        for port in (3, 4):
            mapping[f"{logical}eth{port}"] = f"s{node}eth{port}"
        for rule in range(1, 6):
            mapping[f"{logical}-r{rule}"] = f"s{node}-r{rule}"

    snapshot, truth = _remap(snapshot, mapping), _remap(truth, mapping)
    snapshot["topology"] = [f"source->s{route[0]}eth1",
                            *(f"{ports[a, b]}<->{ports[b, a]}" for a, b in edges),
                            f"s{route[-1]}eth2->sink",
                            *(f"s{i}eth3->collector" for i in neighbors)]
    snapshot["measurement"] += (
        " Inter-switch <-> links are bidirectional physical links; expected_path specifies "
        "the configured route, not necessarily a shortest path. No automatic rerouting occurs. "
        "Unused links carry zero traffic. Interface oper_state describes local forwarding availability."
    )
    snapshot["topology_config"] = {"type": "random", "seed": seed,
                                   "extra_link_probability": link_probability}
    # Include all off-path switches and every unused physical port with zero traffic.
    idle, _ = make_challenging_snapshot("no_error", variant, 1)

    def zero_rates(value):
        if isinstance(value, dict):
            return {key: (0 if key.endswith("_mbps") and key not in
                          ("capacity_mbps", "service_limit_mbps") and isinstance(item, int)
                          else zero_rates(item)) for key, item in value.items()}
        if isinstance(value, list):
            return [zero_rates(item) for item in value]
        return value

    for node in neighbors:
        name = f"s{node}"
        if node not in route:
            # Reuse a healthy idle switch, renaming its local rule IDs and interfaces.
            idle_mapping = {"s1": name, **{f"s1eth{i}": f"{name}eth{i}" for i in range(1, 5)},
                            **{f"s1-r{i}": f"{name}-r{i}" for i in range(1, 5)}}
            inventory = _remap(idle["switches"][0], idle_mapping)
            snapshot["switches"].append(inventory)
            for window, idle_window in zip(snapshot["telemetry_windows"], idle["telemetry_windows"]):
                observation = zero_rates(_remap(idle_window["switches"][0], idle_mapping))
                for flow in observation["flows"]:
                    flow["readable"] = f"{name}eth1->{name}eth2: 0 Mbps (received 0 Mbps)"
                window["switches"].append(observation)
        for window in snapshot["telemetry_windows"]:
            observation = next(item for item in window["switches"] if item["name"] == name)
            existing = {port["name"] for port in observation["interfaces"]}
            for peer in sorted(neighbors[node]):
                port_name = ports[node, peer]
                if port_name not in existing:
                    observation["interfaces"].append({
                        "name": port_name, "rx_mbps": 0, "tx_mbps": 0,
                        "offered_tx_mbps": 0, "oper_state": "up", "admin_state": "up",
                        "capacity_mbps": idle["switches"][0]["egress_capacity_mbps"],
                    })
            observation["interfaces"].sort(key=lambda item: int(item["name"].split("eth")[1]))
    snapshot["switches"].sort(key=lambda item: int(item["name"][1:]))
    for window in snapshot["telemetry_windows"]:
        window["switches"].sort(key=lambda item: int(item["name"][1:]))
    return snapshot, truth
