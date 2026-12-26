"""Unit tests for console view models, event filtering, and ledger hydration."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from mininet_ai.audit import AuditEvent, AuditEventType
from mininet_ai.console.history import load_console_history
from mininet_ai.console.models import (
    EventFilterMode,
    agent_color_variant,
    classify_stream_background_strip,
    extract_leading_agent_mention,
    format_invocation_proposals,
    parse_slash_input,
)
from mininet_ai.runtime.contracts import (
    ContinuousInvocationRecord,
    RuntimeEvent,
    RuntimeEventType,
)
from mininet_ai.runtime.ledger import LedgerEntry, RunManifest, SQLiteRunLedger
from mininet_ai.sdk import (
    ActionProposal,
    AgentInvocationResult,
    AgentResponse,
    InvocationStatus,
)
from mininet_ai.substrates import (
    ActionResult,
    ActionStatus,
    MutationEffects,
    RollbackResult,
    RuntimeIssue,
)
from tests.agents.test_runtime import configured_plan

NOW = datetime(2026, 12, 25, 20, 0, tzinfo=UTC)


class ConsoleModelsAndHistoryTests(unittest.TestCase):
    def test_agent_color_and_mentions_and_slash_parsing(self) -> None:
        manuals = ("global", "ctrl-s1", "ctrl-s2")
        self.assertEqual(agent_color_variant("global", manuals), "agent-primary")
        self.assertEqual(agent_color_variant("ctrl-s1", manuals), "agent-alt")
        self.assertEqual(agent_color_variant("ctrl-s2", manuals), "agent-tertiary")
        self.assertEqual(agent_color_variant(None, ()), "agent-obs")

        self.assertEqual(
            extract_leading_agent_mention("@ctrl-s1 reroute h1", manuals),
            ("ctrl-s1", "reroute h1"),
        )
        self.assertEqual(
            extract_leading_agent_mention("@s1 check status", manuals),
            (None, "@s1 check status"),
        )
        self.assertEqual(parse_slash_input("/pause s1-guard"), ("/pause", "s1-guard"))
        self.assertIsNone(parse_slash_input("hello world"))

    def test_format_invocation_proposals_pass_reject_and_rollback(self) -> None:
        record = ContinuousInvocationRecord(
            eventId="evt-1",
            agentId="global",
            trigger="manual",
            result=AgentInvocationResult(
                invocationId="inv-1",
                runId="run-1",
                agentId="global",
                status=InvocationStatus.SUCCEEDED,
                startedAt=NOW,
                completedAt=NOW,
                response=AgentResponse(
                    message="done",
                    proposals=(
                        ActionProposal(
                            id="p1",
                            capability="flow.install",
                            target="s1",
                            arguments={"port": 2},
                        ),
                        ActionProposal(
                            id="p2",
                            capability="link.set",
                            target="s1-s2",
                            arguments={"state": "down"},
                        ),
                    ),
                ),
                actionResults=(
                    ActionResult(
                        run_id="run-1",
                        request_id="p1",
                        status=ActionStatus.SUCCEEDED,
                        completed_at=NOW,
                        changed=True,
                        effectLatencySeconds=0.018,
                    ),
                    ActionResult(
                        run_id="run-1",
                        request_id="p2",
                        status=ActionStatus.FAILED,
                        completed_at=NOW,
                        changed=False,
                        effects=MutationEffects.UNCHANGED,
                        rollback=RollbackResult(
                            status=ActionStatus.SUCCEEDED,
                            completedAt=NOW,
                            changed=True,
                        ),
                        issue=RuntimeIssue(
                            code="postcondition.failed", message="ping lost"
                        ),
                    ),
                ),
            ),
        )
        entries, rollbacks = format_invocation_proposals(record)
        self.assertEqual(rollbacks, 1)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].badge, "PASS")
        self.assertEqual(entries[0].duration_text, "18ms")
        self.assertEqual(entries[1].badge, "ROLLBACK")
        self.assertEqual(entries[1].badge_variant, "warn")

    def test_event_filter_modes(self) -> None:
        raw_obs = {
            "stream": "runtime_event",
            "event": {
                "type": RuntimeEventType.OBSERVATION_RECORDED.value,
                "source": "telemetry",
                "payload": {"observation": "counters", "targets": ["s1"]},
            },
        }
        detector = {
            "stream": "runtime_event",
            "event": {
                "type": RuntimeEventType.OBSERVATION_RECORDED.value,
                "source": "detector",
                "subject": "s1-guard",
                "payload": {"detector": "loss_high", "target": "s1"},
            },
        }
        self.assertEqual(
            classify_stream_background_strip(
                raw_obs, filter_mode=EventFilterMode.IMPORTANT
            )[0],
            False,
        )
        self.assertEqual(
            classify_stream_background_strip(raw_obs, filter_mode=EventFilterMode.ALL)[
                0
            ],
            True,
        )
        self.assertEqual(
            classify_stream_background_strip(
                detector, filter_mode=EventFilterMode.IMPORTANT
            )[0],
            True,
        )
        self.assertEqual(
            classify_stream_background_strip(
                detector, filter_mode=EventFilterMode.QUIET
            )[0],
            False,
        )

    def test_history_hydration_read_only_from_ledger(self) -> None:
        plan = configured_plan({"message": "ok"})
        with TemporaryDirectory() as temporary:
            ledger_path = Path(temporary) / "ledger.sqlite3"
            ledger = SQLiteRunLedger(ledger_path)
            try:
                ledger.create_run(
                    RunManifest.from_plan("run-hist", plan, created_at=NOW)
                )
                ledger.append(
                    LedgerEntry.from_runtime_event(
                        RuntimeEvent(
                            eventId="ev-1",
                            runId="run-hist",
                            type=RuntimeEventType.MANUAL_INTENT,
                            source="terminal",
                            subject="switch-router@s1",
                            occurredAt=NOW,
                            observedAt=NOW,
                            sequence=0,
                            payload={
                                "agentId": "switch-router@s1",
                                "intent": "check routes",
                            },
                        )
                    )
                )
                ledger.append(
                    LedgerEntry.from_audit_event(
                        AuditEvent(
                            recordedAt=NOW,
                            type=AuditEventType.AGENT_COMPLETED,
                            runId="run-hist",
                            invocationId="inv-1",
                            agentId="switch-router@s1",
                            data={
                                "response": {"message": "routes look healthy"},
                                "runtime": {
                                    "model": "deterministic",
                                    "modelProvider": "mock",
                                    "metrics": {
                                        "durationSeconds": 0.4,
                                        "totalTokens": 42,
                                    },
                                },
                            },
                        )
                    )
                )
                # Read while writer connection is still open (mode=ro)
                turns = load_console_history(ledger_path, "run-hist")
            finally:
                ledger.close()

        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0].role, "user")
        self.assertEqual(turns[0].text, "check routes")
        self.assertEqual(turns[1].role, "agent")
        self.assertEqual(turns[1].text, "routes look healthy")
        self.assertEqual(turns[1].tokens, 42)
