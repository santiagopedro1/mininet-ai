"""Slash-command registry and native Textual CommandPalette provider."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from textual.command import Hit, Hits, Provider

from mininet_ai.console.models import EventFilterMode
from mininet_ai.runtime.contracts import AgentLifecycleState

if TYPE_CHECKING:
    from mininet_ai.console.app import MininetAIConsoleApp


@dataclass(frozen=True)
class SlashCommand:
    name: str
    usage: str
    description: str


SLASH_COMMANDS: tuple[SlashCommand, ...] = (
    SlashCommand("/help", "/help", "Show available commands and keybindings"),
    SlashCommand("/agents", "/agents", "List agents, execution kind, and state"),
    SlashCommand("/target", "/target <agent-id>", "Switch active manual target agent"),
    SlashCommand("/topology", "/topology", "Inspect live topology health"),
    SlashCommand("/state", "/state", "Show active shared operational state"),
    SlashCommand("/last", "/last", "Expand or collapse proposals in last agent turn"),
    SlashCommand(
        "/events",
        "/events <important|quiet|all>",
        "Set background event filter mode",
    ),
    SlashCommand("/pause", "/pause <agent-id>", "Pause an autonomous or manual agent"),
    SlashCommand("/resume", "/resume <agent-id>", "Resume a paused agent"),
    SlashCommand(
        "/cancel",
        "/cancel <agent-id>",
        "Cancel active bounded-decision invocation",
    ),
    SlashCommand("/sidebar", "/sidebar", "Toggle right context sidebar (Ctrl+B)"),
    SlashCommand("/copy", "/copy", "Copy last agent response to clipboard"),
    SlashCommand(
        "/detach", "/detach", "Detach console (keep experiment running, Ctrl+D)"
    ),
    SlashCommand("/stop", "/stop", "Stop experiment gracefully and verify cleanup"),
    SlashCommand("/exit", "/exit", "Stop experiment gracefully and exit"),
)


def filter_slash_commands(prefix: str) -> list[SlashCommand]:
    needle = prefix.strip().lower()
    if not needle:
        return list(SLASH_COMMANDS)
    if not needle.startswith("/"):
        needle = f"/{needle}"
    return [
        cmd
        for cmd in SLASH_COMMANDS
        if cmd.name.startswith(needle) or needle[1:] in cmd.description.lower()
    ]


def _safe_console_app(app: object) -> MininetAIConsoleApp | None:
    if hasattr(app, "execute_slash_command") and hasattr(app, "inspection"):
        return app  # type: ignore[return-value]
    return None


class ConsoleCommandProvider(Provider):
    """Dynamic Ctrl+P command palette entries for Mininet-AI Console."""

    async def search(self, query: str) -> Hits:
        app = _safe_console_app(self.app)
        if app is None:
            return
        matcher = self.matcher(query)

        entries: list[tuple[str, str, object]] = [
            (
                "Inspect Topology",
                "Show switches, hosts, and links in the transcript (/topology)",
                lambda: app.execute_slash_command("/topology", ""),
            ),
            (
                "Inspect Agents",
                "Show compiled agents and live state (/agents)",
                lambda: app.execute_slash_command("/agents", ""),
            ),
            (
                "Inspect Shared State",
                "Show active shared operational state (/state)",
                lambda: app.execute_slash_command("/state", ""),
            ),
            (
                "Toggle Last Proposals",
                "Expand or collapse action/delegation details (Ctrl+O)",
                app.action_toggle_last_proposals,
            ),
            (
                "Copy Last Response",
                "Copy the latest agent message to clipboard (/copy)",
                lambda: app.execute_slash_command("/copy", ""),
            ),
            (
                "Toggle Sidebar",
                "Show or hide the context sidebar (Ctrl+B)",
                app.action_toggle_sidebar,
            ),
            (
                "Events: important",
                "Show notable detectors, proposals, rollbacks, and failures",
                lambda: app.execute_slash_command(
                    "/events", EventFilterMode.IMPORTANT.value
                ),
            ),
            (
                "Events: quiet",
                "Suppress inline background event strips",
                lambda: app.execute_slash_command(
                    "/events", EventFilterMode.QUIET.value
                ),
            ),
            (
                "Events: all",
                "Show all autonomous events and invocations",
                lambda: app.execute_slash_command(
                    "/events", EventFilterMode.ALL.value
                ),
            ),
            (
                "Detach Console",
                "Exit console while keeping experiment running (Ctrl+D)",
                app.action_detach_console,
            ),
            (
                "Stop Experiment",
                "Drain work, verify cleanup, and shut down (/stop)",
                lambda: app.execute_slash_command("/stop", ""),
            ),
        ]

        inspection = app.inspection
        if inspection is not None:
            for agent in inspection.agents:
                agent_id = agent.id
                if agent.accepts_manual_intent:
                    entries.append(
                        (
                            f"Target Agent: {agent_id}",
                            f"Route manual intents to @{agent_id} (Tab cycles)",
                            lambda target=agent_id: app.execute_slash_command(
                                "/target", target
                            ),
                        )
                    )
                if agent.state == AgentLifecycleState.PAUSED:
                    entries.append(
                        (
                            f"Resume Agent: {agent_id}",
                            f"Resume paused agent {agent_id} (/resume {agent_id})",
                            lambda target=agent_id: app.execute_slash_command(
                                "/resume", target
                            ),
                        )
                    )
                elif agent.state == AgentLifecycleState.RUNNING:
                    entries.append(
                        (
                            f"Pause Agent: {agent_id}",
                            f"Pause agent {agent_id} (/pause {agent_id})",
                            lambda target=agent_id: app.execute_slash_command(
                                "/pause", target
                            ),
                        )
                    )
                if agent.execution_kind == "bounded-decision":
                    entries.append(
                        (
                            f"Cancel Bounded Decision: {agent_id}",
                            f"Cancel active System One request for {agent_id}",
                            lambda target=agent_id: app.execute_slash_command(
                                "/cancel", target
                            ),
                        )
                    )

        for label, help_text, callback in entries:
            score = matcher.match(label)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(label),
                    callback,  # type: ignore[arg-type]
                    help=help_text,
                )
