"""k-ary fat-tree construction used by the adaptive-routing experiment.

Standard full-bisection construction with k-port switches:

- ``k`` pods; each pod has ``k/2`` aggregation and ``k/2`` access switches;
  each access switch hosts ``k/2`` servers (``k^2/4`` hosts per pod).
- ``k^2/4`` core switches. Core ``c`` has ``group = c // (k/2)`` and
  ``offset = c % (k/2)``: in every pod it connects to the aggregation switch
  ``group``, and in that aggregation switch it occupies uplink port ``offset``.

Totals: core ``k^2/4`` + aggregation ``k^2/2`` + access ``k^2/2`` =
``5k^2/4`` switches and ``k^3/4`` hosts. For k=10 that is 125 switches and
250 hosts; for k=8, 80 switches and 128 hosts.

Port scheme (1-based, every switch uses exactly ``k`` ports):

- access (pod p, index e): port ``a+1`` -> aggregation (p, a);
  port ``k/2+1+h`` -> host h of this access switch.
- aggregation (pod p, index a): port ``e+1`` -> access (p, e);
  port ``k/2+1+u`` -> core ``a*k/2+u`` (uses core ``k^2/4`` uplinks/agg).
- core c: port ``p+1`` -> aggregation (p, c // k/2).
"""

from __future__ import annotations

from .model import HostInfo, LinkInfo, SwitchInfo


def _adapter(node: str, port: int) -> str:
    return f"{node}-eth{port}" if node[0] in "ace" else f"{node}-eth0"


