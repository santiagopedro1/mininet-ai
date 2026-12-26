"""OpenCode-inspired Textual widgets for the Mininet-AI Console."""

from __future__ import annotations

import json
from collections import Counter

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from mininet_ai import __version__
from mininet_ai.console.models import (
    EventFilterMode,
    ProposalEntry,
    SidebarStats,
    TranscriptTurn,
    agent_color_variant,
    short_exec_badge,
    short_model_label,
)
from mininet_ai.runtime.contracts import AgentLifecycleState
from mininet_ai.runtime.control import AgentSummary, RunInspection
from mininet_ai.specification.models import ResourceKind
from mininet_ai.substrates import ResourceOperationalState

_HERO_LOGO = (
    "█▀▄▀█ █ █▄░█ █ █▄░█ █▀▀ ▀█▀ ▄▄ ▄▀█ █\n█░▀░█ █ █░▀█ █ █░▀█ ██▄ ░█░ ░░ █▀█ █"
)


class HeroView(Vertical):
    """Centered empty-state header displayed above the centered composer."""

    def __init__(self, inspection: RunInspection) -> None:
        super().__init__(id="hero-view")
        self._inspection = inspection

    def compose(self) -> ComposeResult:
        yield Static(_HERO_LOGO, id="hero-logo")
        subtitle = (
            f"{escape(self._inspection.experiment_name)}  ·  "
            f"[bold]{escape(self._inspection.run.substrate)}[/bold]  ·  "
            f"{escape(self._inspection.coordination_mode)}  ·  "
            f"{len(self._inspection.agents)} agents, {len(self._inspection.resources)} resources"
        )
        yield Static(subtitle, id="hero-subtitle")


class HeroShortcuts(Vertical):
    """Centered shortcut hints displayed below the composer in Hero mode."""

    def __init__(self) -> None:
        super().__init__(id="hero-shortcuts")

    def compose(self) -> ComposeResult:
        yield Static("[bold]ctrl+p[/bold]  command palette", classes="hero-shortcut")
        yield Static("[bold]tab[/bold]     switch agent", classes="hero-shortcut")
        yield Static("[bold]ctrl+b[/bold]  toggle sidebar", classes="hero-shortcut")
        yield Static("[bold]/pause[/bold]  pause agent", classes="hero-shortcut")
        yield Static("[bold]ctrl+d[/bold]  detach (keep live)", classes="hero-shortcut")
        yield Static("[bold]/stop[/bold]   shutdown run", classes="hero-shortcut")


class ProposalItem(Vertical):
    """Single-line collapsible delegation or capability execution card."""

    def __init__(self, entry: ProposalEntry) -> None:
        classes = f"badge-{entry.badge_variant}"
        if entry.expanded:
            classes += " expanded"
        super().__init__(classes=classes)
        self._entry = entry

    def compose(self) -> ComposeResult:
        icon = "⇢" if self._entry.kind == "delegation" else "⚙"
        badge_color = {
            "pass": "green",
            "fail": "red",
            "warn": "yellow",
            "info": "cyan",
        }[self._entry.badge_variant]
        arrow = "▾" if self._entry.expanded else "▸"
        duration = (
            f"[dim]{escape(self._entry.duration_text)}[/dim] "
            if self._entry.duration_text
            else ""
        )
        badge_markup = f"{duration}[bold {badge_color}]{escape(self._entry.badge)} {arrow}[/bold {badge_color}]"
        with Horizontal(classes="proposal-summary"):
            yield Static(
                f"{icon} {escape(self._entry.title)}",
                classes="proposal-title",
            )
            yield Static(badge_markup, classes="proposal-badge")
        yield Static(escape(self._entry.details), classes="proposal-details")

    def on_click(self) -> None:
        self.toggle_expanded()

    def toggle_expanded(self, force: bool | None = None) -> None:
        if force is None:
            self.toggle_class("expanded")
        elif force:
            self.add_class("expanded")
        else:
            self.remove_class("expanded")
        expanded = self.has_class("expanded")
        badge_color = {
            "pass": "green",
            "fail": "red",
            "warn": "yellow",
            "info": "cyan",
        }[self._entry.badge_variant]
        arrow = "▾" if expanded else "▸"
        duration = (
            f"[dim]{escape(self._entry.duration_text)}[/dim] "
            if self._entry.duration_text
            else ""
        )
        badge_widget = self.query_one(".proposal-badge", Static)
        badge_widget.update(
            f"{duration}[bold {badge_color}]{escape(self._entry.badge)} {arrow}[/bold {badge_color}]"
        )


