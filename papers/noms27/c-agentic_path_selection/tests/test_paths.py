"""Tests for candidate shortest-path enumeration."""

from noms27_usecasec.paths import candidate_paths
from noms27_usecasec.topology import build_fat_tree


def _hosts(tree, pod, access_index, host_index):
    return tree.host_name(pod, access_index, host_index)


def test_cross_pod_pair_has_one_candidate_per_core():
    tree = build_fat_tree(4)
    src = _hosts(tree, 0, 0, 0)
    dst = _hosts(tree, 1, 0, 0)
    paths = candidate_paths(tree, src, dst)
    assert len(paths) == 4  # k^2/4 cores
    assert len({path.path_id for path in paths}) == 4
    for path in paths:
        assert len(path.forward) == 5
        assert [hop.switch[0] for hop in path.forward] == list("eacae")


def test_hops_follow_adjacency_and_reverse_is_mirror():
    tree = build_fat_tree(8)
    src = _hosts(tree, 2, 1, 0)
    dst = _hosts(tree, 5, 0, 1)
    for path in candidate_paths(tree, src, dst):
        for index, hop in enumerate(path.forward):
            assert (hop.switch, hop.in_port) in tree.adjacency
            assert (hop.switch, hop.out_port) in tree.adjacency
            if index + 1 < len(path.forward):
                peer = tree.adjacency[(hop.switch, hop.out_port)]
                assert peer[0] == path.forward[index + 1].switch
        expected_reverse = [
            (hop.switch, hop.out_port, hop.in_port)
            for hop in reversed(path.forward)
        ]
        actual_reverse = [
            (hop.switch, hop.in_port, hop.out_port) for hop in path.reverse
        ]
        assert actual_reverse == expected_reverse
        # First forward hop enters on the sender's host port.
        sender = tree.hosts[src]
        assert path.forward[0].switch == sender.access
        assert path.forward[0].in_port == tree.half + 1 + sender.host_index
        # Last forward hop exits toward the receiver's host port.
        receiver = tree.hosts[dst]
        assert path.forward[-1].switch == receiver.access
        assert path.forward[-1].out_port == tree.half + 1 + receiver.host_index


def test_same_pod_pair_uses_pod_aggregations():
    tree = build_fat_tree(8)
    src = _hosts(tree, 3, 0, 0)
    dst = _hosts(tree, 3, 1, 0)
    paths = candidate_paths(tree, src, dst)
    assert len(paths) == tree.half
    for path in paths:
        assert len(path.forward) == 3
        assert path.forward[1].switch.startswith("a")


def test_same_access_switch_direct_path():
    tree = build_fat_tree(4)
    src = _hosts(tree, 1, 0, 0)
    dst = _hosts(tree, 1, 0, 1)
    paths = candidate_paths(tree, src, dst)
    assert len(paths) == 1
    path = paths[0]
    assert len(path.forward) == 1
    assert path.forward_links == ()


def test_cross_pod_candidates_cover_each_core_exactly_once():
    tree = build_fat_tree(4)
    src = _hosts(tree, 0, 0, 0)
    dst = _hosts(tree, 3, 1, 0)
    cores = set()
    for path in candidate_paths(tree, src, dst):
        core_hop = path.forward[2]
        assert core_hop.switch not in cores
        cores.add(core_hop.switch)
    assert cores == {tree.core_name(c) for c in range(tree.half * tree.half)}


def test_directional_link_keys_match_telemetry_format():
    tree = build_fat_tree(4)
    src = _hosts(tree, 0, 0, 0)
    dst = _hosts(tree, 1, 0, 0)
    path = candidate_paths(tree, src, dst)[0]
    assert len(path.forward_links) == 4  # 5 hops, last egress is a host port
    for key in path.forward_links:
        left, right = key.split(">")
        node, port = left.split(":")
        peer, peer_port = right.split(":")
        assert tree.adjacency[(node, int(port))] == (peer, int(peer_port))
    # Reverse keys are the opposite directions of the same links.
    reversed_forward = {
        f"{b}>{a}" for a, b in ((k.split(">")[0], k.split(">")[1]) for k in path.forward_links)
    }
    assert set(path.reverse_links) == reversed_forward


def test_candidate_order_is_deterministic():
    tree = build_fat_tree(4)
    src = _hosts(tree, 0, 0, 0)
    dst = _hosts(tree, 2, 1, 1)
    first = [path.path_id for path in candidate_paths(tree, src, dst)]
    second = [path.path_id for path in candidate_paths(tree, src, dst)]
    assert first == second
