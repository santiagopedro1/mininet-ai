"""Baseline path-selection strategies for Use Case C (Shortest Path and ECMP).

Both telemetry-oblivious baselines receive the same seeded traffic matrix and
identical candidate-path set as the Agentic Path Selection arm.
"""

from __future__ import annotations

import zlib
from typing import Protocol

from ..model import CandidatePath, FlowSpec, TrafficState, merge_load


class PathSelector(Protocol):
    """Per-flow path chooser invoked at flow arrival."""

    name: str

    def select(
        self,
        flow: FlowSpec,
        candidates: list[CandidatePath],
        state: TrafficState,
    ) -> CandidatePath: ...


class ShortestPathSelector:
    """Deterministic lowest-index shortest path (paper baseline)."""

    name = "shortest-path"

    def select(
        self,
        flow: FlowSpec,
        candidates: list[CandidatePath],
        state: TrafficState,
    ) -> CandidatePath:
        del flow, state
        return min(candidates, key=lambda path: path.path_id)


class EcmpSelector:
    """Flow-hash equal-cost selection (paper baseline).

    A deterministic hash of the flow key picks one equal-cost path, which is
    statistically equivalent to per-flow ECMP hashing in the fabric.
    """

    name = "ecmp"

    def select(
        self,
        flow: FlowSpec,
        candidates: list[CandidatePath],
        state: TrafficState,
    ) -> CandidatePath:
        del state
        digest = zlib.crc32(
            f"{flow.flow_id}:{flow.sender}:{flow.receiver}".encode()
        )
        return candidates[digest % len(candidates)]


def apply_assignment(
    link_load: dict[str, float],
    assignment: dict[str, tuple[FlowSpec, CandidatePath]],
) -> dict[str, float]:
    """Rebuild link load (Mbps) from a full flow->path assignment.

    Flows are unidirectional UDP, so only forward-path links are charged;
    this keeps the modeled load identical to what telemetry measures.
    """
    link_load.clear()
    for flow, path in assignment.values():
        merge_load(link_load, path.forward_links, flow.rate_mbps)
    return link_load
