"""Primary/bypass OpenFlow routing, seeded link-fault plans, and path simulation.

Routing design:
- Primary path (``priority=100``): carries ``h1 <-> h2`` traffic down Column 0
  (``(0, 0) -> (1, 0) -> ... -> (last_row, 0)``) and across ``last_row`` to
  ``sN``.
- Column-1 local square bypasses (``priority=110``, ``in_port``-scoped): pre-seed
  transit hops on Column 1 so each Column-0 link ``((r, 0), (r+1, 0))`` has a
  loop-free local bypass ``(r, 0) -> (r, 1) -> (r+1, 1) -> (r+1, 0)`` (or the
  triangle ``(r, 0) -> (r, 1) -> (r+1, 0)`` when ``last_row`` is a singleton).
  Because each bypass returns traffic back to Column 0 immediately below the
  repaired link, end-to-end ``h1 <-> h2`` reachability is restored **if and only
  if every injected link fault has both endpoint detour rules installed**.
- Agent remediation rules (``priority=200``): when link ``((r, 0), (r+1, 0))``
  fails, only the two adjacent endpoint agents ``(r, 0)`` and ``(r+1, 0)`` need
  to install one ``openflow.flow.install`` rule each to deflect forward/reverse
  traffic onto Column 1.
"""

from __future__ import annotations

import random

from .model import EndpointRemediation, LinkFaultSpec, OpenFlowRuleSpec
from .topology import H1_IPV4, H2_IPV4, MeshTopology

PRIMARY_PRIORITY = 100
BYPASS_TRANSIT_PRIORITY = 110
REMEDIATION_PRIORITY = 200

PRIMARY_COOKIE_BASE = 0x41000000
REMEDIATION_COOKIE_BASE = 0x41010000
BYPASS_COOKIE_BASE = 0x41020000

OVS_OFCTL = ("ovs-ofctl", "-O", "OpenFlow13")


def primary_switch_path(mesh: MeshTopology) -> list[str]:
    """Ordered switch list for the primary ``h1 -> h2`` corridor."""
    if mesh.num_rows == 1:
        # N == 4 fallback: direct edge s1 -> s4 on the closed 4-cycle.
        return [mesh.switch_at(0, 0).name, mesh.switch_at(0, 3).name]
    path = [mesh.switch_at(row, 0).name for row in range(mesh.num_rows)]
    for col in range(1, mesh.last_row_width):
        path.append(mesh.switch_at(mesh.last_row, col).name)
    return path


