"""Tests for the k-ary fat-tree construction."""

from noms27_usecasec.model import LINK_CAPACITY_MBPS
from noms27_usecasec.topology import FatTree, build_fat_tree


def test_switch_and_host_counts():
    for k, switches, hosts in ((4, 20, 16), (8, 80, 128), (10, 125, 250)):
        tree = build_fat_tree(k)
        layers = [item.layer for item in tree.switches.values()]
        assert len(tree.switches) == switches
        assert layers.count("core") == k * k // 4
        assert layers.count("aggregation") == k * k // 2
        assert layers.count("access") == k * k // 2
        assert len(tree.hosts) == hosts


def test_every_switch_uses_exactly_k_ports():
    for k in (4, 8):
        tree = build_fat_tree(k)
        usage = tree.port_usage()
        for node in tree.switches:
            assert len(usage[node]) == k, node
            assert usage[node] == set(range(1, k + 1)), node


def test_adjacency_is_symmetric_and_consistent():
    tree = build_fat_tree(8)
    for (node, port), (peer, peer_port) in tree.adjacency.items():
        assert tree.adjacency[(peer, peer_port)] == (node, port)
    # Each switch port maps to exactly one peer.
    seen = {}
    for (node, port), target in tree.adjacency.items():
        assert (node, port) not in seen or seen[(node, port)] == target
        seen[(node, port)] = target


def test_core_layer_bipartite_structure():
    tree = build_fat_tree(10)
    half = tree.half
    for core in range(half * half):
        name = tree.core_name(core)
        group = core // half
        pods_touched = set()
        for pod in range(tree.pods):
            peer = tree.adjacency[(name, pod + 1)]
            assert peer[0] == tree.agg_name(pod, group)
            pods_touched.add(pod)
        assert len(pods_touched) == tree.pods


def test_links_carry_capacity_and_unique_names():
    tree = build_fat_tree(8)
    names = [link.name for link in tree.links]
    assert len(names) == len(set(names))
    assert all(link.bandwidth_mbps == LINK_CAPACITY_MBPS for link in tree.links)
    # inter-switch links = pods*(k/2)^2 e-a + pods*(k/2)^2 a-c; host links = hosts
    inter = [
        link
        for link in tree.links
        if not (link.a_node.startswith("h") or link.b_node.startswith("h"))
    ]
    assert len(inter) == 2 * tree.pods * tree.half * tree.half


def test_topology_resource_declaration_shape():
    tree = build_fat_tree(4)
    resources = tree.topology_resources()
    names = {item["name"] for item in resources}
    assert names == {*tree.hosts, *tree.switches, "network"}
    switches = [item for item in resources if item.get("kind") == "switch"]
    assert all(item["failMode"] == "secure" for item in switches)
    links = tree.topology_links()
    assert len(links) == len(tree.links)
    assert all(link["bandwidth"] == LINK_CAPACITY_MBPS for link in links)


def test_host_addresses_unique_and_same_subnet():
    tree = build_fat_tree(8)
    ips = [host.ipv4 for host in tree.hosts.values()]
    macs = [host.mac for host in tree.hosts.values()]
    assert len(set(ips)) == len(ips)
    assert len(set(macs)) == len(macs)
    assert all(ip.startswith("10.64.") for ip in ips)


def test_odd_k_rejected():
    for bad in (3, 5, 0, 2):
        try:
            FatTree(k=bad)
        except ValueError:
            continue
        raise AssertionError(f"k={bad} should be rejected")
