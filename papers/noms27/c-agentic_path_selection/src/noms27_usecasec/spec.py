"""mininet-ai/v1alpha5 experiment-document generation for Use Case C.

Matches ``sections/04-UseCases.tex`` (§Agentic Path Selection):
- Baseline arms (``shortest-path``, ``ecmp``) declare only the fat-tree
  substrate; the runner writes OpenFlow rules with identical semantics.
- The ``agentic`` arm deploys a Global Coordinator invoking ``nemotron-3:30b``
  through Ollama (configurable) with one closed-set ``openflow.path.install``
  capability invoked at each new flow arrival.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .agents.intent import AGENTIC_INSTRUCTIONS
from .agents.path_capability import PATH_CAPABILITY, PATH_PROVIDER

API_VERSION = "mininet-ai/v1alpha5"

BASELINE_ARMS = ("shortest-path", "ecmp")
AGENTIC_ARMS = ("agentic",)
ALL_ARMS = BASELINE_ARMS + AGENTIC_ARMS

AGENT_ID = "path-selector"
AGENT_NAME = "path-selector"

DEFAULT_QUEUE_SIZE = 100
DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "nemotron-3:30b"

AGENTIC_ENTRYPOINT = (
    "mininet_ai.agents.agno.ollama_factory:"
    "create_deterministic_prompt_parsed_agent"
)


def agentic_model(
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


def topology_document(tree, queue_size: int = DEFAULT_QUEUE_SIZE) -> dict[str, Any]:
    """Substrate block: fat-tree resources and tc-limited links."""
    links = []
    for link in tree.topology_links():
        entry = dict(link)
        entry["maxQueueSize"] = queue_size
        links.append(entry)
    return {
        "driver": "mininet-ovs",
        "topology": {
            "addressing": {"ipv4": {"subnet": "10.64.0.0/16"}},
            "resources": tree.topology_resources(),
            "links": links,
        },
    }


def path_capability_document() -> dict[str, Any]:
    """One closed-set action; the model never emits OpenFlow fields."""
    return {
        "apiVersion": API_VERSION,
        "kind": "Capability",
        "metadata": {
            "name": PATH_CAPABILITY,
            "description": (
                "Install both directions of one runner-supplied candidate path."
            ),
        },
        "targets": ["network"],
        "layers": ["global", "control", "data"],
        "effects": ["dataplane.write"],
        "input-schema": {
            "type": "object",
            "required": ["flowId", "pathId"],
            "properties": {
                "flowId": {"type": "string", "minLength": 1},
                "pathId": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
        "output-schema": {"type": "object"},
        "provider": PATH_PROVIDER,
    }


def agent_blueprint_document(
    arm: str,
    *,
    model: dict[str, Any] | None = None,
    agent_timeout: str | None = None,
) -> dict[str, Any]:
    """Blueprint for the Agentic Path Selection coordinator."""
    if arm != "agentic":
        raise ValueError(f"arm {arm!r} is not agentic")
    resolved_model = model or agentic_model()
    return {
        "apiVersion": API_VERSION,
        "kind": "AgentBlueprint",
        "metadata": {"name": "agentic-path"},
        "implementation": {"type": "python", "entrypoint": AGENTIC_ENTRYPOINT},
        "model": resolved_model,
        "reasoning": {
            "timeout": agent_timeout or "120s",
            "instructions": AGENTIC_INSTRUCTIONS,
        },
    }


def agent_deployment_document(tree, arm: str) -> dict[str, Any]:
    """One Global Coordinator invoked manually on each flow arrival."""
    del tree
    if arm not in AGENTIC_ARMS:
        raise ValueError(f"arm {arm!r} is not agentic")
    return {
        "name": AGENT_NAME,
        "blueprint": "agentic-path",
        "placement": {
            "layer": "global",
            "targets": {"kind": "network", "names": ["network"]},
            "cardinality": "singleton",
            "runtime": "orchestrator",
        },
        "capabilities": [PATH_CAPABILITY],
        "observe": [],
        "triggers": [{"type": "manual", "name": "flow-arrival"}],
        "execution": {
            "maxConcurrency": 1,
            "queueCapacity": 64,
            "overflow": "reject",
            "actionTimeout": "10s",
        },
    }


def experiment_document(
    tree,
    arm: str,
    *,
    queue_size: int = DEFAULT_QUEUE_SIZE,
    model: dict[str, Any] | None = None,
    agent_timeout: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the experiment YAML mapping for one arm."""
    if arm in BASELINE_ARMS:
        document: dict[str, Any] = {
            "apiVersion": API_VERSION,
            "kind": "Experiment",
            "metadata": {
                "name": f"usecase-c-{arm}-k{tree.k}",
                "description": (
                    f"Baseline path selection ({arm}) on a k={tree.k} fat-tree."
                ),
            },
            "substrate": topology_document(tree, queue_size=queue_size),
            "blueprints": [],
            "agents": [],
        }
    elif arm in AGENTIC_ARMS:
        document = {
            "apiVersion": API_VERSION,
            "kind": "Experiment",
            "metadata": {
                "name": f"usecase-c-{arm}-k{tree.k}",
                "description": (
                    f"Agentic path selection on a k={tree.k} fat-tree."
                ),
            },
            "substrate": topology_document(tree, queue_size=queue_size),
            "blueprints": [
                agent_blueprint_document(
                    arm, model=model, agent_timeout=agent_timeout
                )
            ],
            "capabilityDefinitions": [path_capability_document()],
            "agents": [agent_deployment_document(tree, arm)],
        }
    else:
        raise ValueError(
            f"unknown arm {arm!r}; expected one of {ALL_ARMS}"
        )
    if extra:
        _merge(document, extra)
    return document


def write_experiment(path: Path, document: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return path


def _merge(document: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(document.get(key), dict):
            _merge(document[key], value)
        else:
            document[key] = value
