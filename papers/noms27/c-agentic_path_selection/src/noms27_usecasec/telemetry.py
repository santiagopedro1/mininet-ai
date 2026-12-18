"""Link utilization measured from OVS port counters.

The meter samples ``ovs-ofctl -O OpenFlow13 dump-ports <bridge>`` repeatedly,
diffs counters over the wall-clock interval, and produces directional Mbps
rates keyed exactly like ``model.direction_key`` so strategies, telemetry, and
the agentic digest share one representation.

``ovs-ofctl`` renders port stats differently across OpenFlow versions and OVS
releases (``rx-packets:12``, ``rx_packets=12``, ``rx pkts=12, bytes=34``), so
the parser accepts all of them. The meter then publishes a health record and a
trial is *blind* when sampling produced either no recognizable counters or no
inter-switch hop whose OpenFlow port number the model also uses. Blind runs
must not be scored: smoke-002 decided "load-aware" on an empty load map and
still reported clean numbers.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .model import TrafficState, direction_key
from .topology import FatTree

# Header of one port's stats block. Deliberately forgiving: no mandatory name
# group, no mandatory trailing colon, any capitalization.
_PORT_HEADER = re.compile(
    r"^\s*port\s+(\d+)\b", re.MULTILINE | re.IGNORECASE
)
# Counter fields, either direction-qualified ("rx-packets:1", "rx pkts=1",
# "rx_bytes=1") or bare ("bytes=34") and inheriting the last direction seen.
# The bare alternative refuses to match inside "1_to_64_packets=" or
# "broadcast_packets=" via the lookbehind.
_COUNTER = re.compile(
    r"(rx|tx)[-_ ]?(packets|pkts|bytes)\s*[:=]\s*(\d+)"
    r"|(?<![\w._-])(packets|pkts|bytes)\s*[:=]\s*(\d+)",
    re.IGNORECASE,
)
_KIND = {"packets": "packets", "pkts": "packets", "bytes": "bytes"}


@dataclass(frozen=True)
class PortCounters:
    rx_packets: int = 0
    rx_bytes: int = 0
    tx_packets: int = 0
    tx_bytes: int = 0


@dataclass
class MeterHealth:
    """What the meter actually managed to read, so blindness stays visible."""

    samples: int = 0
    bridges: int = 0
    ports_parsed: int = 0
    counter_fields: int = 0
    hops_expected: int = 0
    hops_seen: int = 0
    raw_capture: str | None = None

    @property
    def blind(self) -> bool:
        """True when sampling ran but produced no usable per-link load.

        Two distinct failures land here: an unrecognized ``dump-ports``
        dialect (no counter fields), and counters that parse but whose OpenFlow
        port numbers do not line up with the topology model (no hops seen).
        Either way an arm that decides on load is deciding on nothing.
        """
        return self.samples > 0 and (
            self.counter_fields == 0 or self.hops_seen == 0
        )

    def as_dict(self) -> dict:
        return {
            "samples": self.samples,
            "bridges": self.bridges,
            "portsParsed": self.ports_parsed,
            "counterFields": self.counter_fields,
            "hopsExpected": self.hops_expected,
            "hopsSeen": self.hops_seen,
            "blind": self.blind,
            "rawCapture": self.raw_capture,
        }


def parse_dump_ports(text: str) -> dict[int, PortCounters]:
    """Parse ``ovs-ofctl dump-ports`` output into per-port counters."""
    ports: dict[int, PortCounters] = {}
    headers = list(_PORT_HEADER.finditer(text))
    for position, header in enumerate(headers):
        end = (
            headers[position + 1].start()
            if position + 1 < len(headers)
            else len(text)
        )
        values: dict[str, int] = {}
        direction: str | None = None
        for match in _COUNTER.finditer(text[header.end() : end]):
            qualified = match.group(1) is not None
            if qualified:
                direction = match.group(1).lower()
                kind, value = match.group(2), match.group(3)
            else:
                if direction is None:
                    continue  # a bare field before any rx/tx marker is guesswork
                kind, value = match.group(4), match.group(5)
            values[f"{direction}_{_KIND[kind.lower()]}"] = int(value)
        if values:
            # A block with no recognized counters is an unrecognized dialect,
            # not an idle link: reporting zeros here would fake telemetry.
            ports[int(header.group(1))] = PortCounters(
                rx_packets=values.get("rx_packets", 0),
                rx_bytes=values.get("rx_bytes", 0),
                tx_packets=values.get("tx_packets", 0),
                tx_bytes=values.get("tx_bytes", 0),
            )
    return ports


def counted_fields(text: str) -> int:
    """How many counter fields the parser recognizes in a stats block."""
    return len(_COUNTER.findall(text))


def diff_counters(
    before: Mapping[int, PortCounters],
    after: Mapping[int, PortCounters],
    elapsed_seconds: float,
) -> dict[int, PortCounters]:
    if elapsed_seconds <= 0:
        raise ValueError("elapsed_seconds must be positive")
    rates: dict[int, PortCounters] = {}
    for port in after:
        previous = before.get(port, PortCounters())
        current = after[port]
        rates[port] = PortCounters(
            rx_packets=(current.rx_packets - previous.rx_packets) / elapsed_seconds,
            rx_bytes=(current.rx_bytes - previous.rx_bytes) / elapsed_seconds,
            tx_packets=(current.tx_packets - previous.tx_packets) / elapsed_seconds,
            tx_bytes=(current.tx_bytes - previous.tx_bytes) / elapsed_seconds,
        )
    return rates


def inter_switch_hops(
    tree: FatTree,
) -> list[tuple[tuple[str, int], tuple[str, int]]]:
    """Directed inter-switch hops: ``((egress switch, port), (peer, port))``.

    Host-facing ports are excluded, since only fabric links can saturate. Both
    the load map and the health check use this one definition so they can not
    drift apart.
    """
    return [
        ((node, port), (peer, peer_port))
        for (node, port), (peer, peer_port) in tree.adjacency.items()
        if not node.startswith("h") and not peer.startswith("h")
    ]


def link_load_mbps(
    tree: FatTree,
    rates: Mapping[str, Mapping[int, PortCounters]],
) -> dict[str, float]:
    """Directional Mbps for every inter-switch link from per-bridge rates.

    ``rates`` maps bridge name -> port number -> per-second counters.
    Direction A:a -> B:b takes A's egress (tx) rate.
    """
    load: dict[str, float] = {}
    for (node, port), (peer, peer_port) in inter_switch_hops(tree):
        counters = rates.get(node, {}).get(port)
        if counters is None:
            continue
        load[direction_key(node, port, peer, peer_port)] = counters.tx_bytes * 8 / 1e6
    return load


class LinkLoadMeter:
    """Utilization meter over repeated samples of a live OVS deployment."""

    def __init__(
        self,
        tree: FatTree,
        run_command: Callable[..., str],
        clock: Callable[[], float] = monotonic,
        capture_path: Path | None = None,
    ) -> None:
        self._tree = tree
        self._run_command = run_command
        self._clock = clock
        self._capture_path = capture_path
        self._captured = False
        self._samples: list[tuple[float, dict[str, dict[int, PortCounters]]]] = []
        self.health = MeterHealth()
        self._hops = inter_switch_hops(tree)
        self.health.hops_expected = len(self._hops)

    def _read_bridge(self, bridge: str) -> tuple[dict[int, PortCounters], int]:
        text = self._run_command(
            "ovs-ofctl", "-O", "OpenFlow13", "dump-ports", bridge
        )
        if not self._captured and self._capture_path is not None:
            # Pin the exact dialect this OVS emits: the offline fixtures can
            # never prove the parser matches the real tool.
            self._captured = True
            self.health.raw_capture = str(self._capture_path)
            self._capture_path.parent.mkdir(parents=True, exist_ok=True)
            self._capture_path.write_text(f"### {bridge}\n{text}\n")
        return parse_dump_ports(text), counted_fields(text)

    def sample(self) -> float:
        tick = self._clock()
        # Exactly the bridges whose egress ports the load map will read, so
        # "what we query" and "what we score" cannot drift apart.
        bridges = sorted({node for (node, _port), _peer in self._hops})
        snapshot: dict[str, dict[int, PortCounters]] = {}
        ports = fields = 0
        for bridge in bridges:
            counters, recognized = self._read_bridge(bridge)
            snapshot[bridge] = counters
            ports += len(counters)
            fields += recognized
        self._samples.append((tick, snapshot))
        self.health.samples = len(self._samples)
        self.health.bridges = len(bridges)
        self.health.ports_parsed = ports
        self.health.counter_fields = fields
        # Counters that parse but sit on port numbers the model never asks for
        # are just as useless as counters that fail to parse.
        self.health.hops_seen = sum(
            1
            for (node, port), _peer in self._hops
            if port in snapshot.get(node, {})
        )
        return tick

    def traffic_state(self, window_seconds: float = 10.0) -> TrafficState:
        """Directional Mbps over the window ending at the newest sample."""
        if not self._samples:
            self.sample()
        latest_tick, latest = self._samples[-1]
        baseline_tick, baseline = self._samples[0]
        for tick, sample in self._samples:
            if latest_tick - tick >= window_seconds:
                baseline_tick, baseline = tick, sample
        elapsed = max(latest_tick - baseline_tick, 1e-6)
        rates = {
            bridge: diff_counters(baseline.get(bridge, {}), counters, elapsed)
            for bridge, counters in latest.items()
        }
        return TrafficState(
            link_load_mbps=link_load_mbps(self._tree, rates),
            capacity_mbps=self._tree.capacity_mbps,
        )

    def prune(self, keep_seconds: float = 120.0) -> None:
        if not self._samples:
            return
        newest = self._samples[-1][0]
        self._samples = [
            sample for sample in self._samples if newest - sample[0] <= keep_seconds
        ]

    @property
    def samples_taken(self) -> int:
        """Number of samples backing the current diff; 1 means no deltas yet."""
        return len(self._samples)
