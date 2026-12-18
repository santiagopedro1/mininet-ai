"""Offline behavior tests for the baseline path-selection arms on the k=8 fabric."""

import pytest

from noms27_usecasec.flows import traffic_matrix
from noms27_usecasec.model import TrafficState
from noms27_usecasec.paths import candidate_paths
from noms27_usecasec.strategies import (
    EcmpSelector,
    ShortestPathSelector,
    apply_assignment,
)
from noms27_usecasec.topology import build_fat_tree

RATE_MBPS = 12.0
N_FLOWS = 24


def _setup(seed=11):
    tree = build_fat_tree(8)
    flows = traffic_matrix(tree, N_FLOWS, RATE_MBPS, seed=seed)
    candidates = {
        flow.flow_id: candidate_paths(tree, flow.sender, flow.receiver)
        for flow in flows
    }
    return tree, flows, candidates


def _run_selector(selector, flows, candidates):
    """Sequential arrival with modeled telemetry (same data the strategies see)."""
    link_load: dict[str, float] = {}
    state = TrafficState(link_load)
    assignment: dict[str, object] = {}
    for flow in flows:
        path = selector.select(flow, candidates[flow.flow_id], state)
        assignment[flow.flow_id] = (flow, path)
        apply_assignment(link_load, assignment)
    return assignment, link_load


def _peak(link_load, capacity=100.0):
    return max(link_load.values()) / capacity if link_load else 0.0


def test_shortest_path_concentrates_traffic():
    _, flows, candidates = _setup()
    assignment, link_load = _run_selector(ShortestPathSelector(), flows, candidates)
    # Every cross-pod flow took the same lowest-id core; its pod links choke.
    cores = {
        path.forward[2].switch
        for _flow, path in assignment.values()
        if len(path.forward) == 5
    }
    assert cores == {"c1"}
    assert _peak(link_load) >= 0.5


def test_ecmp_spreads_across_all_candidates():
    _, flows, candidates = _setup()
    assignment, link_load = _run_selector(EcmpSelector(), flows, candidates)
    distinct = {path.path_id.split("|")[1] for _flow, path in assignment.values()}
    sp_peak = _peak(_run_selector(ShortestPathSelector(), flows, candidates)[1])
    assert len(distinct) > 8  # many different cores used
    assert 0 < _peak(link_load) < sp_peak


@pytest.mark.parametrize("seed", [3, 5])
def test_strategies_are_deterministic(seed):
    _, flows, candidates = _setup(seed=seed)
    for selector in (ShortestPathSelector(), EcmpSelector()):
        first = {
            k: v[1].path_id
            for k, v in _run_selector(selector, flows, candidates)[0].items()
        }
        second = {
            k: v[1].path_id
            for k, v in _run_selector(selector, flows, candidates)[0].items()
        }
        assert first == second, selector.name
