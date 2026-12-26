"""Tests for control.sock v2: inspect, discovery, control, and concurrent subscribe."""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mininet_ai.agents import register_builtin_providers
from mininet_ai.audit import AuditRecorder
from mininet_ai.experiment import ExperimentRuntime, ExperimentRuntimeState
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.contracts import AgentLifecycleState
from mininet_ai.runtime.control import (
    IntentClient,
    IntentControlError,
    IntentServer,
)
from mininet_ai.runtime.state import InMemorySharedStateStore
from mininet_ai.substrates import FakeSubstrateRuntime
from tests.agents.test_runtime import configured_plan


class ControlV2Tests(unittest.TestCase):
    def _make_owner(
        self,
        response: dict | None = None,
        *,
        shared_state: InMemorySharedStateStore | None = None,
        server_ref: list[IntentServer] | None = None,
    ) -> ExperimentRuntime:
        plan = configured_plan(response or {"message": "ok"})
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
            shared_state=shared_state,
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

    def test_inspect_with_and_without_run_id_and_list_active_runs(self) -> None:
        state1 = InMemorySharedStateStore()
        owner1 = self._make_owner(shared_state=state1)
        owner2 = self._make_owner()
        try:
            with TemporaryDirectory() as temporary:
                control_dir = Path(temporary) / "control"
                ledger_path = Path(temporary) / "ledger.sqlite3"
                with (
                    IntentServer(
                        owner1,
                        control_dir,
                        results_dir=Path(temporary),
                        ledger_db=ledger_path,
                    ),
                    IntentServer(owner2, control_dir),
                ):
                    client = IntentClient(control_dir)
                    inspected = client.inspect(owner1.run.id)
                    self.assertEqual(inspected.run.id, owner1.run.id)
                    self.assertEqual(inspected.plan_digest, owner1.run.plan_digest)
                    self.assertEqual(inspected.ledger_db, str(ledger_path.absolute()))
                    self.assertEqual(inspected.results_dir, str(Path(temporary).absolute()))
                    self.assertTrue(inspected.agents)
                    self.assertEqual(inspected.agents[0].state, AgentLifecycleState.RUNNING)
                    self.assertEqual(inspected.agents[0].execution_kind, "agno")
                    self.assertEqual(inspected.agents[0].model_provider, "mock")
                    self.assertTrue(inspected.agents[0].accepts_manual_intent)
                    self.assertTrue(inspected.resources)

                    # Discovery without runId works against a direct socket_path
                    sock_dir = next(
                        d for d in control_dir.iterdir() if d.is_dir()
                    )
                    by_sock = client.inspect(socket_path=sock_dir / "control.sock")
                    self.assertIn(by_sock.run.id, {owner1.run.id, owner2.run.id})

                    # Dead/stale directory is skipped by list_active_runs
                    stale_dir = control_dir / "stale0000000000000000000"
                    stale_dir.mkdir(mode=0o700)
                    (stale_dir / "control.sock").write_text("not a socket")

                    active = client.list_active_runs()
                    self.assertEqual(
                        {item.run.id for item in active},
                        {owner1.run.id, owner2.run.id},
                    )
        finally:
            if owner1.state == ExperimentRuntimeState.RUNNING:
                owner1.stop()
            if owner2.state == ExperimentRuntimeState.RUNNING:
                owner2.stop()

    def test_control_pause_resume_cancel_and_stop(self) -> None:
        stopped = threading.Event()
        owner = self._make_owner()
        try:
            with TemporaryDirectory() as temporary:
                control_dir = Path(temporary) / "control"
                with IntentServer(
                    owner, control_dir, on_stop_request=stopped.set
                ):
                    client = IntentClient(control_dir)
                    agent_id = owner.manual_agent_ids[0]

                    res = client.control(owner.run.id, "pause", agent_id=agent_id)
                    self.assertEqual(res["status"], "ok")
                    self.assertEqual(
                        owner.agent_states()[agent_id], AgentLifecycleState.PAUSED
                    )
                    inspected = client.inspect(owner.run.id)
                    self.assertEqual(
                        inspected.agents[0].state, AgentLifecycleState.PAUSED
                    )

                    res = client.control(owner.run.id, "resume", agent_id=agent_id)
                    self.assertEqual(res["status"], "ok")
                    self.assertEqual(
                        owner.agent_states()[agent_id], AgentLifecycleState.RUNNING
                    )

                    res = client.control(owner.run.id, "cancel", agent_id=agent_id)
                    self.assertFalse(res["cancelled"])

                    with self.assertRaises(IntentControlError):
                        client.control(owner.run.id, "pause")

                    res = client.control(owner.run.id, "stop")
                    self.assertEqual(res["status"], "stopping")
                    self.assertTrue(stopped.is_set())
        finally:
            if owner.state == ExperimentRuntimeState.RUNNING:
                owner.stop()

    def test_subscribe_streams_concurrently_without_blocking_submit_or_inspect(
        self,
    ) -> None:
        server_ref: list[IntentServer] = []
        owner = self._make_owner(
            {"message": "live reply"}, server_ref=server_ref
        )
        try:
            with TemporaryDirectory() as temporary:
                control_dir = Path(temporary) / "control"
                with IntentServer(owner, control_dir) as server:
                    server_ref.append(server)
                    client = IntentClient(control_dir)
                    received: list[dict] = []
                    done = threading.Event()

                    with client.subscribe(owner.run.id) as sub:
                        def reader() -> None:
                            for frame in sub:
                                received.append(frame)
                                if frame.get("stream") == "invocation_completed":
                                    done.set()
                                    break

                        t = threading.Thread(target=reader, daemon=True)
                        t.start()

                        # Concurrent inspect + submit while subscriber holds open socket
                        inspected = client.inspect(owner.run.id)
                        self.assertEqual(inspected.run.id, owner.run.id)
                        event = client.submit(
                            owner.run.id,
                            owner.manual_agent_ids[0],
                            "hello concurrent stream",
                        )
                        self.assertTrue(event.event_id)
                        self.assertTrue(
                            done.wait(timeout=5),
                            f"timed out waiting for invocation_completed; got {received}",
                        )
                        t.join(timeout=2)

                    streams = {frame.get("stream") for frame in received}
                    self.assertIn("runtime_event", streams)
                    self.assertIn("audit_event", streams)
                    self.assertIn("invocation_completed", streams)

                    # Abrupt close of subscriber must not affect owner
                    sub2 = client.subscribe(owner.run.id)
                    sub2.close()
                    time.sleep(0.05)
                    self.assertEqual(
                        client.inspect(owner.run.id).run.id, owner.run.id
                    )
        finally:
            if owner.state == ExperimentRuntimeState.RUNNING:
                owner.stop()
