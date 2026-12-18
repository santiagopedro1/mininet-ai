"""mininet-ai/v1alpha5 experiment-document generation for Use Case D.

Builds a clean, compiler-validated single-switch Mininet/OVS specification
(``h1 -- s1 -- h2``) with one switch-agent periodically sampling
``ovs.port-state`` at configurable interval ``I`` using ``latest`` aggregation.
No external LLM server is required: the monitoring agent uses the deterministic
mock blueprint while ``TelemetryPipeline`` and ``SQLiteRunLedger`` execute
real periodic substrate observations.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .model import (
    DEFAULT_AGENT_DEPLOYMENT,
    DEFAULT_SWITCH_NAME,
    format_duration_ms,
)

API_VERSION = "mininet-ai/v1alpha5"
SUBNET_CIDR = "10.64.0.0/24"


def topology_document(
    *,
    driver: str = "mininet-ovs",
    bandwidth_mbps: float = 100.0,
) -> dict[str, Any]:
    """Minimal ``h1 -- s1 -- h2`` topology matching the paper's anchor switch."""
    return {
        "driver": driver,
        "topology": {
            "addressing": {"ipv4": {"subnet": SUBNET_CIDR}},
            "resources": [
                {"name": "network", "kind": "network"},
                {
                    "name": DEFAULT_SWITCH_NAME,
                    "kind": "switch",
                    "parent": "network",
                    "failMode": "secure",
                    "datapath": "kernel",
                    "protocols": ["OpenFlow13"],
                    "ports": [
                        {"name": "s1-eth1", "number": 1},
                        {"name": "s1-eth2", "number": 2},
                    ],
                },
                {
                    "name": "h1",
                    "kind": "host",
                    "parent": "network",
                    "interfaces": [
                        {
                            "name": "h1-eth0",
                            "ipv4": "10.64.0.1/24",
                            "mac": "02:00:00:00:00:01",
                        }
                    ],
                },
                {
                    "name": "h2",
                    "kind": "host",
                    "parent": "network",
                    "interfaces": [
                        {
                            "name": "h2-eth0",
                            "ipv4": "10.64.0.2/24",
                            "mac": "02:00:00:00:00:02",
                        }
                    ],
                },
            ],
            "links": [
                {
                    "name": "h1--s1",
                    "endpoints": [
                        {"node": "h1", "adapter": "h1-eth0"},
                        {"node": "s1", "adapter": "s1-eth1"},
                    ],
                    "bandwidth": bandwidth_mbps,
                },
                {
                    "name": "s1--h2",
                    "endpoints": [
                        {"node": "s1", "adapter": "s1-eth2"},
                        {"node": "h2", "adapter": "h2-eth0"},
                    ],
                    "bandwidth": bandwidth_mbps,
                },
            ],
        },
    }


def experiment_document(
    *,
    interval_ms: int = 250,
    driver: str = "mininet-ovs",
    bandwidth_mbps: float = 100.0,
) -> dict[str, Any]:
    """Build a ``mininet-ai/v1alpha5`` Experiment YAML mapping for interval ``I``."""
    interval_text = format_duration_ms(interval_ms)
    return {
        "apiVersion": API_VERSION,
        "kind": "Experiment",
        "metadata": {
            "name": f"usecase-d-telemetry-{interval_text}",
            "description": (
                f"Adaptive telemetry effort: periodic ovs.port-state sampling "
                f"every {interval_text} with latest-value aggregation."
            ),
        },
        "substrate": topology_document(
            driver=driver,
            bandwidth_mbps=bandwidth_mbps,
        ),
        "blueprints": [
            {
                "apiVersion": API_VERSION,
                "kind": "AgentBlueprint",
                "metadata": {
                    "name": "port-state-monitor",
                    "description": (
                        "Passive switch-agent sampling ovs.port-state via "
                        "TelemetryPipeline without LLM inference."
                    ),
                },
                "implementation": {"type": "declarative"},
                "model": {
                    "provider": "mock",
                    "name": "deterministic",
                    "parameters": {
                        "response": {
                            "message": "Port-state telemetry monitor ready.",
                            "proposals": [],
                            "delegations": [],
                            "sharedStateUpdates": [],
                            "metadata": {},
                        },
                        "usage": {},
                    },
                },
            }
        ],
        "capabilityDefinitions": [],
        "agents": [
            {
                "name": DEFAULT_AGENT_DEPLOYMENT,
                "blueprint": "port-state-monitor",
                "placement": {
                    "layer": "data",
                    "targets": {
                        "kind": "switch",
                        "names": [DEFAULT_SWITCH_NAME],
                    },
                    "cardinality": "per-target",
                    "runtime": "device-sidecar",
                },
                "capabilities": [],
                "observe": ["ovs.port-state"],
                "triggers": [{"type": "manual", "name": "inspect"}],
                "observationPolicies": [
                    {
                        "observation": "ovs.port-state",
                        "every": interval_text,
                        "window": interval_text,
                        "aggregation": "latest",
                        "detectors": [],
                    }
                ],
                "execution": {
                    "maxConcurrency": 1,
                    "queueCapacity": 64,
                    "overflow": "coalesce",
                    "actionTimeout": "5s",
                },
            }
        ],
        "coordination": {"mode": "independent"},
        "policies": {
            "conflicting-actions": "reject",
            "require-postcondition-check": False,
        },
        "resourceLimits": {
            "max-instances": 16,
            "max-concurrent-invocations": 4,
            "max-queued-events": 65536,
        },
    }


def write_experiment(path: Path, document: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return path
