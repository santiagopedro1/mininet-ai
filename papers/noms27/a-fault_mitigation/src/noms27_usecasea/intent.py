"""Event-scoped fault intents and prompts for Distributed vs Hierarchical mitigation.

Both architectures follow the paper's event-scoped activation contract
(``04-UseCases.tex``, §Fault Mitigation) and coordination semantics
(``03-Mininet-AI.tex``, §Workflow):

- **Distributed**: each link failure activates the adjacent switch agent
  ``switch-agent@s_u`` (mode ``distributed-initiator``), which inspects its
  local switch telemetry (``ovs.port-state``, ``openflow.flows``,
  ``topology.neighbors``), proposes its own ``openflow.flow.install`` detour
  rule, and delegates via a compiled ``peer`` edge to its topology neighbor
  ``switch-agent@s_v`` (mode ``distributed-peer``). ``switch-agent@s_v`` then
  independently inspects its own local telemetry and installs its reverse
  ``openflow.flow.install`` detour rule (2 LLM calls per fault).
- **Hierarchical**: each link failure activates ``global-agent`` with a
  fault-scoped local neighborhood summary (not global network state, keeping
  token usage independent of ``N`` up to 200 switches). The Global Agent makes
  1 coordinated LLM call per fault and emits two ``DelegationProposal`` entries
  over ``parent`` edges to the authorized child executors ``switch-agent@s_u``
  and ``switch-agent@s_v``, which enforce ``openflow.flow.install`` locally.
"""

from __future__ import annotations

import json
from typing import Any

from .model import EndpointRemediation, LinkFaultSpec
from .topology import MeshTopology

FAULT_INTENT_API_VERSION = "mininet-ai/fault-mitigation-intent/v1alpha1"

SWITCH_AGENT_DEPLOYMENT = "switch-agent"
GLOBAL_AGENT_DEPLOYMENT = "global-agent"
GLOBAL_AGENT_ID = GLOBAL_AGENT_DEPLOYMENT
FLOW_INSTALL_CAPABILITY = "openflow.flow.install"


def switch_agent_id(switch_name: str) -> str:
    return f"{SWITCH_AGENT_DEPLOYMENT}@{switch_name}"


DISTRIBUTED_SWITCH_INSTRUCTIONS = (
    "You are a local switch fault-mitigation agent in a distributed "
    "peer-to-peer coordination architecture. A physical link attached to your "
    "switch (targets[0]) has failed. Inspect your local switch observations "
    "(ovs.port-state, openflow.flows, topology.neighbors) and the fault event "
    "in intent. Select the active alternate neighbor port from candidateDetours "
    "whose port state is not down and install the priority-200 failover rule on "
    "targets[0] via capability 'openflow.flow.install' with arguments "
    "{cookie, table, priority, match, actions}. If intent.mode is "
    "'distributed-initiator' and peerDelegation is present, you MUST also "
    "include one DelegationProposal in delegations targeting "
    "peerDelegation.targetAgentId (an authorized peer in "
    "coordination.allowedDestinations) with id peerDelegation.delegationId and "
    "intent equal to peerDelegation.delegatedIntent verbatim. If intent.mode is "
    "'distributed-peer', return delegations: []. Return JSON matching "
    "AgentResponse only (never tool calls) with a concise non-empty message, "
    "sharedStateUpdates: [], and metadata: {}."
)

HIERARCHICAL_GLOBAL_INSTRUCTIONS = (
    "You are the Global Reasoning Agent in a hierarchical fault-mitigation "
    "architecture. A link failure has been reported between two adjacent "
    "switches. Coordinate end-to-end detour restoration across both endpoint "
    "switches without modifying the dataplane directly (proposals MUST be []). "
    "Emit two DelegationProposal entries in delegations—one for each endpoint "
    "in endpointRepairs—using targetAgentId from coordination.allowedDestinations "
    "(e.g. 'switch-agent@s1') and passing each endpoint's delegatedIntent JSON "
    "string verbatim as intent. Return JSON matching AgentResponse only with a "
    "coordinated summary in message, proposals: [], the two delegations, "
    "sharedStateUpdates: [], and metadata: {}."
)

HIERARCHICAL_SWITCH_INSTRUCTIONS = (
    "You are a local switch execution agent in a hierarchical fault-mitigation "
    "architecture. Execute the Global Agent's authorized OpenFlow detour "
    "proposal for targets[0] via capability 'openflow.flow.install'."
)


def _candidate_detours_for_endpoint(
    mesh: MeshTopology,
    repair: EndpointRemediation,
) -> list[dict[str, Any]]:
    """Local neighbor port candidates visible on ``repair.switch``."""
    candidates: list[dict[str, Any]] = []
    for neighbor in mesh.switch_neighbors(repair.switch):
        port = mesh.port_toward(repair.switch, neighbor)
        adapter = mesh.adapter_toward(repair.switch, neighbor)
        is_failed_peer = neighbor == repair.peer_switch
        is_recommended = neighbor == repair.detour_neighbor
        actions = (
            repair.rule.actions if is_recommended else f"output:{port}"
        )
        candidates.append(
            {
                "neighborSwitch": neighbor,
                "outPort": port,
                "adapter": adapter,
                "linkStatusHint": "down" if is_failed_peer else "up",
                "restoresCorridor": is_recommended,
                "proposalArguments": {
                    "cookie": repair.rule.cookie,
                    "table": repair.rule.table,
                    "priority": repair.rule.priority,
                    "match": dict(repair.rule.match),
                    "actions": actions,
                },
            }
        )
    return candidates