class UserTurnCard(Vertical):
    """Borderless operator turn card with thick left accent bar."""

    def __init__(self, turn: TranscriptTurn) -> None:
        super().__init__()
        self.turn = turn

    def compose(self) -> ComposeResult:
        ts = self.turn.timestamp.strftime("%H:%M:%S")
        header = (
            f"[bold]You[/bold] → [cyan]@{escape(self.turn.agent_id)}[/cyan]   "
            f"[dim]{ts}[/dim]"
        )
        yield Static(header, classes="turn-header")
        yield Static(escape(self.turn.text), classes="turn-body")


class AgentTurnCard(Vertical):
    """Agent response card with live streaming steps, proposals, and Markdown."""

    def __init__(self, turn: TranscriptTurn) -> None:
        super().__init__(classes=f"status-{turn.status}")
        self.turn = turn
        self._proposals_container: Vertical | None = None
        self._status_widget: Static | None = None
        self._markdown_widget: Markdown | None = None
        self._footer_widget: Static | None = None

    def compose(self) -> ComposeResult:
        status_text = ""
        if self.turn.status in {"queued", "running"}:
            status_text = f"● {escape(self.turn.agent_id)} {self.turn.status}..."
            if self.turn.live_steps:
                status_text += "\n" + "\n".join(
                    f"  [dim]· {escape(step)}[/dim]"
                    for step in self.turn.live_steps[-4:]
                )
        self._status_widget = Static(status_text, classes="agent-live-status")
        if not status_text:
            self._status_widget.display = False
        yield self._status_widget

        self._proposals_container = Vertical(classes="proposals-list")
        if not self.turn.proposals:
            self._proposals_container.display = False
        with self._proposals_container:
            for entry in self.turn.proposals:
                yield ProposalItem(entry)

        self._markdown_widget = Markdown(self.turn.text or "", classes="agent-markdown")
        if not self.turn.text:
            self._markdown_widget.display = False
        yield self._markdown_widget

        self._footer_widget = Static(
            escape(self.turn.footer_meta), classes="turn-footer"
        )
        if not self.turn.footer_meta:
            self._footer_widget.display = False
        yield self._footer_widget

    def append_live_step(self, step: str) -> None:
        if self.turn.status not in {"queued", "running"}:
            return
        self.turn.status = "running"
        self.remove_class("status-queued")
        self.add_class("status-running")
        self.turn.live_steps.append(step)
        if self._status_widget is not None:
            lines = [f"● {escape(self.turn.agent_id)} working..."]
            for item in self.turn.live_steps[-5:]:
                lines.append(f"  [dim]· {escape(item)}[/dim]")
            self._status_widget.update("\n".join(lines))
            self._status_widget.display = True

    def finalize(
        self,
        *,
        status: str,
        text: str,
        proposals: list[ProposalEntry],
        footer_meta: str,
    ) -> None:
        self.turn.status = status  # type: ignore[assignment]
        self.turn.text = text
        self.turn.proposals = proposals
        self.turn.footer_meta = footer_meta
        for cls in (
            "status-queued",
            "status-running",
            "status-succeeded",
            "status-failed",
            "status-rejected",
        ):
            self.remove_class(cls)
        self.add_class(f"status-{status}")
        if self._status_widget is not None:
            self._status_widget.display = False
        if self._proposals_container is not None:
            self._proposals_container.remove_children()
            for entry in proposals:
                self._proposals_container.mount(ProposalItem(entry))
            self._proposals_container.display = bool(proposals)
        if self._markdown_widget is not None:
            self._markdown_widget.update(text)
            self._markdown_widget.display = bool(text)
        if self._footer_widget is not None:
            self._footer_widget.update(escape(footer_meta))
            self._footer_widget.display = bool(footer_meta)

    def toggle_all_proposals(self) -> bool:
        items = list(self.query(ProposalItem))
        if not items:
            return False
        any_closed = any(not item.has_class("expanded") for item in items)
        for item in items:
            item.toggle_expanded(force=any_closed)
        return True