class FatTree:
    def __init__(self, k: int, link_bandwidth_mbps: float = 100.0) -> None:
        if k < 4 or k % 2:
            raise ValueError(f"k must be an even integer >= 4, got {k!r}")
        self.k = k
        self.link_bandwidth = link_bandwidth_mbps
        self.switches: dict[str, SwitchInfo] = {}
        self.hosts: dict[str, HostInfo] = {}
        self.links: list[LinkInfo] = []
        # (node, port) -> (peer node, peer port); covers switch-switch and
        # switch-host ports.
        self.adjacency: dict[tuple[str, int], tuple[str, int]] = {}
        self.host_interface_port: dict[str, int] = {}
        self._build()

    @property
    def half(self) -> int:
        return self.k // 2

    @property
    def pods(self) -> int:
        return self.k

    @property
    def capacity_mbps(self) -> float:
        return self.link_bandwidth

    # ------------------------------------------------------------------ names
    def agg_name(self, pod: int, index: int) -> str:
        return f"a{pod * self.half + index + 1}"

    def access_name(self, pod: int, index: int) -> str:
        return f"e{pod * self.half + index + 1}"

    def core_name(self, core: int) -> str:
        return f"c{core + 1}"

    def host_global_index(self, pod: int, access_index: int, host_index: int) -> int:
        per_pod = self.half * self.half
        return pod * per_pod + access_index * self.half + host_index

    def host_name(self, pod: int, access_index: int, host_index: int) -> str:
        return f"h{self.host_global_index(pod, access_index, host_index) + 1}"

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        half = self.half
        for core in range(half * half):
            info = SwitchInfo(self.core_name(core), "core", None, core)
            self.switches[info.name] = info
        for pod in range(self.pods):
            for index in range(half):
                for factory, layer in (
                    (self.agg_name, "aggregation"),
                    (self.access_name, "access"),
                ):
                    info = SwitchInfo(factory(pod, index), layer, pod, index)
                    self.switches[info.name] = info
        for pod in range(self.pods):
            for access_index in range(half):
                for host_index in range(half):
                    global_index = self.host_global_index(
                        pod, access_index, host_index
                    )
                    name = f"h{global_index + 1}"
                    octet_a = global_index // 254
                    octet_b = global_index % 254 + 1
                    info = HostInfo(
                        name=name,
                        pod=pod,
                        access=self.access_name(pod, access_index),
                        access_index=access_index,
                        host_index=host_index,
                        ipv4=f"10.64.{octet_a}.{octet_b}",
                        mac=f"02:{global_index >> 8:02x}:{global_index & 0xFF:02x}:00:00:00",
                    )
                    self.hosts[name] = info
        # Links: access <-> aggregation (within pod).
        for pod in range(self.pods):
            for a in range(half):
                for e in range(half):
                    access = self.access_name(pod, e)
                    agg = self.agg_name(pod, a)
                    self._link(access, a + 1, agg, e + 1)
        # Links: aggregation <-> core.
        for pod in range(self.pods):
            for a in range(half):
                agg = self.agg_name(pod, a)
                for u in range(half):
                    core = a * half + u
                    self._link(agg, half + u + 1, self.core_name(core), pod + 1)
        # Links: access <-> host.
        for pod in range(self.pods):
            for e in range(half):
                access = self.access_name(pod, e)
                for h in range(half):
                    host = self.host_name(pod, e, h)
                    self._link(access, half + h + 1, host, 1, host_side=True)

    def _link(
        self,
        node_a: str,
        port_a: int,
        node_b: str,
        port_b: int,
        host_side: bool = False,
    ) -> None:
        if host_side:
            a_adapter, b_adapter = _adapter(node_a, port_a), f"{node_b}-eth0"
            self.host_interface_port[node_b] = port_a
        else:
            a_adapter, b_adapter = _adapter(node_a, port_a), _adapter(node_b, port_b)
        self.links.append(
            LinkInfo(
                name=f"{node_a}{port_a}--{node_b}{port_b}",
                a_node=node_a,
                a_adapter=a_adapter,
                b_node=node_b,
                b_adapter=b_adapter,
                bandwidth_mbps=self.link_bandwidth,
            )
        )
        self.adjacency[(node_a, port_a)] = (node_b, port_b)
        self.adjacency[(node_b, port_b)] = (node_a, port_a)

    # ------------------------------------------------------------ validation
    def port_usage(self) -> dict[str, set[int]]:
        usage: dict[str, set[int]] = {}
        for (node, port) in self.adjacency:
            usage.setdefault(node, set()).add(port)
        return usage

    # ------------------------------------------------------------- YAML emit
    def topology_resources(self) -> list[dict]:
        """Declaration of network + switches for a mininet-ai experiment."""
        resources: list[dict] = [
            {"name": "network", "kind": "network"},
        ]
        for host in sorted(self.hosts.values(), key=lambda item: item.name):
            resources.append(
                {
                    "name": host.name,
                    "kind": "host",
                    "parent": "network",
                    "interfaces": [
                        {
                            "name": f"{host.name}-eth0",
                            "ipv4": host.ipv4_cidr,
                            "mac": host.mac,
                        }
                    ],
                }
            )
        for info in sorted(
            (item for item in self.switches.values() if item.layer == "access"),
            key=lambda item: item.name,
        ):
            resources.append(self._switch_resource(info))
        for info in sorted(
            (item for item in self.switches.values() if item.layer == "aggregation"),
            key=lambda item: item.name,
        ):
            resources.append(self._switch_resource(info))
        for info in sorted(
            (item for item in self.switches.values() if item.layer == "core"),
            key=lambda item: item.name,
        ):
            resources.append(self._switch_resource(info))
        return resources

    def _switch_resource(self, info: SwitchInfo) -> dict:
        used = sorted(self.adjacency_port_numbers(info.name))
        return {
            "name": info.name,
            "kind": "switch",
            "parent": "network",
            "failMode": "secure",
            "datapath": "kernel",
            "protocols": ["OpenFlow13"],
            "ports": [{"name": _adapter(info.name, port), "number": port} for port in used],
        }

    def adjacency_port_numbers(self, node: str) -> list[int]:
        return sorted({port for (name, port) in self.adjacency if name == node})

    def topology_links(self) -> list[dict]:
        links = []
        for link in self.links:
            a = link.a_node
            b = link.b_node
            links.append(
                {
                    "name": link.name,
                    "endpoints": [
                        {"node": a, "adapter": link.a_adapter},
                        {"node": b, "adapter": link.b_adapter},
                    ],
                    "bandwidth": link.bandwidth_mbps,
                }
            )
        return links


def build_fat_tree(k: int, link_bandwidth_mbps: float = 100.0) -> FatTree:
    return FatTree(k=k, link_bandwidth_mbps=link_bandwidth_mbps)
