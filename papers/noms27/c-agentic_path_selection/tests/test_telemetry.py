"""Tests for OVS port-counter parsing and the utilization meter."""

from noms27_usecasec.model import direction_key
from noms27_usecasec.strategies import apply_assignment
from noms27_usecasec.telemetry import (
    LinkLoadMeter,
    PortCounters,
    counted_fields,
    diff_counters,
    inter_switch_hops,
    link_load_mbps,
    parse_dump_ports,
)
from noms27_usecasec.topology import build_fat_tree

DUMP_PORTS = """
NOF_OK!
Port 1 (e1-eth6): addr:00:00:00:00:00:01
    config:     0
    state:      LIVE
    current:    100MB
    peer:       name(h1-eth0)
    rx-packets:1000 rx-bytes:1498000 rx-errors:0 rx-dropped:0
    tx-packets:20 tx-bytes:29960 tx-errors:0 tx-dropped:0
Port 2 (e1-eth1): addr:00:00:00:00:00:02
    config:     0
    state:      LIVE
    rx-packets:0 rx-bytes:0 rx-errors:0 rx-dropped:0
    tx-packets:5000 tx-bytes:7490000 tx-errors:0 tx-dropped:0
"""

# OpenFlow 1.3 rendering: lowercase header with no colon, and counters as
# direction-qualified "pkts=" followed by a bare "bytes=" that inherits it.
# Reconstructed from ovs-ofctl 4.0's own format strings ("port %u", ": rx ",
# "tx pkts=", "bytes=", "duration=") rather than copied from a capture; the
# runner now saves telemetry-dump-ports.txt from the live fabric so this can
# be replaced with ground truth on the next smoke run.
DUMP_PORTS_OF13 = """
OFPTMPM_PORT_STATS (xid=0x2):
port 1 (e1-eth1)     duration=42.500s
 is  rx pkts=1000, bytes=1498000, drop=0, errs=0, frame=0, ovrr=0
      tx pkts=20, bytes=29960, drop=0, errs=0, coll=0
port 2 (e1-eth2)     duration=42.500s
 is  rx pkts=0, bytes=0, drop=0, errs=0
      tx pkts=5000, bytes=7490000, drop=0, errs=0
"""

# A dialect the parser has never seen: ports are named, counters are not.
DUMP_PORTS_UNKNOWN_DIALECT = """
OFPTMPM_PORT_STATS (xid=0x2):
port 1 (e1-eth1)     duration=42.500s
 is  received 1000 packets / 1498000 octets
"""

HISTOGRAM_FIELDS = """
port 1 (e1-eth1):
    tx-packets:7 tx-bytes:7000
    1_to_64_packets=999 64_to_127_packets=999 broadcast_packets=999
"""


def test_parse_dump_ports_extracts_counters():
    ports = parse_dump_ports(DUMP_PORTS)
    assert ports[1] == PortCounters(
        rx_packets=1000, rx_bytes=1498000, tx_packets=20, tx_bytes=29960
    )
    assert ports[2].tx_bytes == 7490000


def test_parse_dump_ports_handles_openflow_1_3_rendering():
    ports = parse_dump_ports(DUMP_PORTS_OF13)
    assert ports[1] == PortCounters(
        rx_packets=1000, rx_bytes=1498000, tx_packets=20, tx_bytes=29960
    )
    assert ports[2].tx_bytes == 7490000
    assert ports[2].rx_bytes == 0


def test_parse_dump_ports_ignores_histogram_and_error_fields():
    ports = parse_dump_ports(HISTOGRAM_FIELDS)
    assert ports[1].tx_bytes == 7000
    assert ports[1].tx_packets == 7
    assert ports[1].rx_bytes == 0


def test_parse_dump_ports_on_an_unrecognized_dialect_is_empty():
    """Silence, never zeros: an idle link and a blind parser must differ."""
    assert parse_dump_ports(DUMP_PORTS_UNKNOWN_DIALECT) == {}
    assert counted_fields(DUMP_PORTS_UNKNOWN_DIALECT) == 0
    assert parse_dump_ports("ovs-ofctl: e1 is not a bridge") == {}


def test_meter_health_tracks_what_it_actually_read(tmp_path):
    tree = build_fat_tree(4)
    capture = tmp_path / "telemetry-dump-ports.txt"

    def run_command(*argv: str) -> str:
        return DUMP_PORTS_OF13

    meter = LinkLoadMeter(tree, run_command, clock=FakeClock(), capture_path=capture)
    assert meter.samples_taken == 0
    meter.sample()
    assert meter.samples_taken == 1, "one sample diffs against itself: no delta"
    meter.sample()
    assert meter.samples_taken == 2
    assert meter.health.bridges == len(tree.switches)
    assert meter.health.bridges > 0
    assert meter.health.ports_parsed > 0
    assert meter.health.counter_fields > 0
    assert meter.health.hops_seen > 0, "port 1/2 exist on every k=4 switch"
    assert meter.health.blind is False
    assert capture.exists() and "port 1" in capture.read_text()


