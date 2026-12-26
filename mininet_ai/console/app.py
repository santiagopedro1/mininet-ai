"""Main Textual application for the Mininet-AI interactive console."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import OptionList, TextArea

from mininet_ai.audit import AuditEventType
from mininet_ai.console.client import (
    ConsoleBridge,
    ControlCompleted,
    InspectionUpdated,
    IntentSubmitted,
    ShutdownFinished,
    StreamDisconnected,
    StreamFrameReceived,
)
from mininet_ai.console.commands import (
    SLASH_COMMANDS,
    ConsoleCommandProvider,
    filter_slash_commands,
)
from mininet_ai.console.history import load_console_history
from mininet_ai.console.models import (
    ConsoleExitAction,
    EventFilterMode,
    SidebarStats,
    TranscriptTurn,
    classify_stream_background_strip,
    extract_invocation_tokens,
    extract_leading_agent_mention,
    format_invocation_footer,
    format_invocation_proposals,
    parse_slash_input,
    short_exec_badge,
)
from mininet_ai.console.widgets import (
    AgentTurnCard,
    ComposerBox,
    ComposerCycleAgent,
    ComposerInput,
    ComposerSubmit,
    EventStrip,
    HeroShortcuts,
    HeroView,
    PopoverMenu,
    SessionSidebar,
    StatusFooter,
    UserTurnCard,
)
from mininet_ai.runtime.contracts import (
    AgentLifecycleState,
    ContinuousInvocationRecord,
)
from mininet_ai.runtime.control import AgentSummary, RunInspection
from mininet_ai.sdk import InvocationStatus

_SIDEBAR_AUTO_HIDE_WIDTH = 95


class MininetAIConsoleApp(App[ConsoleExitAction]):
    """OpenCode-inspired interactive operator console for a live Mininet-AI run."""

    CSS_PATH = "theme.tcss"
    COMMANDS = App.COMMANDS | {ConsoleCommandProvider}
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+p", "command_palette", "Commands", show=False),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar", show=False),
        Binding("ctrl+o", "toggle_last_proposals", "Proposals", show=False),
        Binding("ctrl+c", "clear_or_unwait", "Clear", show=False, priority=True),
        Binding("ctrl+d", "detach_console", "Detach", show=False, priority=True),
    ]

    def __init__(
        self,
        inspection: RunInspection,
        *,
        control_dir: Path | None = None,
        initial_filter: EventFilterMode = EventFilterMode.IMPORTANT,
        history: list[TranscriptTurn] | None = None,
        load_history_from_ledger: bool = True,
    ) -> None:
        super().__init__()
        self.inspection = inspection
        self._control_dir = control_dir
        self._filter_mode = initial_filter
        self._stats = SidebarStats()
        self._connected = True
        self._shutting_down = False
        self._manual_agents: tuple[str, ...] = tuple(
            agent.id for agent in inspection.agents if agent.accepts_manual_intent
        )
        self._target_agent_id: str | None = (
            inspection.entry_agent_id
            if inspection.entry_agent_id in self._manual_agents
            else (self._manual_agents[0] if self._manual_agents else None)
        )
        self._busy_agents: set[str] = set()
        self._agent_state_overrides: dict[str, AgentLifecycleState] = {}
        self._pending_cards: dict[str, AgentTurnCard] = {}  # event_id -> card
        self._turn_cards: dict[str, AgentTurnCard] = {}  # turn_id -> card
        self._active_agent_card_by_inv: dict[str, AgentTurnCard] = {}
        self._last_agent_card: AgentTurnCard | None = None
        self._last_agent_message: str = ""
        self._has_transcript_items = False
        self._sidebar_user_forced: bool | None = None
        self._suppress_next_popover = False
        self._status_note: str | None = None
        self._bridge = ConsoleBridge(self, inspection.run.id, control_dir=control_dir)
        if history is not None:
            self._initial_history = history
        elif load_history_from_ledger and inspection.ledger_db:
            self._initial_history = load_console_history(
                inspection.ledger_db, inspection.run.id
            )
        else:
            self._initial_history = []

    @property
    def target_agent_id(self) -> str | None:
        return self._target_agent_id

    @property
    def filter_mode(self) -> EventFilterMode:
        return self._filter_mode

    @property
    def has_transcript_items(self) -> bool:
        return self._has_transcript_items

    def compose(self) -> ComposeResult:
        with Horizontal(id="workspace"):
            with Vertical(id="main-column", classes="hero-mode"):
                yield HeroView(self.inspection)
                yield VerticalScroll(id="transcript-view", classes="hidden")
                yield PopoverMenu()
                with Vertical(id="composer-anchor", classes="hero-mode"):
                    yield ComposerBox()
                yield HeroShortcuts()
            yield SessionSidebar()
        yield StatusFooter()

    def on_mount(self) -> None:
        self._update_composer_target()
        self._refresh_sidebar()
        self._refresh_footer()
        self._apply_sidebar_visibility()

        if self._initial_history:
            self._enter_transcript_mode()
            for turn in self._initial_history:
                if turn.role == "user":
                    self._mount_user_turn(turn)
                elif turn.role == "agent":
                    card = self._mount_agent_turn(turn)
                    self._last_agent_card = card
                    if turn.text:
                        self._last_agent_message = turn.text
                    self._stats.total_tokens += turn.tokens
                    if turn.status == "succeeded":
                        self._stats.ok_count += 1
                    elif turn.status in {"failed", "rejected"}:
                        self._stats.err_count += 1
            self._refresh_sidebar()

        self.query_one(ComposerInput).focus()
        self._bridge.start_stream()

    def on_resize(self, event: events.Resize) -> None:
        del event
        self._apply_sidebar_visibility()

    def on_unmount(self) -> None:
        self._bridge.close()

    def _agent_by_id(self, agent_id: str | None) -> AgentSummary | None:
        if agent_id is None:
            return None
        for agent in self.inspection.agents:
            if agent.id == agent_id:
                return agent
        return None

    def _update_composer_target(self) -> None:
        composer = self.query_one(ComposerBox)
        composer.update_target(
            self._agent_by_id(self._target_agent_id), self._manual_agents
        )

    def _refresh_sidebar(self) -> None:
        sidebar = self.query_one(SessionSidebar)
        sidebar.update_state(
            self.inspection,
            self._stats,
            busy_agents=self._busy_agents,
            agent_state_overrides=self._agent_state_overrides,
        )

    def _refresh_footer(self) -> None:
        footer = self.query_one(StatusFooter)
        footer.update_status(
            run_id=self.inspection.run.id,
            connected=self._connected,
            filter_mode=self._filter_mode,
            status_note=self._status_note,
        )

    def _apply_sidebar_visibility(self) -> None:
        sidebar = self.query_one(SessionSidebar)
        if self._sidebar_user_forced is True:
            sidebar.remove_class("hidden")
        elif self._sidebar_user_forced is False or (
            self.size.width and self.size.width < _SIDEBAR_AUTO_HIDE_WIDTH
        ):
            sidebar.add_class("hidden")
        else:
            sidebar.remove_class("hidden")

    def _enter_transcript_mode(self) -> None:
        if self._has_transcript_items:
            return
        self._has_transcript_items = True
        self.query_one("#main-column", Vertical).remove_class("hero-mode")
        self.query_one("#composer-anchor", Vertical).remove_class("hero-mode")
        self.query_one("#hero-view", HeroView).add_class("hidden")
        self.query_one("#hero-shortcuts", HeroShortcuts).add_class("hidden")
        self.query_one("#transcript-view", VerticalScroll).remove_class("hidden")

    def _mount_user_turn(self, turn: TranscriptTurn) -> UserTurnCard:
        self._enter_transcript_mode()
        transcript = self.query_one("#transcript-view", VerticalScroll)
        card = UserTurnCard(turn)
        transcript.mount(card)
        transcript.scroll_end(animate=False)
        return card

    def _mount_agent_turn(self, turn: TranscriptTurn) -> AgentTurnCard:
        self._enter_transcript_mode()
        transcript = self.query_one("#transcript-view", VerticalScroll)
        card = AgentTurnCard(turn)
        transcript.mount(card)
        transcript.scroll_end(animate=False)
        return card

    def _mount_event_strip(self, text: str) -> None:
        self._enter_transcript_mode()
        transcript = self.query_one("#transcript-view", VerticalScroll)
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        transcript.mount(EventStrip(ts, text))
        transcript.scroll_end(animate=False)

    def _mount_system_note(self, title: str, markdown_body: str) -> None:
        turn = TranscriptTurn(
            turn_id=f"sys-{uuid.uuid4().hex[:8]}",
            role="agent",
            agent_id=title,
            timestamp=datetime.now(UTC),
            text=markdown_body,
            status="info",
            footer_meta="console · local view",
        )
        self._mount_agent_turn(turn)

    # ------------------------------------------------------------------
    # Key actions (exact D4 lifecycle semantics)
    # ------------------------------------------------------------------

    def action_toggle_sidebar(self) -> None:
        sidebar = self.query_one(SessionSidebar)
        currently_hidden = sidebar.has_class("hidden")
        self._sidebar_user_forced = currently_hidden
        self._apply_sidebar_visibility()

    def action_toggle_last_proposals(self) -> None:
        if self._last_agent_card is None:
            self.notify("No agent turn with proposals yet.")
            return
        if not self._last_agent_card.toggle_all_proposals():
            self.notify("Last turn has no proposals or delegations.")

    def action_clear_or_unwait(self) -> None:
        """Ctrl+C clears input or dismisses visual wait — NEVER stops or exits."""
        popover = self.query_one("#popover-menu", PopoverMenu)
        if popover.is_open:
            popover.hide_menu()
        composer_input = self.query_one(ComposerInput)
        if composer_input.text:
            composer_input.text = ""
            self.notify(
                "Input cleared (Ctrl+D to detach, /stop to shut down)",
                timeout=3,
            )
            return
        if self._pending_cards:
            self._status_note = "wait dismissed (run continues)"
            self._refresh_footer()
            self.notify(
                "Visual wait dismissed; experiment continues running. "
                "Use Ctrl+D to detach or /stop to shut down.",
                timeout=3,
            )
        else:
            self.notify("Use Ctrl+D to detach or /stop to shut down.", timeout=2.5)

    def action_detach_console(self) -> None:
        """Ctrl+D and /detach ALWAYS detach without stopping the experiment."""
        if self._shutting_down:
            return
        self._bridge.close()
        self.exit(ConsoleExitAction(kind="detach", run_id=self.inspection.run.id))

    # ------------------------------------------------------------------
    # Autocomplete popover for `/` and `@`
    # ------------------------------------------------------------------

    @on(TextArea.Changed, "#composer-input")
    def _on_composer_changed(self, event: TextArea.Changed) -> None:
        line_count = max(1, event.text_area.text.count("\n") + 1)
        event.text_area.styles.height = min(6, max(2, line_count + 1))
        self._update_popover(event.text_area.text)

    def _update_popover(self, text: str) -> None:
        popover = self.query_one("#popover-menu", PopoverMenu)
        if self._suppress_next_popover:
            self._suppress_next_popover = False
            popover.hide_menu()
            return
        if not text:
            popover.hide_menu()
            return
        if text.startswith("/") and " " not in text and "\n" not in text:
            matches = filter_slash_commands(text)
            popover.set_items(
                [(cmd.name, f"{cmd.usage:30} {cmd.description}") for cmd in matches]
            )
            return
        token = text.split()[-1] if text.split() else ""
        if token.startswith("@") and not text.endswith(" "):
            needle = token[1:].lower()
            items: list[tuple[str, str]] = []
            for agent in self.inspection.agents:
                if needle in agent.id.lower():
                    kind_label = (
                        f"{short_exec_badge(agent)} · manual"
                        if agent.accepts_manual_intent
                        else f"{short_exec_badge(agent)} · auto"
                    )
                    items.append((f"@{agent.id}", f"@{agent.id:26} [{kind_label}]"))
            for res in self.inspection.resources:
                if needle in res.name.lower():
                    items.append(
                        (
                            f"@{res.name}",
                            f"@{res.name:26} [{res.kind.value} · {res.state.value}]",
                        )
                    )
            popover.set_items(items[:12])
            return
        popover.hide_menu()

    def accept_popover_selection(self) -> None:
        popover = self.query_one("#popover-menu", PopoverMenu)
        selected = popover.selected_value()
        if selected is None:
            return
        composer_input = self.query_one(ComposerInput)
        current = composer_input.text
        self._suppress_next_popover = True
        if selected.startswith("/"):
            needs_arg = selected in {
                "/target",
                "/pause",
                "/resume",
                "/cancel",
                "/events",
            }
            composer_input.text = f"{selected} " if needs_arg else selected
        else:
            idx = current.rfind("@")
            if idx >= 0:
                composer_input.text = f"{current[:idx]}{selected} "
            else:
                composer_input.text = f"{current}{selected} "
        end_row = len(composer_input.text.splitlines()) - 1
        end_col = (
            len(composer_input.text.splitlines()[-1]) if composer_input.text else 0
        )
        composer_input.move_cursor((max(0, end_row), end_col))
        popover.hide_menu()

    @on(OptionList.OptionSelected, "#popover-menu")
    def _on_popover_selected(self, event: OptionList.OptionSelected) -> None:
        del event
        self.accept_popover_selection()
        self.query_one(ComposerInput).focus()

    # ------------------------------------------------------------------
    # Composer submission & agent cycling
    # ------------------------------------------------------------------

    def on_composer_cycle_agent(self, message: ComposerCycleAgent) -> None:
        if not self._manual_agents:
            self.notify("Observer mode: no manual agents in this experiment.")
            return
        if self._target_agent_id in self._manual_agents:
            idx = self._manual_agents.index(self._target_agent_id)
            step = -1 if message.reverse else 1
            self._target_agent_id = self._manual_agents[
                (idx + step) % len(self._manual_agents)
            ]
        else:
            self._target_agent_id = self._manual_agents[0]
        self._update_composer_target()

    def on_composer_submit(self, message: ComposerSubmit) -> None:
        text = message.text.strip()
        if not text:
            return
        slash = parse_slash_input(text)
        if slash is not None:
            cmd, args = slash
            self.execute_slash_command(cmd, args)
            return

        if self._shutting_down:
            self.notify("Experiment is stopping; cannot submit new intents.")
            return

        explicit_agent, body = extract_leading_agent_mention(text, self._manual_agents)
        target = explicit_agent or self._target_agent_id
        if target is None or not self._manual_agents:
            self._mount_system_note(
                "observer",
                "This experiment has no manual-trigger agents (`observer` mode). "
                "Use `/topology`, `/agents`, `/state`, `/events`, or `Ctrl+P` to inspect it.",
            )
            return
        if explicit_agent is not None and not body:
            self._target_agent_id = explicit_agent
            self._update_composer_target()
            self.notify(f"Switched target agent to @{explicit_agent}")
            return
        if explicit_agent is not None:
            self._target_agent_id = explicit_agent
            self._update_composer_target()

        now = datetime.now(UTC)
        turn_id = f"turn-{uuid.uuid4().hex[:8]}"
        user_turn = TranscriptTurn(
            turn_id=turn_id,
            role="user",
            agent_id=target,
            timestamp=now,
            text=body,
            status="succeeded",
        )
        self._mount_user_turn(user_turn)

        agent_turn = TranscriptTurn(
            turn_id=turn_id,
            role="agent",
            agent_id=target,
            timestamp=now,
            text="",
            status="queued",
        )
        agent_card = self._mount_agent_turn(agent_turn)
        self._turn_cards[turn_id] = agent_card
        self._last_agent_card = agent_card
        self._bridge.submit_intent(turn_id, target, body)

    # ------------------------------------------------------------------
    # Slash commands
    # ------------------------------------------------------------------

    def execute_slash_command(self, cmd: str, args: str) -> None:
        if cmd == "/help":
            lines = [
                f"- `{item.usage}` — {item.description}" for item in SLASH_COMMANDS
            ]
            lines.append("")
            lines.append(
                "**Keybindings:** `Tab` switch agent · `Ctrl+P` palette · "
                "`Ctrl+B` sidebar · `Ctrl+O` toggle proposals · "
                "`Ctrl+C` clear input · `Ctrl+D` detach"
            )
            self._mount_system_note("help", "\n".join(lines))
        elif cmd == "/agents":
            lines = [
                "| Agent | Exec | Manual | State | Model |",
                "| --- | --- | --- | --- | --- |",
            ]
            for agent in self.inspection.agents:
                state = self._agent_state_overrides.get(agent.id, agent.state).value
                model = (
                    f"{agent.model_provider}/{agent.model_name}"
                    if agent.model_provider and agent.model_name
                    else (agent.model_name or agent.model_provider or "-")
                )
                manual = "yes" if agent.accepts_manual_intent else "no"
                lines.append(
                    f"| `{agent.id}` | {short_exec_badge(agent)} | {manual} | `{state}` | `{model}` |"
                )
            self._mount_system_note("agents", "\n".join(lines))
        elif cmd == "/target":
            target = args.lstrip("@").strip()
            if not target:
                self.notify(f"Current target: {self._target_agent_id or 'observer'}")
                return
            if target not in self._manual_agents:
                self.notify(
                    f"Agent {target!r} does not accept manual intents.",
                    severity="error",
                )
                return
            self._target_agent_id = target
            self._update_composer_target()
            self.notify(f"Target switched to @{target}")
        elif cmd == "/topology":
            lines = ["| Resource | Kind | State |", "| --- | --- | --- |"]
            for res in self.inspection.resources:
                lines.append(
                    f"| `{res.name}` | {res.kind.value} | `{res.state.value}` |"
                )
            self._mount_system_note(
                "topology", "\n".join(lines) if len(lines) > 2 else "No resources."
            )
            self._bridge.request_inspect()
        elif cmd == "/state":
            lines: list[str] = []
            for scope, entries in self.inspection.shared_state.items():
                for key, entry in entries.items():
                    lines.append(
                        f"- `{scope}:{key}` = `{entry.value}` (v{entry.version} by `{entry.updated_by}`)"
                    )
            self._mount_system_note(
                "shared-state", "\n".join(lines) or "Shared operational state is empty."
            )
            self._bridge.request_inspect()
        elif cmd == "/last":
            self.action_toggle_last_proposals()
        elif cmd == "/events":
            mode_str = args.strip().lower()
            try:
                mode = EventFilterMode(mode_str)
            except ValueError:
                self.notify(
                    f"Usage: /events <important|quiet|all> (current: {self._filter_mode.value})",
                    severity="warning",
                )
                return
            self._filter_mode = mode
            self._refresh_footer()
            self.notify(f"Background events filter: {mode.value}")
        elif cmd in {"/pause", "/resume", "/cancel"}:
            target = args.lstrip("@").strip()
            if not target:
                self.notify(f"Usage: {cmd} <agent-id>", severity="warning")
                return
            action = cmd[1:]
            self._bridge.send_control(action, agent_id=target)  # type: ignore[arg-type]
        elif cmd == "/sidebar":
            self.action_toggle_sidebar()
        elif cmd == "/copy":
            if not self._last_agent_message:
                self.notify("No agent response to copy yet.")
                return
            self.copy_to_clipboard(self._last_agent_message)
            self.notify("Copied last agent response to clipboard.")
        elif cmd == "/detach":
            self.action_detach_console()
        elif cmd in {"/stop", "/exit"}:
            self._begin_shutdown()
        else:
            self.notify(
                f"Unknown command {cmd!r}. Type /help for available commands.",
                severity="warning",
            )

    def _begin_shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._status_note = "Stopping experiment and verifying cleanup..."
        self._refresh_footer()
        self._mount_system_note(
            "shutdown", "Stopping experiment and verifying cleanup..."
        )
        self._bridge.stop_and_wait()

    # ------------------------------------------------------------------
    # Bridge message handlers
    # ------------------------------------------------------------------

    def on_intent_submitted(self, message: IntentSubmitted) -> None:
        card = self._turn_cards.pop(message.turn_id, None)
        if message.error is not None:
            self._stats.err_count += 1
            if card is not None:
                card.finalize(
                    status="failed",
                    text=f"**Submit failed:** {message.error}",
                    proposals=[],
                    footer_meta=f"▣ {message.agent_id} · submit failed",
                )
            self._refresh_sidebar()
            return
        if message.event is not None and card is not None:
            card.turn.event_id = message.event.event_id
            card.append_live_step(f"queued ({message.event.event_id[:14]})")
            self._pending_cards[message.event.event_id] = card

    def on_control_completed(self, message: ControlCompleted) -> None:
        if message.error is not None:
            self.notify(f"{message.action} failed: {message.error}", severity="error")
            return
        if message.action == "pause" and message.agent_id:
            self._agent_state_overrides[message.agent_id] = AgentLifecycleState.PAUSED
            self.notify(f"Paused {message.agent_id}")
        elif message.action == "resume" and message.agent_id:
            self._agent_state_overrides[message.agent_id] = AgentLifecycleState.RUNNING
            self.notify(f"Resumed {message.agent_id}")
        elif message.action == "cancel" and message.agent_id:
            cancelled = bool((message.payload or {}).get("cancelled"))
            self.notify(
                f"Cancel {message.agent_id}: {'revoked active decision' if cancelled else 'no active decision'}"
            )
        self._refresh_sidebar()
        self._bridge.request_inspect()

    def on_inspection_updated(self, message: InspectionUpdated) -> None:
        self.inspection = message.inspection
        self._manual_agents = tuple(
            agent.id for agent in self.inspection.agents if agent.accepts_manual_intent
        )
        for agent in self.inspection.agents:
            self._agent_state_overrides[agent.id] = agent.state
        self._update_composer_target()
        self._refresh_sidebar()

    def on_stream_frame_received(self, message: StreamFrameReceived) -> None:
        frame = message.frame
        stream = frame.get("stream")

        if stream == "audit_event":
            event = frame.get("event")
            if isinstance(event, dict):
                self._handle_audit_frame(event)

        elif stream == "invocation_completed":
            raw_record = frame.get("record")
            if isinstance(raw_record, dict):
                try:
                    record = ContinuousInvocationRecord.model_validate(raw_record)
                except Exception:
                    record = None
                if record is not None:
                    self._handle_invocation_completed(record)
                    self._bridge.request_inspect()

        elif stream == "lifecycle":
            state = str(frame.get("state", ""))
            agent_id = frame.get("agentId")
            if isinstance(agent_id, str):
                if state == "agent.paused":
                    self._agent_state_overrides[agent_id] = AgentLifecycleState.PAUSED
                elif state == "agent.resumed":
                    self._agent_state_overrides[agent_id] = AgentLifecycleState.RUNNING
                self._refresh_sidebar()
            elif state == "stopping" and not self._shutting_down:
                self._status_note = "owner stopping..."
                self._refresh_footer()

        agent_id_hint = None
        if isinstance(frame.get("record"), dict):
            agent_id_hint = frame["record"].get("agentId")
        elif isinstance(frame.get("event"), dict):
            agent_id_hint = frame["event"].get("agentId") or frame["event"].get(
                "subject"
            )
        should_show, text = classify_stream_background_strip(
            frame,
            filter_mode=self._filter_mode,
            agent=self._agent_by_id(
                agent_id_hint if isinstance(agent_id_hint, str) else None
            ),
        )
        if should_show and text is not None:
            self._mount_event_strip(text)
        elif text is not None:
            self._stats.suppressed_events += 1
            self._refresh_sidebar()

    def _handle_audit_frame(self, event: dict[str, Any]) -> None:
        ev_type = str(event.get("type", ""))
        agent_id = str(event.get("agentId", ""))
        inv_id = str(event.get("invocationId", ""))
        raw_data = event.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}

        if ev_type == AuditEventType.AGENT_STARTED.value:
            self._busy_agents.add(agent_id)
            self._refresh_sidebar()
            if self._pending_cards:
                for card in self._pending_cards.values():
                    if (
                        card.turn.agent_id == agent_id
                        and inv_id not in self._active_agent_card_by_inv
                    ):
                        self._active_agent_card_by_inv[inv_id] = card
                        card.append_live_step("thinking...")
                        break
        elif ev_type == AuditEventType.MODEL_STARTED.value:
            card = self._active_agent_card_by_inv.get(inv_id)
            if card is not None:
                card.append_live_step("reasoning with model...")
        elif ev_type == AuditEventType.CAPABILITY_STARTED.value:
            card = self._active_agent_card_by_inv.get(inv_id)
            if card is not None:
                raw_prop = data.get("proposal")
                prop: dict[str, Any] = raw_prop if isinstance(raw_prop, dict) else {}
                cap = prop.get("capability", "capability")
                target = prop.get("target", "")
                card.append_live_step(f"running {cap} on {target}")
        elif ev_type == AuditEventType.CAPABILITY_COMPLETED.value:
            card = self._active_agent_card_by_inv.get(inv_id)
            if card is not None:
                raw_res = data.get("result")
                result: dict[str, Any] = raw_res if isinstance(raw_res, dict) else {}
                status = str(result.get("status", "completed")).upper()
                card.append_live_step(f"capability {status}")
        elif ev_type == AuditEventType.CAPABILITY_FAILED.value:
            card = self._active_agent_card_by_inv.get(inv_id)
            if card is not None:
                card.append_live_step(f"capability FAILED: {data.get('message', '')}")
        elif ev_type in {
            AuditEventType.AGENT_COMPLETED.value,
            AuditEventType.AGENT_FAILED.value,
        }:
            self._busy_agents.discard(agent_id)
            self._active_agent_card_by_inv.pop(inv_id, None)
            self._refresh_sidebar()

    def _handle_invocation_completed(self, record: ContinuousInvocationRecord) -> None:
        self._busy_agents.discard(record.agent_id)
        proposals, rollbacks = format_invocation_proposals(record)
        tokens = extract_invocation_tokens(record)
        self._stats.total_tokens += tokens
        self._stats.rollback_count += rollbacks
        if record.result.status == InvocationStatus.SUCCEEDED:
            self._stats.ok_count += 1
            card_status = "succeeded"
        elif record.result.status == InvocationStatus.REJECTED:
            self._stats.err_count += 1
            card_status = "rejected"
        else:
            self._stats.err_count += 1
            card_status = "failed"

        card = self._pending_cards.pop(record.event_id, None)
        if card is not None:
            response = record.result.response
            if response is not None and response.message:
                body = response.message
            elif record.result.issue is not None:
                body = (
                    f"**{record.result.status.value.title()}** "
                    f"(`{record.result.issue.code}`): {record.result.issue.message}"
                )
            else:
                body = f"Invocation {record.result.status.value}."
            footer = format_invocation_footer(
                self._agent_by_id(record.agent_id), record, tokens
            )
            card.finalize(
                status=card_status,
                text=body,
                proposals=proposals,
                footer_meta=footer,
            )
            self._last_agent_card = card
            self._last_agent_message = body
            self.query_one("#transcript-view", VerticalScroll).scroll_end(animate=False)
        if (
            not self._pending_cards
            and self._status_note == "wait dismissed (run continues)"
        ):
            self._status_note = None
            self._refresh_footer()
        self._refresh_sidebar()

    def on_stream_disconnected(self, message: StreamDisconnected) -> None:
        self._connected = False
        if not self._shutting_down:
            self._status_note = "disconnected"
            self.notify(
                f"Event stream disconnected: {message.reason}", severity="warning"
            )
        self._refresh_footer()

    def on_shutdown_finished(self, message: ShutdownFinished) -> None:
        self._bridge.close()
        self.exit(
            ConsoleExitAction(
                kind="stop" if message.ok else "error",
                run_id=self.inspection.run.id,
                message=message.message,
            )
        )


def run_console_app(
    inspection: RunInspection,
    *,
    control_dir: Path | None = None,
    initial_filter: EventFilterMode = EventFilterMode.IMPORTANT,
) -> ConsoleExitAction:
    """Launch the interactive Textual console and return its exit action."""
    app = MininetAIConsoleApp(
        inspection,
        control_dir=control_dir,
        initial_filter=initial_filter,
    )
    result = app.run()
    if result is None:
        return ConsoleExitAction(kind="detach", run_id=inspection.run.id)
    return result
