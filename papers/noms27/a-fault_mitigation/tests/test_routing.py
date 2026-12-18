"""Offline OpenFlow L3 forwarding and concurrent-fault detour simulation tests."""

from __future__ import annotations

import pytest
from noms27_usecasea.model import (
    PAPER_CONCURRENT_FAULT_COUNTS,
    PAPER_CONCURRENT_NETWORK_SIZE,
    PAPER_SINGLE_FAULT_SIZES,
)
from noms27_usecasea.routing import (
    baseline_rules,
    select_link_faults,
    simulate_unicast_path,
)
from noms27_usecasea.topology import build_mesh


@pytest.mark.parametrize("n_switches", [4, *PAPER_SINGLE_FAULT_SIZES])
def test_single_fault_severs_primary_path_and_endpoint_repairs_restore_it(
    n_switches: int,
) -> None:
    mesh = build_mesh(n_switches)
    base = baseline_rules(mesh)

    # Healthy baseline delivers in both directions.
    fwd_healthy = simulate_unicast_path(
        mesh, base, src_host="h1", dst_host="h2"
    )
    rev_healthy = simulate_unicast_path(
        mesh, base, src_host="h2", dst_host="h1"
    )
    assert fwd_healthy is not None and fwd_healthy[0] == "h1" and fwd_healthy[-1] == "h2"
    assert rev_healthy is not None and rev_healthy[0] == "h2" and rev_healthy[-1] == "h1"

    for seed in (1, 7, 42):
        faults = select_link_faults(mesh, 1, seed=seed)
        assert len(faults) == 1
        fault = faults[0]
        down = {fault.link.name}

        # Fault severs both directions.
        assert (
            simulate_unicast_path(
                mesh, base, src_host="h1", dst_host="h2", down_links=down
            )
            is None
        )
        assert (
            simulate_unicast_path(
                mesh, base, src_host="h2", dst_host="h1", down_links=down
            )
            is None
        )

        # Partial repair (only forward endpoint) restores forward but not reverse.
        only_fwd = [*base, fault.forward_repair.rule]
        assert (
            simulate_unicast_path(
                mesh, only_fwd, src_host="h1", dst_host="h2", down_links=down
            )
            is not None
        )
        assert (
            simulate_unicast_path(
                mesh, only_fwd, src_host="h2", dst_host="h1", down_links=down
            )
            is None
        )

        # Full endpoint repair restores both directions loop-free.
        repaired = [
            *base,
            fault.forward_repair.rule,
            fault.reverse_repair.rule,
        ]
        fwd_after = simulate_unicast_path(
            mesh, repaired, src_host="h1", dst_host="h2", down_links=down
        )
        rev_after = simulate_unicast_path(
            mesh, repaired, src_host="h2", dst_host="h1", down_links=down
        )
        assert fwd_after is not None and fwd_after[-1] == "h2"
        assert rev_after is not None and rev_after[-1] == "h1"


@pytest.mark.parametrize("fault_count", PAPER_CONCURRENT_FAULT_COUNTS)
def test_concurrent_faults_at_n100_are_disjoint_and_require_all_repairs(
    fault_count: int,
) -> None:
    mesh = build_mesh(PAPER_CONCURRENT_NETWORK_SIZE)
    base = baseline_rules(mesh)

    for seed in (1, 19, 103):
        faults = select_link_faults(mesh, fault_count, seed=seed)
        assert len(faults) == fault_count

        # All F faults touch 2F distinct adjacent switches (no conflicting targets).
        switches = [
            sw for fault in faults for sw in fault.adjacent_switches
        ]
        assert len(set(switches)) == 2 * fault_count

        down = {fault.link.name for fault in faults}
        all_repairs = [
            repair.rule for fault in faults for repair in fault.repairs
        ]

        # Omitting any single endpoint repair leaves h1 <-> h2 broken in its direction.
        for omit_idx in range(len(all_repairs)):
            partial = [
                *base,
                *(r for idx, r in enumerate(all_repairs) if idx != omit_idx),
            ]
            fwd = simulate_unicast_path(
                mesh, partial, src_host="h1", dst_host="h2", down_links=down
            )
            rev = simulate_unicast_path(
                mesh, partial, src_host="h2", dst_host="h1", down_links=down
            )
            assert not (fwd is not None and rev is not None), (
                f"connectivity unexpectedly succeeded while omitting repair {omit_idx}"
            )

        # Installing all 2F endpoint repairs restores bidirectional reachability.
        full = [*base, *all_repairs]
        assert (
            simulate_unicast_path(
                mesh, full, src_host="h1", dst_host="h2", down_links=down
            )
            is not None
        )
        assert (
            simulate_unicast_path(
                mesh, full, src_host="h2", dst_host="h1", down_links=down
            )
            is not None
        )