def build_distributed_endpoint_intent(
    mesh: MeshTopology,
    repair: EndpointRemediation,
    *,
    mode: str = "distributed-peer",
    peer_delegation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Event-scoped local fault payload delivered to one adjacent switch agent."""
    payload: dict[str, Any] = {
        "apiVersion": FAULT_INTENT_API_VERSION,
        "mode": mode,
        "faultId": repair.fault_id,
        "failedLink": repair.link_name,
        "switch": repair.switch,
        "downPort": repair.down_port,
        "downAdapter": repair.down_adapter,
        "peerSwitch": repair.peer_switch,
        "affectedFlow": {
            "direction": repair.direction,
            "destinationIpv4": repair.destination_ipv4,
        },
        "candidateDetours": _candidate_detours_for_endpoint(mesh, repair),
        "requiredAction": {
            "proposalId": f"{repair.fault_id}-{repair.switch}-detour",
            "capability": FLOW_INSTALL_CAPABILITY,
            "target": repair.switch,
            "preferredOutPort": repair.detour_port,
            "arguments": repair.rule.capability_arguments(),
        },
    }
    if peer_delegation is not None:
        payload["peerDelegation"] = peer_delegation
    return payload


def build_distributed_fault_intent(
    mesh: MeshTopology,
    fault: LinkFaultSpec,
) -> dict[str, Any]:
    """Build the initiator intent for ``switch-agent@s_u`` with peer delegation to ``s_v``."""
    peer_payload = build_distributed_endpoint_intent(
        mesh,
        fault.reverse_repair,
        mode="distributed-peer",
    )
    peer_delegation = {
        "delegationId": f"peer-{fault.fault_id}-{fault.reverse_repair.switch}",
        "targetAgentId": switch_agent_id(fault.reverse_repair.switch),
        "switch": fault.reverse_repair.switch,
        "delegatedIntent": encode_intent(peer_payload),
    }
    return build_distributed_endpoint_intent(
        mesh,
        fault.forward_repair,
        mode="distributed-initiator",
        peer_delegation=peer_delegation,
    )


def build_hierarchical_child_intent(
    repair: EndpointRemediation,
) -> dict[str, Any]:
    """Compact delegated instruction sent from Global Agent to a switch executor."""
    return {
        "apiVersion": FAULT_INTENT_API_VERSION,
        "mode": "hierarchical-delegation",
        "faultId": repair.fault_id,
        "failedLink": repair.link_name,
        "switch": repair.switch,
        "downAdapter": repair.down_adapter,
        "detourNeighbor": repair.detour_neighbor,
        "detourPort": repair.detour_port,
        "proposal": {
            "id": f"{repair.fault_id}-{repair.switch}-detour",
            "capability": FLOW_INSTALL_CAPABILITY,
            "target": repair.switch,
            "arguments": repair.rule.capability_arguments(),
        },
    }


def build_hierarchical_global_intent(
    mesh: MeshTopology,
    fault: LinkFaultSpec,
) -> dict[str, Any]:
    """Fault-scoped local neighborhood event delivered to ``global-agent``."""
    neighborhood_switches = sorted(
        {
            fault.forward_repair.switch,
            fault.reverse_repair.switch,
            *mesh.switch_neighbors(fault.forward_repair.switch),
            *mesh.switch_neighbors(fault.reverse_repair.switch),
        }
    )
    endpoint_repairs = []
    for repair in fault.repairs:
        child_payload = build_hierarchical_child_intent(repair)
        endpoint_repairs.append(
            {
                "delegationId": f"delegate-{repair.fault_id}-{repair.switch}",
                "targetAgentId": switch_agent_id(repair.switch),
                "switch": repair.switch,
                "direction": repair.direction,
                "downAdapter": repair.down_adapter,
                "detourNeighbor": repair.detour_neighbor,
                "detourPort": repair.detour_port,
                "delegatedIntent": encode_intent(child_payload),
            }
        )
    return {
        "apiVersion": FAULT_INTENT_API_VERSION,
        "mode": "hierarchical-global",
        "faultId": fault.fault_id,
        "failedLink": fault.link.name,
        "adjacentSwitches": list(fault.adjacent_switches),
        "neighborhoodAgents": [
            switch_agent_id(name) for name in neighborhood_switches
        ],
        "endpointRepairs": endpoint_repairs,
    }


def encode_intent(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def decode_intent(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise TypeError("fault-mitigation intent must decode to a JSON object")
    return value