def baseline_rules(mesh: MeshTopology) -> list[OpenFlowRuleSpec]:
    """Pre-seeded priority-100 primary rules and priority-110 Column-1 transit rules."""
    rules: list[OpenFlowRuleSpec] = []
    seq = 1

    def next_cookie(base: int) -> str:
        nonlocal seq
        value = hex(base + seq)
        seq += 1
        return value

    primary = primary_switch_path(mesh)
    h1 = mesh.hosts["h1"]
    h2 = mesh.hosts["h2"]

    # 1. Forward primary corridor (nw_dst = h2).
    for idx in range(len(primary) - 1):
        current, nxt = primary[idx], primary[idx + 1]
        rules.append(
            OpenFlowRuleSpec(
                switch=current,
                cookie=next_cookie(PRIMARY_COOKIE_BASE),
                priority=PRIMARY_PRIORITY,
                match={"ip": True, "nw_dst": H2_IPV4},
                out_port=mesh.port_toward(current, nxt),
            )
        )
    rules.append(
        OpenFlowRuleSpec(
            switch=primary[-1],
            cookie=next_cookie(PRIMARY_COOKIE_BASE),
            priority=PRIMARY_PRIORITY,
            match={"ip": True, "nw_dst": H2_IPV4},
            out_port=h2.switch_port,
        )
    )

    # 2. Reverse primary corridor (nw_dst = h1).
    for idx in range(len(primary) - 1, 0, -1):
        current, prev = primary[idx], primary[idx - 1]
        rules.append(
            OpenFlowRuleSpec(
                switch=current,
                cookie=next_cookie(PRIMARY_COOKIE_BASE),
                priority=PRIMARY_PRIORITY,
                match={"ip": True, "nw_dst": H1_IPV4},
                out_port=mesh.port_toward(current, prev),
            )
        )
    rules.append(
        OpenFlowRuleSpec(
            switch=primary[0],
            cookie=next_cookie(PRIMARY_COOKIE_BASE),
            priority=PRIMARY_PRIORITY,
            match={"ip": True, "nw_dst": H1_IPV4},
            out_port=h1.switch_port,
        )
    )

    # 3. Column-1 in_port-scoped local bypass transit rules.
    if mesh.num_rows == 1:
        # N == 4: bypass s1 -> s2 -> s3 -> s4.
        s1, s2, s3, s4 = (mesh.switch_at(0, c).name for c in range(4))
        for sw, src, dst, ip_dst in (
            (s2, s1, s3, H2_IPV4),
            (s3, s2, s4, H2_IPV4),
            (s3, s4, s2, H1_IPV4),
            (s2, s3, s1, H1_IPV4),
        ):
            rules.append(
                OpenFlowRuleSpec(
                    switch=sw,
                    cookie=next_cookie(BYPASS_COOKIE_BASE),
                    priority=BYPASS_TRANSIT_PRIORITY,
                    match={
                        "in_port": mesh.port_toward(sw, src),
                        "ip": True,
                        "nw_dst": ip_dst,
                    },
                    out_port=mesh.port_toward(sw, dst),
                )
            )
        return rules

    for row in range(mesh.last_row):
        upper = mesh.switch_at(row, 0).name
        lower = mesh.switch_at(row + 1, 0).name
        col1_upper = mesh.switch_at(row, 1).name
        if mesh.has_coord(row + 1, 1):
            col1_lower = mesh.switch_at(row + 1, 1).name
            # Forward: upper -> col1_upper -> col1_lower (-> lower when not on
            # last_row; on last_row, col1_lower is already on the primary path
            # downstream of lower, so returning to lower would hit OFPP_IN_PORT).
            rules.append(
                OpenFlowRuleSpec(
                    switch=col1_upper,
                    cookie=next_cookie(BYPASS_COOKIE_BASE),
                    priority=BYPASS_TRANSIT_PRIORITY,
                    match={
                        "in_port": mesh.port_toward(col1_upper, upper),
                        "ip": True,
                        "nw_dst": H2_IPV4,
                    },
                    out_port=mesh.port_toward(col1_upper, col1_lower),
                )
            )
            if row + 1 < mesh.last_row:
                rules.append(
                    OpenFlowRuleSpec(
                        switch=col1_lower,
                        cookie=next_cookie(BYPASS_COOKIE_BASE),
                        priority=BYPASS_TRANSIT_PRIORITY,
                        match={
                            "in_port": mesh.port_toward(col1_lower, col1_upper),
                            "ip": True,
                            "nw_dst": H2_IPV4,
                        },
                        out_port=mesh.port_toward(col1_lower, lower),
                    )
                )
            # Reverse: lower -> col1_lower -> col1_upper -> upper
            rules.append(
                OpenFlowRuleSpec(
                    switch=col1_lower,
                    cookie=next_cookie(BYPASS_COOKIE_BASE),
                    priority=BYPASS_TRANSIT_PRIORITY,
                    match={
                        "in_port": mesh.port_toward(col1_lower, lower),
                        "ip": True,
                        "nw_dst": H1_IPV4,
                    },
                    out_port=mesh.port_toward(col1_lower, col1_upper),
                )
            )
            rules.append(
                OpenFlowRuleSpec(
                    switch=col1_upper,
                    cookie=next_cookie(BYPASS_COOKIE_BASE),
                    priority=BYPASS_TRANSIT_PRIORITY,
                    match={
                        "in_port": mesh.port_toward(col1_upper, col1_lower),
                        "ip": True,
                        "nw_dst": H1_IPV4,
                    },
                    out_port=mesh.port_toward(col1_upper, upper),
                )
            )
        else:
            # Triangle tail (rem == 1): upper -> col1_upper -> lower
            rules.append(
                OpenFlowRuleSpec(
                    switch=col1_upper,
                    cookie=next_cookie(BYPASS_COOKIE_BASE),
                    priority=BYPASS_TRANSIT_PRIORITY,
                    match={
                        "in_port": mesh.port_toward(col1_upper, upper),
                        "ip": True,
                        "nw_dst": H2_IPV4,
                    },
                    out_port=mesh.port_toward(col1_upper, lower),
                )
            )
            rules.append(
                OpenFlowRuleSpec(
                    switch=col1_upper,
                    cookie=next_cookie(BYPASS_COOKIE_BASE),
                    priority=BYPASS_TRANSIT_PRIORITY,
                    match={
                        "in_port": mesh.port_toward(col1_upper, lower),
                        "ip": True,
                        "nw_dst": H1_IPV4,
                    },
                    out_port=mesh.port_toward(col1_upper, upper),
                )
            )
    return rules


