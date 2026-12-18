"""Candidate (shortest) path enumeration for the fat-tree.

For two hosts behind different access switches in different pods, every core
switch defines exactly one shortest path; the candidate set size is
``k^2/4`` (25 at k=10). Same-pod pairs enumerate over the pod's ``k/2``
aggregation switches. Host links are excluded from path cost links because
their load does not depend on routing decisions.
"""

from __future__ import annotations

from .model import CandidatePath, Hop, direction_key
from .topology import FatTree


def _egress_key(tree: FatTree, hop: Hop) -> str | None:
    """Directional link key for a hop's egress side, or None for host ports."""
    peer = tree.adjacency.get((hop.switch, hop.out_port))
    if peer is None or peer[0].startswith("h"):
        return None
    return direction_key(hop.switch, hop.out_port, peer[0], peer[1])


def _reverse_tree_hop(tree: FatTree, hop: Hop) -> Hop:
    return Hop(hop.switch, hop.out_port, hop.in_port)


def _path(
    tree: FatTree,
    src: str,
    dst: str,
    tag: str,
    forward_hops: tuple[Hop, ...],
) -> CandidatePath:
    reverse_hops = tuple(
        _reverse_tree_hop(tree, hop) for hop in reversed(forward_hops)
    )
    forward_links = tuple(
        key
        for hop in forward_hops
        if (key := _egress_key(tree, hop)) is not None
    )
    reverse_links = tuple(
        key
        for hop in reverse_hops
        if (key := _egress_key(tree, hop)) is not None
    )
    return CandidatePath(
        path_id=f"{src}>{dst}|{tag}",
        src_host=src,
        dst_host=dst,
        forward=forward_hops,
        reverse=reverse_hops,
        forward_links=forward_links,
        reverse_links=reverse_links,
    )


def candidate_paths(tree: FatTree, src: str, dst: str) -> list[CandidatePath]:
    """All shortest paths between two hosts, deterministically ordered."""
    if src == dst:
        raise ValueError("source and destination must differ")
    source = tree.hosts[src]
    target = tree.hosts[dst]
    half = tree.half
    src_host_port = half + 1 + source.host_index
    dst_host_port = half + 1 + target.host_index

    if source.access == target.access:
        hop = Hop(source.access, src_host_port, dst_host_port)
        return [_path(tree, src, dst, "local", (hop,))]

    if source.pod == target.pod:
        paths = []
        for agg_index in range(half):
            agg = tree.agg_name(source.pod, agg_index)
            hops = (
                Hop(source.access, src_host_port, agg_index + 1),
                Hop(agg, source.access_index + 1, target.access_index + 1),
                Hop(target.access, agg_index + 1, dst_host_port),
            )
            paths.append(_path(tree, src, dst, agg, hops))
        return paths

    paths = []
    for core in range(half * half):
        group = core // half
        offset = core % half
        agg_source = tree.agg_name(source.pod, group)
        agg_target = tree.agg_name(target.pod, group)
        core_name = tree.core_name(core)
        hops = (
            Hop(source.access, src_host_port, group + 1),
            Hop(agg_source, source.access_index + 1, half + offset + 1),
            Hop(core_name, source.pod + 1, target.pod + 1),
            Hop(agg_target, half + offset + 1, target.access_index + 1),
            Hop(target.access, group + 1, dst_host_port),
        )
        paths.append(_path(tree, src, dst, core_name, hops))
    return paths


def paths_by_pair(tree: FatTree, src: str, dst: str) -> dict[str, CandidatePath]:
    return {path.path_id: path for path in candidate_paths(tree, src, dst)}
