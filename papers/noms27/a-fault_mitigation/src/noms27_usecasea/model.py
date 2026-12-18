"""Shared domain dataclasses for NOMS 2027 Use Case A (Fault Mitigation)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Architecture = Literal["distributed", "hierarchical"]
SweepMode = Literal["single", "concurrent"]

ARCHITECTURES: tuple[Architecture, ...] = ("distributed", "hierarchical")
PAPER_SINGLE_FAULT_SIZES: tuple[int, ...] = (5, 25, 50, 100, 200)
PAPER_CONCURRENT_FAULT_COUNTS: tuple[int, ...] = (1, 2, 3, 4, 5, 6)
PAPER_PLOT_CONCURRENT_COUNTS: tuple[int, ...] = (2, 4, 6)
PAPER_CONCURRENT_NETWORK_SIZE = 100


@dataclass(frozen=True)
class SwitchNode:
    """One switch in the 4-wide grid/ladder mesh."""

    name: str
    index: int
    row: int
    col: int


@dataclass(frozen=True)
class HostNode:
    """One endpoint host attached to the mesh for connectivity verification."""

    name: str
    switch: str
    switch_port: int
    ipv4: str
    cidr: str
    mac: str

    @property
    def adapter(self) -> str:
        return f"{self.name}-eth0"


@dataclass(frozen=True)
class MeshLink:
    """Undirected physical link between two mesh nodes (switch-switch or host-switch)."""

    name: str
    a_node: str
    a_port: int
    a_adapter: str
    b_node: str
    b_port: int
    b_adapter: str
    bandwidth_mbps: float = 100.0
    host_side: bool = False


@dataclass(frozen=True)
class OpenFlowRuleSpec:
    """Normalized OpenFlow rule suitable for both ovs-ofctl and openflow.flow.install."""

    switch: str
    cookie: str
    priority: int
    match: dict[str, Any]
    out_port: int
    table: int = 0
    hairpin_in_port: bool = False

    @property
    def actions(self) -> str:
        if self.hairpin_in_port:
            return "IN_PORT"
        return f"output:{self.out_port}"

    def capability_arguments(self) -> dict[str, Any]:
        """Arguments matching mininet-ai's openflow.flow.install substrate action."""
        return {
            "cookie": self.cookie,
            "table": self.table,
            "priority": self.priority,
            "match": dict(self.match),
            "actions": self.actions,
        }

    def ofctl_flow(self) -> str:
        """OpenFlow 1.3 rule string consumed by ``ovs-ofctl add-flow``."""
        tokens = [
            f"cookie={self.cookie}",
            f"table={self.table}",
            f"priority={self.priority}",
        ]
        for key, value in sorted(self.match.items()):
            tokens.append(key if value is True else f"{key}={value}")
        tokens.append(f"actions={self.actions}")
        return ",".join(tokens)


@dataclass(frozen=True)
class EndpointRemediation:
    """Required detour flow installation on one endpoint of a failed link."""

    fault_id: str
    link_name: str
    switch: str
    down_port: int
    down_adapter: str
    peer_switch: str
    detour_neighbor: str
    detour_port: int
    detour_adapter: str
    direction: Literal["forward", "reverse"]
    destination_ipv4: str
    rule: OpenFlowRuleSpec


@dataclass(frozen=True)
class LinkFaultSpec:
    """One injected switch-to-switch link failure and its two endpoint repairs."""

    fault_id: str
    row: int
    link: MeshLink
    forward_repair: EndpointRemediation
    reverse_repair: EndpointRemediation

    @property
    def repairs(self) -> tuple[EndpointRemediation, EndpointRemediation]:
        return (self.forward_repair, self.reverse_repair)

    @property
    def adjacent_switches(self) -> tuple[str, str]:
        return (self.forward_repair.switch, self.reverse_repair.switch)