def build_fault_for_row(
    mesh: MeshTopology,
    row: int,
    *,
    fault_index: int = 1,
) -> LinkFaultSpec:
    """Build the link-failure specification and endpoint repairs for Column-0 ``row``."""
    if mesh.num_rows == 1:
        if row != 0:
            raise ValueError("N=4 has only row 0")
        upper = mesh.switch_at(0, 0).name
        lower = mesh.switch_at(0, 3).name
        fwd_detour = mesh.switch_at(0, 1).name
        rev_detour = mesh.switch_at(0, 2).name
    else:
        if row < 0 or row >= mesh.last_row:
            raise ValueError(
                f"fault row {row} out of range [0, {mesh.last_row - 1}]"
            )
        upper = mesh.switch_at(row, 0).name
        lower = mesh.switch_at(row + 1, 0).name
        fwd_detour = mesh.switch_at(row, 1).name
        rev_detour = (
            mesh.switch_at(row + 1, 1).name
            if mesh.has_coord(row + 1, 1)
            else mesh.switch_at(row, 1).name
        )

    link = mesh.link_between(upper, lower)
    fault_id = f"fault-{fault_index}"
    fwd_cookie = hex(REMEDIATION_COOKIE_BASE + ((fault_index << 1) | 0))
    rev_cookie = hex(REMEDIATION_COOKIE_BASE + ((fault_index << 1) | 1))

    forward_port = mesh.port_toward(upper, fwd_detour)
    reverse_port = mesh.port_toward(lower, rev_detour)

    forward_repair = EndpointRemediation(
        fault_id=fault_id,
        link_name=link.name,
        switch=upper,
        down_port=mesh.port_toward(upper, lower),
        down_adapter=mesh.adapter_toward(upper, lower),
        peer_switch=lower,
        detour_neighbor=fwd_detour,
        detour_port=forward_port,
        detour_adapter=mesh.adapter_toward(upper, fwd_detour),
        direction="forward",
        destination_ipv4=H2_IPV4,
        rule=OpenFlowRuleSpec(
            switch=upper,
            cookie=fwd_cookie,
            priority=REMEDIATION_PRIORITY,
            match={"ip": True, "nw_dst": H2_IPV4},
            out_port=forward_port,
        ),
    )
    reverse_hairpin = (
        mesh.num_rows > 1
        and row + 1 == mesh.last_row
        and mesh.last_row_width >= 2
    )
    reverse_repair = EndpointRemediation(
        fault_id=fault_id,
        link_name=link.name,
        switch=lower,
        down_port=mesh.port_toward(lower, upper),
        down_adapter=mesh.adapter_toward(lower, upper),
        peer_switch=upper,
        detour_neighbor=rev_detour,
        detour_port=reverse_port,
        detour_adapter=mesh.adapter_toward(lower, rev_detour),
        direction="reverse",
        destination_ipv4=H1_IPV4,
        rule=OpenFlowRuleSpec(
            switch=lower,
            cookie=rev_cookie,
            priority=REMEDIATION_PRIORITY,
            match={"ip": True, "nw_dst": H1_IPV4},
            out_port=reverse_port,
            hairpin_in_port=reverse_hairpin,
        ),
    )
    return LinkFaultSpec(
        fault_id=fault_id,
        row=row,
        link=link,
        forward_repair=forward_repair,
        reverse_repair=reverse_repair,
    )


def max_disjoint_faults(mesh: MeshTopology) -> int:
    """Maximum number of vertex-disjoint Column-0 link faults supported."""
    if mesh.num_rows == 1:
        return 1
    candidate_rows = mesh.last_row
    return (candidate_rows + 1) // 2


