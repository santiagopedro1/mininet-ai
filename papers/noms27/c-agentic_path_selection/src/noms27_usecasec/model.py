"""Shared dataclasses for the use-case C fat-tree experiment model."""

from __future__ import annotations

from dataclasses import dataclass

# Default UDP wire size used to convert Mbps to packets/second: iperf v2 UDP
# default payload 1470 B + 8 B UDP + 20 B IPv4.
UDP_WIRE_BYTES = 1498

# Every inter-switch link is tc-limited to this capacity (matches the paper).
LINK_CAPACITY_MBPS = 100.0


def direction_key(node_a: str, port_a: int, node_b: str, port_b: int) -> str:
    """Canonical key for one direction of a link: egress side first."""
    return f"{node_a}:{port_a}>{node_b}:{port_b}"


@dataclass(frozen=True)
class SwitchInfo:
    name: str
    layer: str  # "core" | "aggregation" | "access"
    pod: int | None  # None for core switches
    index: int  # index within the pod (0-based); core index overall


@dataclass(frozen=True)
class HostInfo:
    name: str
    pod: int
    access: str  # access-switch name
    access_index: int  # which access switch within the pod (0-based)
    host_index: int  # which host behind that access switch (0-based)
    ipv4: str  # bare address, e.g. "10.64.1.2"
    mac: str

    @property
    def ipv4_cidr(self) -> str:
        return f"{self.ipv4}/16"


@dataclass(frozen=True)
class LinkInfo:
    name: str
    a_node: str
    a_adapter: str
    b_node: str
    b_adapter: str
    bandwidth_mbps: float = LINK_CAPACITY_MBPS
    max_queue_size: int = 100


@dataclass(frozen=True)
class Hop:
    """One switch traversal: enter `switch` on `in_port`, leave on `out_port`."""

    switch: str
    in_port: int
    out_port: int


@dataclass(frozen=True)
class CandidatePath:
    """A complete shortest path between two hosts, hop-by-hop per direction.

    ``forward_links`` lists the egress direction keys of every link used by the
    forward direction (including the sender access switch's host-port egress on
    the reverse direction is NOT counted). Keys match what telemetry produces.
    """

    path_id: str
    src_host: str
    dst_host: str
    forward: tuple[Hop, ...]
    reverse: tuple[Hop, ...]
    forward_links: tuple[str, ...]
    reverse_links: tuple[str, ...]


@dataclass(frozen=True)
class FlowSpec:
    """One UDP iperf flow: sender -> receiver on a fixed port."""

    flow_id: str
    sender: str  # host name
    receiver: str  # host name
    port: int  # iperf server port / UDP destination port
    rate_mbps: float

    @property
    def rate_pps(self) -> float:
        return self.rate_mbps * 1e6 / (UDP_WIRE_BYTES * 8)


@dataclass(frozen=True)
class TrafficState:
    """Per-link offered load derived from active flow placements.

    Keys are directional link keys from ``direction_key``. Values are Mbps.
    """

    link_load_mbps: dict[str, float]
    capacity_mbps: float = LINK_CAPACITY_MBPS

    def utilization(self, link: str) -> float:
        return self.link_load_mbps.get(link, 0.0) / self.capacity_mbps

    def max_utilization(self, links: tuple[str, ...]) -> float:
        return max((self.utilization(link) for link in links), default=0.0)


def merge_load(
    link_load: dict[str, float],
    links: tuple[str, ...],
    rate_mbps: float,
) -> dict[str, float]:
    """Add ``rate_mbps`` on every link of a path direction (mutates dict)."""
    for link in links:
        link_load[link] = link_load.get(link, 0.0) + rate_mbps
    return link_load