def test_meter_health_flags_a_blind_run(tmp_path):
    tree = build_fat_tree(4)
    capture = tmp_path / "telemetry-dump-ports.txt"

    def run_command(*argv: str) -> str:
        return DUMP_PORTS_UNKNOWN_DIALECT

    meter = LinkLoadMeter(tree, run_command, clock=FakeClock(), capture_path=capture)
    meter.sample()
    assert meter.health.blind is True
    assert meter.traffic_state().link_load_mbps == {}
    # The capture is what pins the real dialect for the next fix.
    assert "received 1000 packets" in capture.read_text()


def test_meter_blind_when_port_numbers_do_not_line_up():
    """The second blindness mode: counters parse, but on ports we never ask for."""
    tree = build_fat_tree(4)

    def run_command(*argv: str) -> str:
        return (
            "port 999 (e1-eth999)\n"
            " is  rx pkts=10, bytes=14980\n"
            "      tx pkts=10, bytes=14980\n"
        )

    meter = LinkLoadMeter(tree, run_command, clock=FakeClock())
    meter.sample()
    assert meter.health.counter_fields > 0, "dialect itself is understood"
    assert meter.health.hops_seen == 0
    assert meter.health.hops_expected > 0
    assert meter.health.blind is True
    assert meter.traffic_state().link_load_mbps == {}


def test_meter_sees_every_modelled_hop_from_a_complete_fabric():
    tree = build_fat_tree(4)
    ports_by_bridge: dict[str, set[int]] = {}
    for (node, port), _peer in inter_switch_hops(tree):
        ports_by_bridge.setdefault(node, set()).add(port)

    def run_command(*argv: str) -> str:
        bridge = argv[-1]
        return "".join(
            f"port {number} ({bridge}-eth{number})\n"
            f" is  rx pkts=0, bytes=0\n"
            f"      tx pkts=0, bytes=0\n"
            for number in sorted(ports_by_bridge.get(bridge, ()))
        )

    meter = LinkLoadMeter(tree, run_command, clock=FakeClock())
    meter.sample()
    assert meter.health.hops_expected > 0
    assert meter.health.hops_seen == meter.health.hops_expected
    assert meter.health.blind is False


def test_diff_counters_rate_over_interval():
    before = {1: PortCounters(tx_bytes=1_000_000)}
    after = {1: PortCounters(tx_bytes=2_000_000)}
    rates = diff_counters(before, after, 10.0)
    assert rates[1].tx_bytes == 100_000.0


def test_link_load_directional_mbps():
    tree = build_fat_tree(4)
    # Pick one inter-switch link.
    egress = next(
        ((node, port), (peer, peer_port))
        for (node, port), (peer, peer_port) in sorted(tree.adjacency.items())
        if not node.startswith("h") and not peer.startswith("h")
    )
    (node, port), (peer, peer_port) = egress
    rates = {node: {port: PortCounters(tx_bytes=12_500_000.0)}}
    load = link_load_mbps(tree, rates)
    key = direction_key(node, port, peer, peer_port)
    assert load[key] == 100.0
    assert direction_key(peer, peer_port, node, port) not in load


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_meter_two_sample_window():
    tree = build_fat_tree(4)
    clock = FakeClock()
    state = {"tick": 0}

    def run_command(*argv: str) -> str:
        # Every switch bridge reports +12.5 MB tx on port 1 between samples.
        bridge = argv[-1]
        bump = state["tick"] * 12_500_000
        return f"Port 1 ({bridge}-eth1): addr:00\n    tx-packets:0 tx-bytes:{bump}\n"

    meter = LinkLoadMeter(tree, run_command, clock=clock)
    clock.now = 0.0
    meter.sample()
    state["tick"] = 1
    clock.now = 10.0
    meter.sample()
    traffic = meter.traffic_state(window_seconds=10.0)
    assert traffic.capacity_mbps == 100.0
    rates = set(traffic.link_load_mbps.values())
    assert rates == {10.0}


def test_apply_assignment_charges_forward_links_only():
    from noms27_usecasec.model import FlowSpec

    tree = build_fat_tree(4)
    paths = _paths(tree, 8)
    flows = {
        f"f{i}": (
            FlowSpec(f"f{i}", "h1", "h2", 5200 + i, 12.0),
            path,
        )
        for i, path in enumerate(paths)
    }
    link_load: dict[str, float] = {}
    apply_assignment(link_load, flows)
    assert all(value > 0 for value in link_load.values())
    # Charging reverse links as well would double this sum.
    assert sum(link_load.values()) == 8 * 12.0 * len(paths[0].forward_links)


def _paths(tree, count):
    from noms27_usecasec.paths import candidate_paths

    paths = []
    pairs = [(0, 1), (0, 2), (0, 3), (1, 0), (1, 2), (1, 3), (2, 0), (2, 1)]
    for pod_a, pod_b in pairs:
        src = tree.host_name(pod_a, 0, 0)
        dst = tree.host_name(pod_b, 0, 0)
        paths.append(candidate_paths(tree, src, dst)[0])
    return paths