def select_link_faults(
    mesh: MeshTopology,
    fault_count: int,
    *,
    seed: int = 1,
) -> list[LinkFaultSpec]:
    """Deterministically select ``fault_count`` vertex-disjoint primary link faults."""
    if fault_count < 1:
        raise ValueError(f"fault_count must be >= 1, got {fault_count!r}")
    capacity = max_disjoint_faults(mesh)
    if fault_count > capacity:
        raise ValueError(
            f"mesh with N={mesh.n_switches} switches supports at most "
            f"{capacity} vertex-disjoint primary link faults, requested {fault_count}"
        )
    if mesh.num_rows == 1:
        return [build_fault_for_row(mesh, 0, fault_index=1)]

    # Bijection from k non-adjacent picks in [0, M-1] to k picks in [0, M - k]:
    # pick sorted y_0 < y_1 < ... < y_{k-1} from range(M - k + 1), then
    # r_i = y_i + i guarantees r_{i+1} - r_i >= 2 uniformly over all valid sets!
    total_rows = mesh.last_row
    rng = random.Random(seed)
    compressed = sorted(
        rng.sample(range(total_rows - fault_count + 1), fault_count)
    )
    selected_rows = [value + idx for idx, value in enumerate(compressed)]
    return [
        build_fault_for_row(mesh, row, fault_index=idx + 1)
        for idx, row in enumerate(selected_rows)
    ]


def baseline_install_commands(mesh: MeshTopology) -> list[tuple[str, ...]]:
    """``ovs-ofctl`` argv tuples for installing all baseline rules."""
    return [
        (*OVS_OFCTL, "add-flow", rule.switch, rule.ofctl_flow())
        for rule in baseline_rules(mesh)
    ]


def static_arp_commands(mesh: MeshTopology) -> dict[str, list[tuple[str, ...]]]:
    """Per-host ``ip neigh replace`` commands so forwarding needs no ARP flood."""
    h1 = mesh.hosts["h1"]
    h2 = mesh.hosts["h2"]
    return {
        "h1": [
            (
                "ip",
                "neigh",
                "replace",
                h2.ipv4,
                "lladdr",
                h2.mac,
                "dev",
                h1.adapter,
                "nud",
                "permanent",
            )
        ],
        "h2": [
            (
                "ip",
                "neigh",
                "replace",
                h1.ipv4,
                "lladdr",
                h1.mac,
                "dev",
                h2.adapter,
                "nud",
                "permanent",
            )
        ],
    }


def simulate_unicast_path(
    mesh: MeshTopology,
    rules: list[OpenFlowRuleSpec],
    *,
    src_host: str,
    dst_host: str,
    down_links: set[str] | None = None,
    max_hops: int = 512,
) -> list[str] | None:
    """Offline OpenFlow L3 forwarding simulator used by tests and preflight checks.

    Returns the visited node sequence ``[src_host, ..., dst_host]`` when the
    packet is delivered, or ``None`` on drop, downed link, or forwarding loop.
    """
    blocked = down_links or set()
    src = mesh.hosts[src_host]
    dst = mesh.hosts[dst_host]
    by_switch: dict[str, list[OpenFlowRuleSpec]] = {}
    for rule in rules:
        by_switch.setdefault(rule.switch, []).append(rule)
    for sw_rules in by_switch.values():
        sw_rules.sort(
            key=lambda item: (item.priority, len(item.match)),
            reverse=True,
        )

    visited = [src.name]
    current_switch = src.switch
    in_port = src.switch_port
    host_link = mesh.link_between(src.name, current_switch)
    if host_link.name in blocked:
        return None

    seen_states: set[tuple[str, int]] = set()
    for _ in range(max_hops):
        state = (current_switch, in_port)
        if state in seen_states:
            return None
        seen_states.add(state)
        visited.append(current_switch)

        matched: OpenFlowRuleSpec | None = None
        for candidate in by_switch.get(current_switch, ()):
            m = candidate.match
            if "in_port" in m and int(m["in_port"]) != in_port:
                continue
            if "nw_dst" in m and str(m["nw_dst"]) != dst.ipv4:
                continue
            matched = candidate
            break
        if matched is None:
            return None
        if matched.out_port == in_port and not matched.hairpin_in_port:
            return None
        egress_port = in_port if matched.hairpin_in_port else matched.out_port
        next_target = mesh.adjacency.get((current_switch, egress_port))
        if next_target is None:
            return None
        next_node, next_in_port = next_target
        hop_link = mesh.link_between(current_switch, next_node)
        if hop_link.name in blocked:
            return None
        if next_node == dst.name:
            visited.append(dst.name)
            return visited
        if next_node not in mesh.switches:
            return None
        current_switch = next_node
        in_port = next_in_port
    return None
