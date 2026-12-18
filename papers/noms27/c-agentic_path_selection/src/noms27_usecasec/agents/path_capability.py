"""Trusted runner-side capability for closed-set path selection.

The agent chooses a ``pathId`` only. This provider maps that ID back to the
runner-owned ``CandidatePath`` and installs both directions with the same
``install.py`` commands every other arm uses. That keeps rule construction,
cookies and match fields out of the model's output space: a hallucinated rule
cannot reach the dataplane.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from mininet_ai.plugins import ProviderKind, ProviderPlugin, ProviderRegistries
from mininet_ai.sdk.contracts import (
    AGENT_RUNTIME_CONTRACT_VERSION,
    AgentContext,
    ActionProposal,
    CapabilityOutcome,
    CapabilityProviderError,
)
from mininet_ai.specification.models import CapabilityDefinition

from ..install import install_commands, remove_commands
from ..model import CandidatePath, FlowSpec
from ..topology import FatTree

PATH_CAPABILITY = "openflow.path.install"
PATH_PROVIDER = "usecasec.path"


@dataclass
class PathInstaller:
    """Install a selected candidate path on behalf of one agent invocation."""

    tree: FatTree
    flows: dict[str, FlowSpec]
    candidates: dict[str, dict[str, CandidatePath]]
    command: Callable[..., str]
    installed: dict[str, CandidatePath] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, repr=False)

    def install(self, flow_id: str, path_id: str) -> dict[str, Any]:
        flow = self.flows.get(flow_id)
        if flow is None:
            raise ValueError(f"unknown flowId {flow_id!r}")
        path = self.candidates.get(flow_id, {}).get(path_id)
        if path is None:
            raise ValueError(
                f"pathId {path_id!r} is not a candidate for flow {flow_id!r}"
            )
        with self._lock:
            previous = self.installed.get(flow_id)
            replaced = None
            if previous is not None and previous.path_id != path.path_id:
                for argv in remove_commands(self.tree, flow, previous):
                    self.command(*argv)
                replaced = previous.path_id
            commands = install_commands(self.tree, flow, path)
            for argv in commands:
                self.command(*argv)
            self.installed[flow_id] = path
            record = {
                "flowId": flow_id,
                "pathId": path.path_id,
                "replacedPathId": replaced,
                "ruleCount": len(commands),
                "switchCount": len(
                    {hop.switch for hop in (*path.forward, *path.reverse)}
                ),
            }
            self.history.append(record)
            return record

    def path_for(self, flow_id: str) -> CandidatePath | None:
        with self._lock:
            return self.installed.get(flow_id)


class PathSelectionProvider:
    """Capability adapter that only accepts flowId/pathId from the closed set."""

    contract_version = AGENT_RUNTIME_CONTRACT_VERSION

    def __init__(
        self,
        definition: CapabilityDefinition,
        installer: PathInstaller,
    ) -> None:
        if definition.metadata.name != PATH_CAPABILITY:
            raise ValueError(
                f"path provider requires capability {PATH_CAPABILITY!r}, "
                f"got {definition.metadata.name!r}"
            )
        self._installer = installer

    def execute(
        self,
        context: AgentContext,
        proposal: ActionProposal,
    ) -> CapabilityOutcome:
        arguments = proposal.arguments
        flow_id = arguments.get("flowId")
        path_id = arguments.get("pathId")
        if not isinstance(flow_id, str) or not flow_id:
            raise CapabilityProviderError(
                "path selection requires a non-empty flowId",
                code="capability.path.invalid-arguments",
            )
        if not isinstance(path_id, str) or not path_id:
            raise CapabilityProviderError(
                "path selection requires a non-empty pathId",
                code="capability.path.invalid-arguments",
            )
        try:
            output = self._installer.install(flow_id, path_id)
        except ValueError as error:
            raise CapabilityProviderError(
                str(error), code="capability.path.invalid-arguments"
            ) from error
        except Exception as error:  # noqa: BLE001 - report a typed action failure
            raise CapabilityProviderError(
                f"could not install path {path_id!r} for flow {flow_id!r}: {error}",
                code="capability.path.install-failed",
            ) from error
        return CapabilityOutcome(changed=True, output=output)


def register_path_capability(
    registries: ProviderRegistries,
    installer: PathInstaller,
) -> None:
    """Register the trusted capability provider before building the runtime."""
    registries.capabilities.register(
        PATH_PROVIDER,
        ProviderPlugin(
            kind=ProviderKind.CAPABILITY,
            factory=lambda definition: PathSelectionProvider(definition, installer),
        ),
    )
