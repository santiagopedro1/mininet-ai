"""Tests for OpenFlow rule construction."""

from noms27_usecasec.flows import traffic_matrix
from noms27_usecasec.install import (
    flow_cookie,
    flow_rule,
    install_commands,
    remove_commands,
)
from noms27_usecasec.paths import candidate_paths
from noms27_usecasec.topology import build_fat_tree


def _one_flow(tree):
    return traffic_matrix(tree, 1, 12.0, seed=4)[0]


def test_forward_rules_pin_flow_on_every_switch():
    tree = build_fat_tree(4)
    flow = _one_flow(tree)
    path = candidate_paths(tree, flow.sender, flow.receiver)[0]
    sender = tree.hosts[flow.sender]
    receiver = tree.hosts[flow.receiver]
    for bridge, rule in flow_rule(tree, flow, path):
        assert f"cookie={flow_cookie(flow)}" in rule
        assert f"dl_dst={receiver.mac}" in rule
        assert f"nw_src={sender.ipv4}" in rule
        assert f"nw_dst={receiver.ipv4}" in rule
        assert f"tp_dst={flow.port}" in rule
        assert "udp" in rule and "ip" in rule
    # One rule per hop, on that hop's bridge.
    assert [bridge for bridge, _rule in flow_rule(tree, flow, path)] == [
        hop.switch for hop in path.forward
    ]


def test_reverse_rules_swap_endpoints_and_ports():
    tree = build_fat_tree(4)
    flow = _one_flow(tree)
    path = candidate_paths(tree, flow.sender, flow.receiver)[0]
    forward = flow_rule(tree, flow, path, reverse=False)
    reverse = flow_rule(tree, flow, path, reverse=True)
    sender = tree.hosts[flow.sender]
    receiver = tree.hosts[flow.receiver]
    assert flow_cookie(flow, True) != flow_cookie(flow, False)
    for bridge, rule in reverse:
        assert f"dl_dst={sender.mac}" in rule
        assert f"nw_dst={sender.ipv4}" in rule
        assert f"nw_src={receiver.ipv4}" in rule
    reverse_switches = [hop.switch for hop in path.reverse]
    assert [bridge for bridge, _ in reverse] == reverse_switches


def test_reverse_rules_match_the_iperf_port_as_source():
    """Replies leave the server *from* port 5201 toward an ephemeral port.

    Pinning tp_dst on the reverse path matched nothing, so every iperf ack and
    server report was dropped: all four smoke-002 clients ended with
    "did not receive ack of last datagram after 10 tries".
    """
    tree = build_fat_tree(4)
    flow = _one_flow(tree)
    path = candidate_paths(tree, flow.sender, flow.receiver)[0]
    for _bridge, rule in flow_rule(tree, flow, path, reverse=True):
        assert f"tp_src={flow.port}" in rule
        assert f"tp_dst={flow.port}" not in rule
    for _bridge, rule in flow_rule(tree, flow, path, reverse=False):
        assert f"tp_dst={flow.port}" in rule
        assert f"tp_src={flow.port}" not in rule


def test_install_and_remove_commands_cover_both_directions():
    tree = build_fat_tree(4)
    flow = _one_flow(tree)
    path = candidate_paths(tree, flow.sender, flow.receiver)[0]
    install = install_commands(tree, flow, path)
    assert len(install) == 2 * len(path.forward)
    assert all(argv[0:3] == ("ovs-ofctl", "-O", "OpenFlow13") for argv in install)
    assert all("add-flow" in argv for argv in install)
    remove = remove_commands(tree, flow, path)
    assert len(remove) == 2 * len(path.forward)
    assert all("del-flows" in argv for argv in remove)
    cookies = {argv[-1] for argv in remove}
    assert len(cookies) == 2  # forward + reverse cookie
    # Exactly half of the installed rules carry the reverse tp_src match.
    assert sum("tp_src=" in argv[-1] for argv in install) == len(path.forward)


def test_cross_host_pair_rules_are_mutually_consistent():
    tree = build_fat_tree(8)
    flows = traffic_matrix(tree, 2, 12.0, seed=9)
    for flow in flows:
        path = candidate_paths(tree, flow.sender, flow.receiver)[1]
        for bridge, rule in flow_rule(tree, flow, path):
            hop_ports = {
                (hop.in_port, hop.out_port)
                for hop in path.forward
                if hop.switch == bridge
            }
            out_port = int(rule.split("actions=output:")[1])
            in_port = int(rule.split("in_port=")[1].split(",")[0])
            assert (in_port, out_port) in hop_ports
