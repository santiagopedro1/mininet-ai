"""mininet-ai/v1alpha5 experiment-document generation for Use Case A.

Generates valid, compiler-checked ``Experiment`` documents for both
``distributed`` (``peers: topology-neighbors``) and ``hierarchical``
(``global-agent -> switch-agent``) coordination architectures at any mesh scale
``N >= 4`` (including the paper's ``N in {5, 25, 50, 100, 200}``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .intent import (
    DISTRIBUTED_SWITCH_INSTRUCTIONS,
    FLOW_INSTALL_CAPABILITY,
    GLOBAL_AGENT_DEPLOYMENT,
    HIERARCHICAL_GLOBAL_INSTRUCTIONS,
    HIERARCHICAL_SWITCH_INSTRUCTIONS,
    SWITCH_AGENT_DEPLOYMENT,
)
from .model import ARCHITECTURES, Architecture
from .topology import SUBNET_CIDR, MeshTopology

API_VERSION = "mininet-ai/v1alpha5"

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "llama3.1:8b"
DEFAULT_REASONING_TIMEOUT = "120s"

BUILTIN_OLLAMA_ENTRYPOINT = (
    "mininet_ai.agents.agno.ollama_factory:"
    "create_deterministic_prompt_parsed_agent"
)
SCOPED_GLOBAL_ENTRYPOINT = (
    "noms27_usecasea.agents:create_fault_scoped_global_agent"
)
DELEGATED_SWITCH_ENTRYPOINT = (
    "noms27_usecasea.agents:create_delegated_switch_executor"
)


def ollama_model_config(
    *,
    host: str = DEFAULT_OLLAMA_HOST,
    name: str = DEFAULT_OLLAMA_MODEL,
    think: bool | None = None,
) -> dict[str, Any]:
    parameters: dict[str, Any] = {"host": host}
    if think is not None:
        parameters["think"] = think
    return {
        "provider": "ollama",
        "name": name,
        "parameters": parameters,
    }


def topology_document(
    mesh: MeshTopology,
    *,
    driver: str = "mininet-ovs",
    max_queue_size: int = 100,
) -> dict[str, Any]:
    links = []
    for link in mesh.topology_links():
        entry = dict(link)
        entry["maxQueueSize"] = max_queue_size
        links.append(entry)
    return {
        "driver": driver,
        "topology": {
            "addressing": {"ipv4": {"subnet": SUBNET_CIDR}},
            "resources": mesh.topology_resources(),
            "links": links,
        },
    }


def flow_install_capability_document() -> dict[str, Any]:
    """Native OpenFlow flow-installation capability backed by substrate.action."""
    return {
        "apiVersion": API_VERSION,
        "kind": "Capability",
        "metadata": {
            "name": FLOW_INSTALL_CAPABILITY,
            "description": (
                "Install a detour OpenFlow 1.3 forwarding entry on a switch."
            ),
        },
        "targets": ["switch"],
        "layers": ["control", "data"],
        "effects": ["dataplane.write"],
        "input-schema": {
            "type": "object",
            "required": ["match", "actions"],
            "properties": {
                "cookie": {"type": ["string", "integer"]},
                "table": {"type": "integer", "minimum": 0, "maximum": 254},
                "priority": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 65535,
                },
                "idleTimeout": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 65535,
                },
                "hardTimeout": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 65535,
                },
                "match": {
                    "oneOf": [
                        {"type": "string", "minLength": 1},
                        {
                            "type": "object",
                            "additionalProperties": {
                                "type": ["string", "integer", "boolean"]
                            },
                        },
                    ]
                },
                "actions": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
        "output-schema": {"type": "object"},
        "provider": "substrate.action",
    }


def _switch_names(mesh: MeshTopology) -> list[str]:
    return [f"s{index}" for index in range(1, mesh.n_switches + 1)]


def blueprints_for_architecture(
    architecture: Architecture,
    *,
    model: dict[str, Any] | None = None,
    reasoning_timeout: str = DEFAULT_REASONING_TIMEOUT,
    portable_entrypoints: bool = False,
) -> list[dict[str, Any]]:
    resolved_model = model or ollama_model_config()
    if architecture == "distributed":
        return [
            {
                "apiVersion": API_VERSION,
                "kind": "AgentBlueprint",
                "metadata": {
                    "name": "distributed-switch-mitigator",
                    "description": (
                        "Switch-scoped fault-mitigation agent (distributed mode)."
                    ),
                },
                "implementation": {
                    "type": "python",
                    "entrypoint": BUILTIN_OLLAMA_ENTRYPOINT,
                },
                "model": dict(resolved_model),
                "reasoning": {
                    "timeout": reasoning_timeout,
                    "instructions": DISTRIBUTED_SWITCH_INSTRUCTIONS,
                },
            }
        ]
    if architecture == "hierarchical":
        global_entrypoint = (
            BUILTIN_OLLAMA_ENTRYPOINT
            if portable_entrypoints
            else SCOPED_GLOBAL_ENTRYPOINT
        )
        switch_entrypoint = (
            BUILTIN_OLLAMA_ENTRYPOINT
            if portable_entrypoints
            else DELEGATED_SWITCH_ENTRYPOINT
        )
        return [
            {
                "apiVersion": API_VERSION,
                "kind": "AgentBlueprint",
                "metadata": {
                    "name": "hierarchical-global-coordinator",
                    "description": (
                        "Global fault-mitigation coordinator (hierarchical mode)."
                    ),
                },
                "implementation": {
                    "type": "python",
                    "entrypoint": global_entrypoint,
                },
                "model": dict(resolved_model),
                "reasoning": {
                    "timeout": reasoning_timeout,
                    "instructions": HIERARCHICAL_GLOBAL_INSTRUCTIONS,
                },
            },
            {
                "apiVersion": API_VERSION,
                "kind": "AgentBlueprint",
                "metadata": {
                    "name": "hierarchical-switch-executor",
                    "description": (
                        "Delegated switch detour-installer (hierarchical mode)."
                    ),
                },
                "implementation": {
                    "type": "python",
                    "entrypoint": switch_entrypoint,
                },
                "model": dict(resolved_model),
                "reasoning": {
                    "timeout": reasoning_timeout,
                    "instructions": HIERARCHICAL_SWITCH_INSTRUCTIONS,
                },
            },
        ]
    raise ValueError(
        f"unknown architecture {architecture!r}; expected one of {ARCHITECTURES}"
    )


def agent_deployments_for_architecture(
    mesh: MeshTopology,
    architecture: Architecture,
) -> list[dict[str, Any]]:
    switches = _switch_names(mesh)
    if architecture == "distributed":
        return [
            {
                "name": SWITCH_AGENT_DEPLOYMENT,
                "blueprint": "distributed-switch-mitigator",
                "placement": {
                    "layer": "data",
                    "targets": {"kind": "switch", "names": switches},
                    "cardinality": "per-target",
                    "runtime": "device-sidecar",
                },
                "capabilities": [FLOW_INSTALL_CAPABILITY],
                "observe": [
                    "ovs.port-state",
                    "openflow.flows",
                    "topology.neighbors",
                ],
                "triggers": [
                    {"type": "manual", "name": "fault-event"},
                    {
                        "type": "event",
                        "name": "port-down",
                        "event": "port.down",
                        "source": "telemetry",
                    },
                ],
                "execution": {
                    "maxConcurrency": 1,
                    "queueCapacity": 64,
                    "overflow": "reject",
                    "actionTimeout": "15s",
                },
            }
        ]
    if architecture == "hierarchical":
        return [
            {
                "name": GLOBAL_AGENT_DEPLOYMENT,
                "blueprint": "hierarchical-global-coordinator",
                "placement": {
                    "layer": "global",
                    "targets": {"kind": "network", "names": ["network"]},
                    "cardinality": "singleton",
                    "runtime": "orchestrator",
                },
                "capabilities": [],
                "observe": [],
                "triggers": [{"type": "manual", "name": "fault-event"}],
                "execution": {
                    "maxConcurrency": 1,
                    "queueCapacity": 64,
                    "overflow": "reject",
                    "actionTimeout": "15s",
                },
            },
            {
                "name": SWITCH_AGENT_DEPLOYMENT,
                "blueprint": "hierarchical-switch-executor",
                "placement": {
                    "layer": "data",
                    "targets": {"kind": "switch", "names": switches},
                    "cardinality": "per-target",
                    "runtime": "device-sidecar",
                },
                "capabilities": [FLOW_INSTALL_CAPABILITY],
                "observe": ["ovs.port-state"],
                "triggers": [{"type": "manual", "name": "fault-event"}],
                "execution": {
                    "maxConcurrency": 1,
                    "queueCapacity": 64,
                    "overflow": "reject",
                    "actionTimeout": "15s",
                },
            },
        ]
    raise ValueError(
        f"unknown architecture {architecture!r}; expected one of {ARCHITECTURES}"
    )


def coordination_document(architecture: Architecture) -> dict[str, Any]:
    if architecture == "distributed":
        return {"mode": "distributed", "peers": "topology-neighbors"}
    if architecture == "hierarchical":
        return {
            "mode": "hierarchical",
            "relationships": [
                {
                    "source": GLOBAL_AGENT_DEPLOYMENT,
                    "targets": [SWITCH_AGENT_DEPLOYMENT],
                }
            ],
        }
    raise ValueError(
        f"unknown architecture {architecture!r}; expected one of {ARCHITECTURES}"
    )


def resource_limits_for_mesh(mesh: MeshTopology) -> dict[str, int]:
    max_instances = max(256, mesh.n_switches + 16)
    return {
        "max-instances": max_instances,
        "max-concurrent-invocations": 32,
        "max-queued-events": 4096,
    }


def experiment_document(
    mesh: MeshTopology,
    architecture: Architecture,
    *,
    driver: str = "mininet-ovs",
    model: dict[str, Any] | None = None,
    reasoning_timeout: str = DEFAULT_REASONING_TIMEOUT,
    max_queue_size: int = 100,
    portable_entrypoints: bool = False,
) -> dict[str, Any]:
    """Build a complete ``mininet-ai/v1alpha5`` Experiment mapping."""
    return {
        "apiVersion": API_VERSION,
        "kind": "Experiment",
        "metadata": {
            "name": f"usecase-a-{architecture}-n{mesh.n_switches}",
            "description": (
                f"Agentic fault mitigation ({architecture} coordination) on an "
                f"N={mesh.n_switches} switch mesh (diameter ~ N/4)."
            ),
        },
        "substrate": topology_document(
            mesh, driver=driver, max_queue_size=max_queue_size
        ),
        "blueprints": blueprints_for_architecture(
            architecture,
            model=model,
            reasoning_timeout=reasoning_timeout,
            portable_entrypoints=portable_entrypoints,
        ),
        "capabilityDefinitions": [flow_install_capability_document()],
        "agents": agent_deployments_for_architecture(mesh, architecture),
        "coordination": coordination_document(architecture),
        "policies": {
            "conflicting-actions": "serialize",
            "require-postcondition-check": False,
        },
        "resourceLimits": resource_limits_for_mesh(mesh),
    }


def write_experiment(path: Path, document: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return path
