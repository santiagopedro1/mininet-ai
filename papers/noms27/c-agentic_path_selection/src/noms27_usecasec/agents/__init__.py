"""Agent adapters for the Agentic Path Selection arm.

The coordinator chooses a ``pathId`` from the candidate set supplied by the
runner, and a trusted runner-side capability provider installs that path with
the same ``ovs-ofctl`` commands the baseline arms use.
"""

from .intent import (
    PATH_SELECTION_API_VERSION,
    build_path_intent,
    candidate_payloads,
    parse_path_choice,
)
from .path_capability import (
    PathInstaller,
    PathSelectionProvider,
    register_path_capability,
)

__all__ = [
    "PATH_SELECTION_API_VERSION",
    "PathInstaller",
    "PathSelectionProvider",
    "build_path_intent",
    "candidate_payloads",
    "parse_path_choice",
    "register_path_capability",
]
