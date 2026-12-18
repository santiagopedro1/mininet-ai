"""Deterministic 4-wide grid/ladder mesh topology for Use Case A.

Properties guaranteed for every ``n_switches >= 4`` (covering the paper sweep
``N in {5, 25, 50, 100, 200}``):

1. **Exact switch count** ``N`` (``s1 .. sN``) plus two endpoint hosts
   ``h1`` (attached to ``s1``) and ``h2`` (attached to ``sN``).
2. **2-edge-connected (zero bridges)**: every switch-to-switch link lies on a
   simple cycle, so any single link failure has a surviving alternate path.
3. **Bounded switch degree**: every switch has switch-to-switch degree in
   ``[2, 4]`` (at most 5 ports including a host interface), keeping per-switch
   telemetry compact and constant-size as ``N`` scales from 5 to 200.
4. **Diameter ~ N/4**: 4 switches per row produces ``ceil(N / 4)`` rows and a
   shortest-path diameter of approximately ``N / 4 + 2`` (e.g. 27 at N=100,
   52 at N=200).
5. **Linux interface-name compliance**: all port names (e.g. ``s200-eth5``)
   stay well within the 15-byte Linux ``IFNAMSIZ`` limit enforced by the
   ``mininet-ovs`` substrate driver.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from .model import HostNode, MeshLink, SwitchNode

GRID_WIDTH = 4
SUBNET_CIDR = "10.64.0.0/16"
H1_IPV4 = "10.64.0.1"
H2_IPV4 = "10.64.0.2"
H1_MAC = "02:00:00:00:00:01"
H2_MAC = "02:00:00:00:00:02"


class MeshTopology:
    """Deterministic 4-wide grid/ladder mesh with two endpoint hosts."""

    def __init__(
        self,
        n_switches: int,
        *,
        link_bandwidth_mbps: float = 100.0,
    ) -> None:
        if n_switches < 4:
            raise ValueError(
                f"n_switches must be an integer >= 4, got {n_switches!r}"
            )
        self.n_switches = n_switches
        self.link_bandwidth_mbps = link_bandwidth_mbps
        self.switches: dict[str, SwitchNode] = {}
        self._by_coord: dict[tuple[int, int], SwitchNode] = {}
        self.hosts: dict[str, HostNode] = {}
        self.links: list[MeshLink] = []
        # (node_name, port_number) -> (peer_node_name, peer_port_number)
        self.adjacency: dict[tuple[str, int], tuple[str, int]] = {}
        # frozenset({node_a, node_b}) -> MeshLink
        self._links_by_pair: dict[frozenset[str], MeshLink] = {}
        self._next_port: dict[str, int] = {}
        self._build()

    @property
    def num_rows(self) -> int:
        return (self.n_switches + GRID_WIDTH - 1) // GRID_WIDTH

    @property
    def last_row(self) -> int:
        return self.num_rows - 1

    @property
    def last_row_width(self) -> int:
        rem = self.n_switches % GRID_WIDTH
        return GRID_WIDTH if rem == 0 else rem

    def row_width(self, row: int) -> int:
        if row < 0 or row > self.last_row:
            raise ValueError(f"row {row} out of range [0, {self.last_row}]")
        if row < self.last_row:
            return GRID_WIDTH
        return self.last_row_width

    def switch_at(self, row: int, col: int) -> SwitchNode:
        return self._by_coord[(row, col)]

    def has_coord(self, row: int, col: int) -> bool:
        return (row, col) in self._by_coord

    def link_between(self, node_a: str, node_b: str) -> MeshLink:
        try:
            return self._links_by_pair[frozenset((node_a, node_b))]
        except KeyError as error:
            raise KeyError(f"no link between {node_a!r} and {node_b!r}") from error

    def port_toward(self, source: str, neighbor: str) -> int:
        link = self.link_between(source, neighbor)
        if link.a_node == source:
            return link.a_port
        return link.b_port

    def adapter_toward(self, source: str, neighbor: str) -> str:
        link = self.link_between(source, neighbor)
        if link.a_node == source:
            return link.a_adapter
        return link.b_adapter

    def switch_neighbors(self, switch: str) -> list[str]:
        neighbors: list[str] = []
        for (node, _port), (peer, _peer_port) in sorted(self.adjacency.items()):
            if node == switch and peer in self.switches:
                neighbors.append(peer)
        return neighbors

    def switch_links(self) -> list[MeshLink]:
        return [link for link in self.links if not link.host_side]

    # --------------------------------------------------------------- build
    def _alloc_port(self, switch_name: str) -> int:
        port = self._next_port.get(switch_name, 1)
        self._next_port[switch_name] = port + 1
        return port

    def _add_switch_link(self, a: SwitchNode, b: SwitchNode) -> None:
        if a.name == b.name:
            raise ValueError(f"cannot self-link {a.name!r}")
        pair = frozenset((a.name, b.name))
        if pair in self._links_by_pair:
            return
        a_port = self._alloc_port(a.name)
        b_port = self._alloc_port(b.name)
        a_adapter = f"{a.name}-eth{a_port}"
        b_adapter = f"{b.name}-eth{b_port}"
        link = MeshLink(
            name=f"{a.name}--{b.name}",
            a_node=a.name,
            a_port=a_port,
            a_adapter=a_adapter,
            b_node=b.name,
            b_port=b_port,
            b_adapter=b_adapter,
            bandwidth_mbps=self.link_bandwidth_mbps,
            host_side=False,
        )
        self.links.append(link)
        self._links_by_pair[pair] = link
        self.adjacency[(a.name, a_port)] = (b.name, b_port)
        self.adjacency[(b.name, b_port)] = (a.name, a_port)

    def _add_host(
        self,
        host_name: str,
        switch_name: str,
        ipv4: str,
        mac: str,
    ) -> None:
        sw_port = self._alloc_port(switch_name)
        host = HostNode(
            name=host_name,
            switch=switch_name,
            switch_port=sw_port,
            ipv4=ipv4,
            cidr=f"{ipv4}/16",
            mac=mac,
        )
        self.hosts[host_name] = host
        sw_adapter = f"{switch_name}-eth{sw_port}"
        link = MeshLink(
            name=f"{host_name}--{switch_name}",
            a_node=host_name,
            a_port=0,
            a_adapter=host.adapter,
            b_node=switch_name,
            b_port=sw_port,
            b_adapter=sw_adapter,
            bandwidth_mbps=self.link_bandwidth_mbps,
            host_side=True,
        )
        self.links.append(link)
        self._links_by_pair[frozenset((host_name, switch_name))] = link
        self.adjacency[(switch_name, sw_port)] = (host_name, 0)
        self.adjacency[(host_name, 0)] = (switch_name, sw_port)

    def _build(self) -> None:
        for index in range(self.n_switches):
            row, col = divmod(index, GRID_WIDTH)
            node = SwitchNode(
                name=f"s{index + 1}",
                index=index,
                row=row,
                col=col,
            )
            self.switches[node.name] = node
            self._by_coord[(row, col)] = node

        # 1. Horizontal links across each row.
        for row in range(self.num_rows):
            width = self.row_width(row)
            for col in range(width - 1):
                self._add_switch_link(
                    self.switch_at(row, col),
                    self.switch_at(row, col + 1),
                )
        if self.num_rows == 1:
            # N == 4: close the single row into a 4-cycle.
            self._add_switch_link(self.switch_at(0, 0), self.switch_at(0, 3))

        # 2. Vertical links between adjacent rows.
        for row in range(self.last_row):
            next_width = self.row_width(row + 1)
            for col in range(next_width):
                self._add_switch_link(
                    self.switch_at(row, col),
                    self.switch_at(row + 1, col),
                )

        # 3. Partial last-row closure so every link belongs to a cycle.
        rem = self.last_row_width
        if self.last_row >= 1 and rem < GRID_WIDTH:
            if rem == 1:
                # Attach the singleton tail node into column 1 as well.
                self._add_switch_link(
                    self.switch_at(self.last_row - 1, 1),
                    self.switch_at(self.last_row, 0),
                )
            if self.last_row == 1:
                # N in {5, 6, 7}: row 0 is the only full row, so close (0, 3)
                # into the tail of row 1 to keep (0, 3) degree >= 2.
                self._add_switch_link(
                    self.switch_at(0, 3),
                    self.switch_at(1, rem - 1),
                )

        # 4. Endpoint hosts h1 (at s1) and h2 (at sN).
        first_switch = "s1"
        last_switch = f"s{self.n_switches}"
        self._add_host("h1", first_switch, H1_IPV4, H1_MAC)
        self._add_host("h2", last_switch, H2_IPV4, H2_MAC)

    # ----------------------------------------------------- graph invariants
    def shortest_distances(
        self,
        start: str,
        *,
        excluded_links: set[str] | None = None,
    ) -> dict[str, int]:
        """BFS hop distances over switch-to-switch links from ``start``."""
        blocked = excluded_links or set()
        distances = {start: 0}
        queue: deque[str] = deque([start])
        while queue:
            current = queue.popleft()
            for neighbor in self.switch_neighbors(current):
                if neighbor in distances:
                    continue
                link = self.link_between(current, neighbor)
                if link.name in blocked:
                    continue
                distances[neighbor] = distances[current] + 1
                queue.append(neighbor)
        return distances

    def diameter(self) -> int:
        """Longest shortest-path hop count between any pair of switches."""
        best = 0
        for name in self.switches:
            dists = self.shortest_distances(name)
            if len(dists) != self.n_switches:
                raise RuntimeError("mesh switch graph is disconnected")
            best = max(best, max(dists.values()))
        return best

    # ---------------------------------------------------- mininet-ai YAML emit
    def switch_ports(self, switch_name: str) -> list[dict[str, Any]]:
        ports = sorted(
            port for (node, port) in self.adjacency if node == switch_name
        )
        return [
            {"name": f"{switch_name}-eth{port}", "number": port}
            for port in ports
        ]

    def topology_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = [
            {"name": "network", "kind": "network"}
        ]
        for host_name in ("h1", "h2"):
            host = self.hosts[host_name]
            resources.append(
                {
                    "name": host.name,
                    "kind": "host",
                    "parent": "network",
                    "interfaces": [
                        {
                            "name": host.adapter,
                            "ipv4": host.cidr,
                            "mac": host.mac,
                        }
                    ],
                }
            )
        for index in range(1, self.n_switches + 1):
            name = f"s{index}"
            resources.append(
                {
                    "name": name,
                    "kind": "switch",
                    "parent": "network",
                    "failMode": "secure",
                    "datapath": "kernel",
                    "protocols": ["OpenFlow13"],
                    "ports": self.switch_ports(name),
                }
            )
        return resources

    def topology_links(self) -> list[dict[str, Any]]:
        return [
            {
                "name": link.name,
                "endpoints": [
                    {"node": link.a_node, "adapter": link.a_adapter},
                    {"node": link.b_node, "adapter": link.b_adapter},
                ],
                "bandwidth": link.bandwidth_mbps,
            }
            for link in self.links
        ]


def build_mesh(
    n_switches: int,
    *,
    link_bandwidth_mbps: float = 100.0,
) -> MeshTopology:
    """Construct the deterministic 4-wide grid/ladder mesh for ``n_switches``."""
    return MeshTopology(
        n_switches=n_switches,
        link_bandwidth_mbps=link_bandwidth_mbps,
    )