class EventStrip(Static):
    """Single-line autonomous background event strip."""

    def __init__(self, timestamp_label: str, text: str) -> None:
        markup = f"[yellow]⚡ {escape(timestamp_label)}[/yellow]  {escape(text)}"
        super().__init__(markup)


class PopoverMenu(OptionList):
    """Floating autocomplete list for `/` commands and `@` mentions."""

    def __init__(self) -> None:
        super().__init__(id="popover-menu", classes="hidden")
        self.items_data: list[tuple[str, str]] = []  # (insert_text, label)

    def set_items(self, items: list[tuple[str, str]]) -> None:
        self.items_data = items
        self.clear_options()
        if not items:
            self.add_class("hidden")
            return
        self.add_options(
            [Option(label, id=str(i)) for i, (_, label) in enumerate(items)]
        )
        self.highlighted = 0
        self.remove_class("hidden")

    def hide_menu(self) -> None:
        self.items_data = []
        self.clear_options()
        self.add_class("hidden")

    @property
    def is_open(self) -> bool:
        return not self.has_class("hidden") and bool(self.items_data)

    def selected_value(self) -> str | None:
        if not self.is_open or self.highlighted is None:
            return None
        if 0 <= self.highlighted < len(self.items_data):
            return self.items_data[self.highlighted][0]
        return None


