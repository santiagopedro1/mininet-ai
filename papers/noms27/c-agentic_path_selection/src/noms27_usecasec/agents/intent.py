"""Candidate-path intent for the Agentic Path Selection arm.

Upon each new flow arrival, the Global Coordinator receives the flow tuple, the
precomputed candidate-path set, and measured link occupancy telemetry, and
returns one closed-set ``pathId``; a trusted runner-side capability installs
that path on the switches along the route.
"""

from __future__ import annotations

import json
from typing import Any

from ..model import CandidatePath, FlowSpec, TrafficState
from ..topology import FatTree

PATH_SELECTION_API_VERSION = "mininet-ai/path-selection-intent/v1alpha1"

INSTRUCTIONS = (
    "You are a network path selector. Choose exactly one candidate path for the "
    "new flow. Minimize the predicted peak utilization of the chosen path: the "
    "predictedPeakUtilization value is the maximum utilization any forward link "
    "would carry after this flow is added, using the supplied measured "
    "telemetry. Prefer the candidate with the lowest predictedPeakUtilization. "
    "On a tie, prefer the lower observedPeakUtilization, then the "
    "lexicographically smallest pathId. Never invent a pathId, switch, port, or "
    "link. Return exactly one choice from the supplied choices."
)

AGENTIC_INSTRUCTIONS = (
    INSTRUCTIONS
    + " Reason from the supplied candidates and telemetry only. Do not use shell "
    "commands, delegate, or invent observations. Return a structured "
    "AgentResponse with a non-empty message and exactly one proposal: "
    "capability openflow.path.install, target network, arguments {flowId, "
    "pathId}. Use the supplied flowId and one supplied pathId only."
)


def predicted_peak(
    flow: FlowSpec,
    path: CandidatePath,
    state: TrafficState,
) -> float:
    """Max forward-link utilization after admitting ``flow`` on ``path``."""
    return max(
        (
            (state.link_load_mbps.get(link, 0.0) + flow.rate_mbps)
            / state.capacity_mbps
            for link in path.forward_links
        ),
        default=0.0,
    )


def candidate_payloads(
    flow: FlowSpec,
    candidates: list[CandidatePath],
    state: TrafficState,
    tree: FatTree,
) -> list[dict[str, Any]]:
    """Compact, ordered candidate records for the model-facing intent."""
    del tree
    payloads = []
    for path in candidates:
        switches = [hop.switch for hop in path.forward]
        payloads.append(
            {
                "pathId": path.path_id,
                "switches": switches,
                "hopCount": len(path.forward),
                "observedPeakUtilization": round(
                    state.max_utilization(path.forward_links), 6
                ),
                "predictedPeakUtilization": round(predicted_peak(flow, path, state), 6),
                "forwardLinkCount": len(path.forward_links),
            }
        )
    return payloads


def build_path_intent(
    flow: FlowSpec,
    candidates: list[CandidatePath],
    state: TrafficState,
    tree: FatTree,
    *,
    telemetry_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One JSON-serializable flow-arrival intent for the Global Coordinator."""
    payloads = candidate_payloads(flow, candidates, state, tree)
    observed = [item["observedPeakUtilization"] for item in payloads]
    return {
        "apiVersion": PATH_SELECTION_API_VERSION,
        "flow": {
            "flowId": flow.flow_id,
            "sender": flow.sender,
            "receiver": flow.receiver,
            "rateMbps": flow.rate_mbps,
        },
        "candidates": payloads,
        "telemetry": {
            "capacityMbps": state.capacity_mbps,
            "activeLinks": len(state.link_load_mbps),
            "maxObservedUtilization": round(max(observed, default=0.0), 6),
            **(telemetry_meta or {}),
        },
        "requiredOutput": {
            "proposalCount": 1,
            "capability": "openflow.path.install",
            "target": "network",
            "arguments": {"flowId": flow.flow_id, "pathId": "<one candidate pathId>"},
        },
        "instruction": INSTRUCTIONS,
    }


def encode_intent(intent: dict[str, Any]) -> str:
    return json.dumps(intent, sort_keys=True, separators=(",", ":"))


def decode_intent(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("path-selection intent must be a JSON object")
    if value.get("apiVersion") != PATH_SELECTION_API_VERSION:
        raise ValueError("unsupported path-selection intent version")
    return value


def parse_path_choice(
    response: Any,
    *,
    expected_flow_id: str,
    candidates: list[CandidatePath],
) -> str:
    """Validate exactly one closed-set path proposal and return its pathId."""
    proposals = getattr(response, "proposals", None)
    if proposals is None:
        raise ValueError("agent response has no proposals")
    if len(proposals) != 1:
        raise ValueError(
            f"agent must return exactly one proposal, got {len(proposals)}"
        )
    proposal = proposals[0]
    if getattr(proposal, "capability", None) != "openflow.path.install":
        raise ValueError(
            f"agent proposed {getattr(proposal, 'capability', None)!r}, "
            "expected 'openflow.path.install'"
        )
    if getattr(proposal, "target", None) != "network":
        raise ValueError(
            f"agent proposed target {getattr(proposal, 'target', None)!r}, "
            "expected 'network'"
        )
    arguments = getattr(proposal, "arguments", None) or {}
    flow_id = arguments.get("flowId")
    path_id = arguments.get("pathId")
    if flow_id != expected_flow_id:
        raise ValueError(
            f"agent proposed flowId {flow_id!r}, expected {expected_flow_id!r}"
        )
    known = {path.path_id for path in candidates}
    if path_id not in known:
        raise ValueError(f"agent proposed unknown pathId {path_id!r}")
    return str(path_id)
