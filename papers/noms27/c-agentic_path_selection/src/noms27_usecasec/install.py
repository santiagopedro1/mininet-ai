"""OpenFlow rule construction shared by every adaptive arm and the agent.

One flow entry per (flow, direction, hop). The match pins the flow by ingress
port, receiver MAC, IPs, and UDP port (`tp_dst` forward, `tp_src` reverse, so
return traffic such as iperf acks is covered too); the write is always
``ovs-ofctl add-flow`` on the bridge. Cookies encode (flow index, direction)
so a whole flow can be removed with one cookie match on every bridge.
"""

from __future__ import annotations

from .model import CandidatePath, FlowSpec
from .topology import FatTree

COOKIE_BASE = 0x43000000
OVS_OFCTL = ("ovs-ofctl", "-O", "OpenFlow13")


def flow_cookie(flow: FlowSpec, reverse: bool = False) -> str:
    index = int(flow.flow_id[1:])
    return hex(COOKIE_BASE + (index << 1) + (1 if reverse else 0))


def _match(
    in_port: int,
    flow: FlowSpec,
    hosts: dict,
    reverse: bool,
) -> str:
    sender = hosts[flow.sender]
    receiver = hosts[flow.receiver]
    src, dst = (receiver, sender) if reverse else (sender, receiver)
    # iperf's port is the UDP *destination* forward, but the UDP *source* in
    # reverse: acks and the server report leave the server on port 5201 bound
    # for the client's ephemeral port. Matching tp_dst there never fires, which
    # is what made every live client report "did not receive ack of last
    # datagram" and swallowed the server report.
    port_field = "tp_src" if reverse else "tp_dst"
    return (
        f"in_port={in_port},ip,udp,"
        f"dl_dst={dst.mac},nw_src={src.ipv4},nw_dst={dst.ipv4},"
        f"{port_field}={flow.port}"
    )


def flow_rule(
    tree: FatTree,
    flow: FlowSpec,
    path: CandidatePath,
    reverse: bool = False,
) -> list[tuple[str, str]]:
    """Return (bridge, rule-text) pairs for one direction of a path."""
    hosts = tree.hosts
    hops = path.reverse if reverse else path.forward
    cookie = flow_cookie(flow, reverse)
    rules: list[tuple[str, str]] = []
    for hop in hops:
        match = _match(hop.in_port, flow, hosts, reverse)
        rules.append(
            (
                hop.switch,
                f"cookie={cookie},table=0,priority=100,{match},"
                f"actions=output:{hop.out_port}",
            )
        )
    return rules


def install_commands(
    tree: FatTree, flow: FlowSpec, path: CandidatePath
) -> list[tuple[str, ...]]:
    """argv tuples for installing both directions of a selected path."""
    argv: list[tuple[str, ...]] = []
    for reverse in (False, True):
        for bridge, rule in flow_rule(tree, flow, path, reverse):
            argv.append((*OVS_OFCTL, "add-flow", bridge, rule))
    return argv


def remove_commands(
    tree: FatTree, flow: FlowSpec, path: CandidatePath
) -> list[tuple[str, ...]]:
    """Delete both direction entries a flow owns along its installed path."""
    argv = []
    for reverse in (False, True):
        cookie = flow_cookie(flow, reverse)
        hops = path.reverse if reverse else path.forward
        for hop in hops:
            argv.append(
                (*OVS_OFCTL, "del-flows", hop.switch, f"cookie={cookie}/-1")
            )
    return argv