class ComposerSubmit(Message):
    """Posted when the operator presses Enter inside ComposerInput."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text


class ComposerCycleAgent(Message):
    """Posted when Tab/Shift+Tab is pressed with no popover open."""

    def __init__(self, reverse: bool = False) -> None:
        super().__init__()
        self.reverse = reverse


class ComposerInput(TextArea):
    """Compact multi-line input: Enter submits, Shift+Enter/Ctrl+J newline, Tab cycles."""

    def __init__(self) -> None:
        super().__init__(
            "",
            id="composer-input",
            show_line_numbers=False,
            soft_wrap=True,
            highlight_cursor_line=False,
            placeholder="Send an intent, @ to mention agent/resource, or / for commands...",
        )

    async def _on_key(self, event: events.Key) -> None:
        app = self.app
        popover = (
            app.query_one("#popover-menu", PopoverMenu)
            if app.query("#popover-menu")
            else None
        )
        popover_open = popover is not None and popover.is_open

        if event.key == "escape" and popover_open:
            assert popover is not None
            popover.hide_menu()
            event.prevent_default()
            event.stop()
            return

        if event.key in {"up", "down"} and popover_open:
            assert popover is not None
            if event.key == "up":
                popover.action_cursor_up()
            else:
                popover.action_cursor_down()
            event.prevent_default()
            event.stop()
            return

        if event.key == "tab":
            if popover_open and hasattr(app, "accept_popover_selection"):
                app.accept_popover_selection()  # type: ignore[attr-defined]
            else:
                self.post_message(ComposerCycleAgent(reverse=False))
            event.prevent_default()
            event.stop()
            return

        if event.key == "shift+tab":
            self.post_message(ComposerCycleAgent(reverse=True))
            event.prevent_default()
            event.stop()
            return

        if event.key in {"shift+enter", "ctrl+j"}:
            self.insert("\n")
            event.prevent_default()
            event.stop()
            return

        if event.key == "enter":
            if popover_open and hasattr(app, "accept_popover_selection"):
                assert popover is not None
                selected = popover.selected_value()
                current = self.text.strip()
                if (
                    current.startswith("/")
                    and " " not in current
                    and selected != current
                ):
                    app.accept_popover_selection()  # type: ignore[attr-defined]
                    event.prevent_default()
                    event.stop()
                    return
                last_tok = current.split()[-1] if current.split() else ""
                if (
                    not self.text.endswith(" ")
                    and last_tok.startswith("@")
                    and selected != last_tok
                ):
                    app.accept_popover_selection()  # type: ignore[attr-defined]
                    event.prevent_default()
                    event.stop()
                    return
            text = self.text
            self.text = ""
            if popover is not None:
                popover.hide_menu()
            self.post_message(ComposerSubmit(text))
            event.prevent_default()
            event.stop()
            return

        await super()._on_key(event)


class ComposerBox(Vertical):
    """OpenCode-style composer with colored left border and agent metadata bar."""

    def __init__(self) -> None:
        super().__init__(id="composer-box", classes="agent-primary")

    def compose(self) -> ComposeResult:
        yield ComposerInput()
        with Horizontal(id="composer-meta"):
            with Horizontal(id="composer-meta-left"):
                yield Static("▣ observer", id="composer-agent-pill")
                yield Static("read-only", id="composer-model-label")
            yield Static(
                "enter send · tab agent · / commands",
                id="composer-hints",
            )

    def update_target(
        self,
        agent: AgentSummary | None,
        manual_agents: tuple[str, ...],
    ) -> None:
        for cls in ("agent-primary", "agent-alt", "agent-tertiary", "agent-obs"):
            self.remove_class(cls)
        variant = agent_color_variant(agent.id if agent else None, manual_agents)
        self.add_class(variant)
        pill = self.query_one("#composer-agent-pill", Static)
        model_label = self.query_one("#composer-model-label", Static)
        if agent is None:
            pill.update("▣ observer")
            model_label.update("no manual agents")
        else:
            pill.update(f"▣ {agent.id} · {short_exec_badge(agent)}")
            model_label.update(short_model_label(agent))

    def on_click(self, event: events.Click) -> None:
        if (
            isinstance(event.widget, Static)
            and event.widget.id == "composer-agent-pill"
        ):
            self.post_message(ComposerCycleAgent(reverse=False))


class SessionSidebar(Vertical):
    """Collapsible right context sidebar mirroring OpenCode's session panel."""

    def __init__(self) -> None:
        super().__init__(id="session-sidebar")

    def compose(self) -> ComposeResult:
        with Vertical(classes="sb-section"):
            yield Static("RUN SESSION", classes="sb-title")
            yield Static("", id="sb-session", classes="sb-body")
        with Vertical(classes="sb-section"):
            yield Static("AGENTS", id="sb-agents-title", classes="sb-title")
            yield Static("", id="sb-agents", classes="sb-body")
        with Vertical(classes="sb-section"):
            yield Static("TOPOLOGY HEALTH", classes="sb-title")
            yield Static("", id="sb-topology", classes="sb-body")
        with Vertical(classes="sb-section"):
            yield Static("SHARED STATE", classes="sb-title")
            yield Static("", id="sb-state", classes="sb-body")
        with Vertical(classes="sb-section"):
            yield Static("LEDGER", classes="sb-title")
            yield Static("", id="sb-ledger", classes="sb-body")

    def update_state(
        self,
        inspection: RunInspection | None,
        stats: SidebarStats,
        *,
        busy_agents: set[str],
        agent_state_overrides: dict[str, AgentLifecycleState],
    ) -> None:
        if inspection is None:
            return
        run_state = inspection.run.state.value.upper()
        state_color = "green" if run_state == "RUNNING" else "yellow"
        self.query_one("#sb-session", Static).update(
            f"Substrate  [bold]{escape(inspection.run.substrate)}[/bold]\n"
            f"Mode       [bold]{escape(inspection.coordination_mode)}[/bold]\n"
            f"State      [{state_color}]● {run_state}[/{state_color}]"
        )

        self.query_one("#sb-agents-title", Static).update(
            f"AGENTS ({len(inspection.agents)})"
        )
        agent_lines: list[str] = []
        for agent in inspection.agents:
            eff_state = agent_state_overrides.get(agent.id, agent.state)
            if eff_state == AgentLifecycleState.PAUSED:
                indicator, label = "[yellow]⏸[/yellow]", "paused"
            elif eff_state == AgentLifecycleState.FAILED:
                indicator, label = "[red]✕[/red]", "failed"
            elif eff_state == AgentLifecycleState.STOPPED:
                indicator, label = "[dim]○[/dim]", "stopped"
            elif agent.id in busy_agents:
                indicator, label = "[cyan]◉[/cyan]", "busy"
            else:
                indicator, label = "[green]●[/green]", "idle"
            badge = short_exec_badge(agent)
            agent_lines.append(
                f"{indicator} {escape(agent.id)} [dim]{badge}·{label}[/dim]"
            )
        self.query_one("#sb-agents", Static).update(
            "\n".join(agent_lines) or "[dim]none[/dim]"
        )

        counts_up: Counter[ResourceKind] = Counter()
        counts_down: Counter[ResourceKind] = Counter()
        down_names: list[str] = []
        for res in inspection.resources:
            if res.state == ResourceOperationalState.UP:
                counts_up[res.kind] += 1
            else:
                counts_down[res.kind] += 1
                down_names.append(f"{res.name} ({res.state.value})")
        topo_lines: list[str] = []
        for label_name, kind in (
            ("Switches", ResourceKind.SWITCH),
            ("Hosts", ResourceKind.HOST),
            ("Links", ResourceKind.LINK),
        ):
            up = counts_up[kind]
            down = counts_down[kind]
            if up or down:
                suffix = f" [red]{down} down[/red]" if down else ""
                topo_lines.append(f"{label_name:8} {up} up{suffix}")
        for name in down_names[:4]:
            topo_lines.append(f"[red]✕[/red] [dim]{escape(name)}[/dim]")
        self.query_one("#sb-topology", Static).update(
            "\n".join(topo_lines) or "[dim]no resources[/dim]"
        )

        state_lines: list[str] = []
        for scope, entries in inspection.shared_state.items():
            for key, entry in list(entries.items())[-4:]:
                raw = json.dumps(entry.value, ensure_ascii=False)
                if len(raw) > 18:
                    raw = raw[:17] + "…"
                prefix = "" if scope == "run" else f"{scope}:"
                state_lines.append(f"[dim]{escape(prefix + key)}={escape(raw)}[/dim]")
        self.query_one("#sb-state", Static).update(
            "\n".join(state_lines[-5:]) or "[dim]empty[/dim]"
        )

        suppressed = (
            f"\nMuted      [dim]{stats.suppressed_events} events[/dim]"
            if stats.suppressed_events
            else ""
        )
        rollback_str = (
            f" · [yellow]{stats.rollback_count} rb[/yellow]"
            if stats.rollback_count
            else ""
        )
        self.query_one("#sb-ledger", Static).update(
            f"Calls      {stats.ok_count} ok · {stats.err_count} err{rollback_str}\n"
            f"Tokens     {stats.total_tokens:,}{suppressed}"
        )


class StatusFooter(Horizontal):
    """Single-line OpenCode-style status bar."""

    def compose(self) -> ComposeResult:
        yield Static(f"mininet-ai v{__version__}", id="footer-left")
        yield Static("", id="footer-right")

    def update_status(
        self,
        *,
        run_id: str,
        connected: bool,
        filter_mode: EventFilterMode,
        status_note: str | None = None,
    ) -> None:
        short_run = run_id if len(run_id) <= 28 else f"{run_id[:25]}…"
        left = f"[bold]mininet-ai[/bold] v{__version__} · {escape(short_run)}"
        if status_note:
            left += f" · [yellow]{escape(status_note)}[/yellow]"
        dot = "[green]●[/green] live" if connected else "[red]○[/red] disconnected"
        right = (
            f"{dot} · events:[bold]{filter_mode.value}[/bold] · "
            "[bold]ctrl+p[/bold] palette · [bold]ctrl+d[/bold] detach · [bold]/stop[/bold]"
        )
        self.query_one("#footer-left", Static).update(Text.from_markup(left))
        self.query_one("#footer-right", Static).update(Text.from_markup(right))
