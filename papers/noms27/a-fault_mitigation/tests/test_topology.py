"""Offline topology invariant tests for Use Case A's 4-wide mesh."""

from __future__ import annotations

import pytest
from noms27_usecasea.model import PAPER_SINGLE_FAULT_SIZES
from noms27_usecasea.topology import build_mesh


def test_rejects_fewer_than_four_switches() -> None:
    with pytest.raises(ValueError, match=">= 4"):
        build_mesh(3)


@pytest.mark.parametrize("n_switches", [4, 5, 6, 7, 8, 25, 50, 100, 200])
def test_mesh_is_two_edge_connected_with_bounded_degree_and_valid_ifnames(
    n_switches: int,
) -> None:
    mesh = build_mesh(n_switches)
    assert len(mesh.switches) == n_switches
    assert set(mesh.hosts) == {"h1", "h2"}
    assert mesh.hosts["h1"].switch == "s1"
    assert mesh.hosts["h2"].switch == f"s{n_switches}"

    # Every switch has switch-to-switch degree in [2, 4] and <= 5 total ports.
    for sw_name in mesh.switches:
        neighbors = mesh.switch_neighbors(sw_name)
        assert 2 <= len(neighbors) <= 4, f"{sw_name} neighbors={neighbors}"
        ports = mesh.switch_ports(sw_name)
        assert 2 <= len(ports) <= 5
        for port in ports:
            assert len(port["name"].encode("utf-8")) <= 15

    for link in mesh.links:
        assert len(link.a_adapter.encode("utf-8")) <= 15
        assert len(link.b_adapter.encode("utf-8")) <= 15

    # Zero bridges: removing any single switch-to-switch link leaves all N
    # switches mutually reachable.
    for link in mesh.switch_links():
        reached = mesh.shortest_distances("s1", excluded_links={link.name})
        assert len(reached) == n_switches, (
            f"N={n_switches}: link {link.name} is a bridge"
        )


@pytest.mark.parametrize(
    ("n_switches", "expected_diameter"),
    [
        (5, 2),
        (25, 8),
        (50, 15),
        (100, 27),
        (200, 52),
    ],
)
def test_paper_sizes_maintain_diameter_near_n_over_four(
    n_switches: int,
    expected_diameter: int,
) -> None:
    assert n_switches in PAPER_SINGLE_FAULT_SIZES
    mesh = build_mesh(n_switches)
    diameter = mesh.diameter()
    assert diameter == expected_diameter
    # Paper specifies diameter approximately N/4 (grid width 4 => ~N/4 + 2).
    assert abs(diameter - (n_switches / 4.0)) <= 4.0
