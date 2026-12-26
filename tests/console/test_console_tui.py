"""Headless Textual Pilot tests for MininetAIConsoleApp."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mininet_ai.agents import register_builtin_providers
from mininet_ai.audit import AuditRecorder
from mininet_ai.console.app import MininetAIConsoleApp
from mininet_ai.console.models import EventFilterMode
from mininet_ai.console.widgets import (
    AgentTurnCard,
    ComposerBox,
    ComposerInput,
    HeroView,
    SessionSidebar,
    UserTurnCard,
)
from mininet_ai.experiment import ExperimentRuntime, ExperimentRuntimeState
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.control import IntentClient, IntentServer
from mininet_ai.substrates import FakeSubstrateRuntime
from tests.agents.test_runtime import configured_plan


class ConsoleTuiTests(unittest.IsolatedAsyncioTestCase):
    def _make_runtime(
        self,
        *,
        server_ref: list[IntentServer],
        response: dict | None = None,
    ) -> ExperimentRuntime:
        plan = configured_plan(response or {"message": "topology verified"})
        substrate = FakeSubstrateRuntime()
        registries = ProviderRegistries()
        register_builtin_providers(registries, substrate)

        class _ForwardingAudit:
            def write(self, event):
                if server_ref:
                    server_ref[0].publish_audit_event(event)

        owner = ExperimentRuntime(
            plan,
            substrate,
            registries,
            audit=AuditRecorder(_ForwardingAudit()),
            invocation_listener=lambda rec: (
                server_ref[0].publish_invocation_completed(rec) if server_ref else None
            ),
            runtime_event_listener=lambda ev: (
                server_ref[0].publish_runtime_event(ev) if server_ref else None
            ),
            runtime_issue_listener=lambda issue: (
                server_ref[0].publish_runtime_issue(issue) if server_ref else None
            ),
        )
        owner.start()
        return owner

    async def test_hero_to_chat_sidebar_ctrl_c_and_ctrl_d_detach(self) -> None:
        server_ref: list[IntentServer] = []
        owner = self._make_runtime(server_ref=server_ref)
        try:
            with TemporaryDirectory() as temporary:
                control_dir = Path(temporary) / "control"
                with IntentServer(owner, control_dir) as server:
                    server_ref.append(server)
                    inspection = IntentClient(control_dir).inspect(owner.run.id)
                    app = MininetAIConsoleApp(
                        inspection,
                        control_dir=control_dir,
                        load_history_from_ledger=False,
                    )
                    async with app.run_test(size=(120, 40)) as pilot:
                        # Starts in HeroView
                        self.assertFalse(
                            app.query_one("#hero-view", HeroView).has_class("hidden")
                        )
                        self.assertFalse(app.has_transcript_items)

                        # Ctrl+B toggles sidebar
                        sidebar = app.query_one(SessionSidebar)
                        self.assertFalse(sidebar.has_class("hidden"))
                        await pilot.press("ctrl+b")
                        self.assertTrue(sidebar.has_class("hidden"))
                        await pilot.press("ctrl+b")
                        self.assertFalse(sidebar.has_class("hidden"))

                        # Ctrl+C clears composer input without exiting or stopping runtime
                        composer = app.query_one(ComposerInput)
                        composer.text = "draft text"
                        await pilot.press("ctrl+c")
                        await pilot.pause()
                        self.assertEqual(composer.text, "")
                        self.assertEqual(owner.state, ExperimentRuntimeState.RUNNING)

                        # Submit first intent -> transitions to TranscriptView
                        composer.text = "inspect forwarding"
                        await pilot.press("enter")
                        for _ in range(40):
                            await pilot.pause(0.05)
                            cards = list(app.query(AgentTurnCard))
                            if cards and cards[-1].turn.status == "succeeded":
                                break
                        self.assertTrue(app.has_transcript_items)
                        self.assertTrue(
                            app.query_one("#hero-view", HeroView).has_class("hidden")
                        )
                        self.assertEqual(len(app.query(UserTurnCard)), 1)
                        agent_cards = list(app.query(AgentTurnCard))
                        self.assertEqual(len(agent_cards), 1)
                        self.assertEqual(agent_cards[0].turn.status, "succeeded")
                        self.assertIn("topology verified", agent_cards[0].turn.text)

                        # /events quiet updates filter mode
                        composer.text = "/events quiet"
                        await pilot.press("enter")
                        await pilot.pause()
                        self.assertEqual(app.filter_mode, EventFilterMode.QUIET)

                        # /pause and /resume update agent state
                        agent_id = owner.manual_agent_ids[0]
                        composer.text = f"/pause {agent_id}"
                        await pilot.press("enter")
                        for _ in range(20):
                            await pilot.pause(0.05)
                            if owner.agent_states()[agent_id].value == "paused":
                                break
                        self.assertEqual(owner.agent_states()[agent_id].value, "paused")
                        composer.text = f"/resume {agent_id}"
                        await pilot.press("enter")
                        for _ in range(20):
                            await pilot.pause(0.05)
                            if owner.agent_states()[agent_id].value == "running":
                                break
                        self.assertEqual(
                            owner.agent_states()[agent_id].value, "running"
                        )

                        # Ctrl+D detaches WITHOUT stopping the owner
                        await pilot.press("ctrl+d")
                        await pilot.pause()

                    self.assertIsNotNone(app.return_value)
                    assert app.return_value is not None
                    self.assertEqual(app.return_value.kind, "detach")
                    self.assertEqual(owner.state, ExperimentRuntimeState.RUNNING)
        finally:
            if owner.state == ExperimentRuntimeState.RUNNING:
                await asyncio.to_thread(owner.stop)

    async def test_slash_stop_triggers_graceful_shutdown(self) -> None:
        server_ref: list[IntentServer] = []
        stop_requested = asyncio.Event()
        owner = self._make_runtime(server_ref=server_ref)
        try:
            with TemporaryDirectory() as temporary:
                control_dir = Path(temporary) / "control"
                server_holder: list[IntentServer] = []

                def on_stop() -> None:
                    stop_requested.set()
                    if server_holder:
                        import threading

                        threading.Thread(
                            target=server_holder[0].close, daemon=True
                        ).start()

                server = IntentServer(owner, control_dir, on_stop_request=on_stop)
                server_holder.append(server)
                with server:
                    server_ref.append(server)
                    inspection = IntentClient(control_dir).inspect(owner.run.id)
                    app = MininetAIConsoleApp(
                        inspection,
                        control_dir=control_dir,
                        load_history_from_ledger=False,
                    )
                    async with app.run_test(size=(120, 40)) as pilot:
                        composer = app.query_one(ComposerInput)
                        composer.text = "/stop"
                        await pilot.press("enter")
                        for _ in range(40):
                            await pilot.pause(0.05)
                            if app.return_value is not None:
                                break
                    self.assertTrue(stop_requested.is_set())
                    self.assertIsNotNone(app.return_value)
                    assert app.return_value is not None
                    self.assertEqual(app.return_value.kind, "stop")
        finally:
            if owner.state == ExperimentRuntimeState.RUNNING:
                await asyncio.to_thread(owner.stop)

    async def test_tab_switches_observer_mode_safely(self) -> None:
        server_ref: list[IntentServer] = []
        owner = self._make_runtime(server_ref=server_ref)
        try:
            with TemporaryDirectory() as temporary:
                control_dir = Path(temporary) / "control"
                with IntentServer(owner, control_dir) as server:
                    server_ref.append(server)
                    inspection = IntentClient(control_dir).inspect(owner.run.id)
                    # Simulate zero manual agents -> observer mode
                    obs_agents = tuple(
                        agent.model_copy(update={"accepts_manual_intent": False})
                        for agent in inspection.agents
                    )
                    obs_inspection = inspection.model_copy(
                        update={"agents": obs_agents, "entry_agent_id": None}
                    )
                    app = MininetAIConsoleApp(
                        obs_inspection,
                        control_dir=control_dir,
                        load_history_from_ledger=False,
                    )
                    async with app.run_test(size=(120, 40)) as pilot:
                        self.assertIsNone(app.target_agent_id)
                        self.assertTrue(
                            app.query_one(ComposerBox).has_class("agent-obs")
                        )
                        await pilot.press("tab")
                        await pilot.pause()
                        self.assertIsNone(app.target_agent_id)

                        # Slash popover autocomplete with Tab submits on first Enter
                        composer = app.query_one(ComposerInput)
                        composer.text = "/to"
                        await pilot.pause()
                        await pilot.press("tab")
                        await pilot.pause()
                        self.assertEqual(composer.text, "/topology")
                        await pilot.press("enter")
                        await pilot.pause()
                        self.assertEqual(composer.text, "")
                        self.assertTrue(app.has_transcript_items)

                        # Full slash command typed directly submits on first Enter
                        before_cards = len(app.query(AgentTurnCard))
                        composer.text = "/help"
                        await pilot.pause()
                        await pilot.press("enter")
                        await pilot.pause()
                        self.assertEqual(composer.text, "")
                        self.assertEqual(
                            len(app.query(AgentTurnCard)), before_cards + 1
                        )
        finally:
            if owner.state == ExperimentRuntimeState.RUNNING:
                await asyncio.to_thread(owner.stop)
