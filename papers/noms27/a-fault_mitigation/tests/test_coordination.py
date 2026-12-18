"""Offline end-to-end runtime coordination and PortStateWatcher tests.

Exercises real ``ExperimentRuntime``, ``CoordinationRuntime``,
``CapabilityEngine``, ``AuditRecorder``, and ``SQLiteRunLedger`` for both:
- ``distributed``: initiator ``switch-agent@s_u`` repairs ``s_u`` and delegates
  over the compiled ``peer`` edge to ``switch-agent@s_v`` (2 LLM calls/fault).
- ``hierarchical``: ``global-agent`` coordinates once (1 LLM call/fault) and
  delegates over ``parent`` edges to the real deterministic
  ``create_delegated_switch_executor`` on ``s_u`` and ``s_v`` (0 extra tokens).
Also tests ``PortStateWatcher`` detecting simulated ``UP -> DOWN`` transitions.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from time import monotonic
from typing import Any

import yaml
from agno.agent import Agent
from agno.models.response import ModelResponse
from noms27_usecasea.intent import (
    GLOBAL_AGENT_ID,
    build_distributed_fault_intent,
    build_hierarchical_global_intent,
    decode_intent,
    encode_intent,
    switch_agent_id,
)
from noms27_usecasea.model import Architecture
from noms27_usecasea.routing import select_link_faults
from noms27_usecasea.runner import (
    collect_ledger_token_usage,
    evaluate_mitigation_records,
    expected_root_requests,
)
from noms27_usecasea.spec import experiment_document
from noms27_usecasea.topology import build_mesh
from noms27_usecasea.watcher import (
    DetectedFaultEvent,
    PortStateWatcher,
    parse_down_interfaces,
)

from mininet_ai.agents import register_builtin_providers
from mininet_ai.agents.agno.models import DeterministicAgnoModel
from mininet_ai.audit import AuditRecorder
from mininet_ai.compiler import compile_experiment
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.ledger import LedgerAuditSink, SQLiteRunLedger
from mininet_ai.sdk import AgentContext, AgentExecutionDefinition, AgentResponse
from mininet_ai.substrates import FakeSubstrateRuntime


class _DynamicResponderModel(DeterministicAgnoModel):
    """Deterministic test Agno model that parses the live AgentContext intent."""

    def __init__(self, *, input_tokens: int, output_tokens: int) -> None:
        super().__init__(
            {"message": "placeholder"},
            usage={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            },
        )

    def _build_payload(self, messages: list[Any]) -> dict[str, Any]:
        context_obj: dict[str, Any] = {}
        for msg in reversed(messages):
            content = getattr(msg, "content", None)
            if isinstance(content, str):
                try:
                    parsed = json.loads(content)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and "intent" in parsed:
                    context_obj = parsed
                    break
        intent = decode_intent(str(context_obj["intent"]))
        mode = intent["mode"]
        if mode == "distributed-initiator":
            req = intent["requiredAction"]
            peer = intent["peerDelegation"]
            return {
                "message": (
                    f"Installing local detour on {req['target']} and notifying "
                    f"peer {peer['targetAgentId']}."
                ),
                "proposals": [
                    {
                        "id": req["proposalId"],
                        "capability": req["capability"],
                        "target": req["target"],
                        "arguments": req["arguments"],
                    }
                ],
                "delegations": [
                    {
                        "id": peer["delegationId"],
                        "targetAgentId": peer["targetAgentId"],
                        "intent": peer["delegatedIntent"],
                    }
                ],
                "sharedStateUpdates": [],
                "metadata": {},
            }
        if mode == "distributed-peer":
            req = intent["requiredAction"]
            return {
                "message": f"Installing peer-coordinated detour on {req['target']}.",
                "proposals": [
                    {
                        "id": req["proposalId"],
                        "capability": req["capability"],
                        "target": req["target"],
                        "arguments": req["arguments"],
                    }
                ],
                "delegations": [],
                "sharedStateUpdates": [],
                "metadata": {},
            }
        if mode == "hierarchical-global":
            return {
                "message": (
                    f"Coordinating detour for {intent['failedLink']} across "
                    f"{intent['adjacentSwitches']}."
                ),
                "proposals": [],
                "delegations": [
                    {
                        "id": item["delegationId"],
                        "targetAgentId": item["targetAgentId"],
                        "intent": item["delegatedIntent"],
                    }
                    for item in intent["endpointRepairs"]
                ],
                "sharedStateUpdates": [],
                "metadata": {},
            }
        raise AssertionError(f"unexpected intent mode: {mode!r}")

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        messages = (
            args[0]
            if args and isinstance(args[0], list)
            else kwargs.get("messages", [])
        )
        normalized = AgentResponse.model_validate(self._build_payload(messages))
        return ModelResponse(
            content=normalized.model_dump_json(by_alias=True),
            response_usage=self._usage,
        )


def create_mock_distributed_agent(
    definition: AgentExecutionDefinition,
) -> Agent:
    return Agent(
        id=definition.instance.id,
        name=definition.instance.id,
        model=_DynamicResponderModel(input_tokens=700, output_tokens=230),
        input_schema=AgentContext,
        output_schema=AgentResponse,
        structured_outputs=False,
        telemetry=False,
    )


def create_mock_global_agent(definition: AgentExecutionDefinition) -> Agent:
    return Agent(
        id=definition.instance.id,
        name=definition.instance.id,
        model=_DynamicResponderModel(input_tokens=1150, output_tokens=480),
        input_schema=AgentContext,
        output_schema=AgentResponse,
        structured_outputs=False,
        telemetry=False,
    )


def _run_offline_trial(
    tmp_path: Path,
    *,
    architecture: Architecture,
    n_switches: int,
    fault_count: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    mesh = build_mesh(n_switches)
    faults = select_link_faults(mesh, fault_count, seed=11)
    doc = experiment_document(mesh, architecture, driver="fake")
    if architecture == "distributed":
        doc["blueprints"][0]["implementation"]["entrypoint"] = (
            f"{__name__}:create_mock_distributed_agent"
        )
    else:
        # Keep the real deterministic child executor (`create_delegated_switch_executor`)
        # and only mock the Ollama Global Agent.
        doc["blueprints"][0]["implementation"]["entrypoint"] = (
            f"{__name__}:create_mock_global_agent"
        )

    tmp_path.mkdir(parents=True, exist_ok=True)
    spec_path = tmp_path / "experiment.yaml"
    spec_path.write_text(yaml.safe_dump(doc, sort_keys=False))
    plan = compile_experiment(spec_path)

    substrate = FakeSubstrateRuntime()
    registries = ProviderRegistries()
    register_builtin_providers(registries, substrate)
    ledger = SQLiteRunLedger(tmp_path / "ledger.sqlite3")
    audit = AuditRecorder(LedgerAuditSink(ledger))

    done = threading.Event()
    expected = expected_root_requests(architecture, fault_count)
    records: list[Any] = []
    ticks: list[float] = []
    lock = threading.Lock()

    def on_inv(record: Any) -> None:
        t = monotonic()
        with lock:
            records.append(record)
            ticks.append(t)
            if len(records) >= expected:
                done.set()

    runtime = ExperimentRuntime(
        plan,
        substrate,
        registries,
        audit=audit,
        ledger=ledger,
        invocation_listener=on_inv,
    )
    try:
        runtime.start()
        t0 = monotonic()
        if architecture == "distributed":
            for fault in faults:
                runtime.submit_intent(
                    switch_agent_id(fault.forward_repair.switch),
                    encode_intent(build_distributed_fault_intent(mesh, fault)),
                    source="test-fault-injector",
                )
        else:
            for fault in faults:
                runtime.submit_intent(
                    GLOBAL_AGENT_ID,
                    encode_intent(
                        build_hierarchical_global_intent(mesh, fault)
                    ),
                    source="test-fault-injector",
                )
        assert done.wait(timeout=15.0), "timed out waiting for coordination"
        evaluation = evaluate_mitigation_records(
            records,
            faults,
            injected_tick=t0,
            completion_ticks=ticks,
        )
        tokens = collect_ledger_token_usage(ledger, runtime.run.id)
    finally:
        runtime.stop()
        ledger.close()
    return evaluation, tokens


def test_distributed_single_fault_uses_peer_delegation_across_two_adjacent_agents(
    tmp_path: Path,
) -> None:
    evaluation, tokens = _run_offline_trial(
        tmp_path,
        architecture="distributed",
        n_switches=25,
        fault_count=1,
    )
    assert evaluation["allActionsSucceeded"] is True
    assert evaluation["mitigationTimeSeconds"] >= 0.0
    # Event-scoped activation + peer delegation: only 2 of 25 switch agents run.
    assert evaluation["activatedAgentCount"] == 2
    assert len(evaluation["actions"]) == 2
    assert tokens["available"] is True
    assert tokens["completedInvocations"] == 2
    assert tokens["inputTokens"] == 1400
    assert tokens["outputTokens"] == 460


def test_hierarchical_single_fault_uses_global_agent_plus_zero_token_child_executors(
    tmp_path: Path,
) -> None:
    evaluation, tokens = _run_offline_trial(
        tmp_path,
        architecture="hierarchical",
        n_switches=25,
        fault_count=1,
    )
    assert evaluation["allActionsSucceeded"] is True
    # Only global-agent + 2 delegated switch executors run (3 of 26 agents).
    assert evaluation["activatedAgentCount"] == 3
    assert GLOBAL_AGENT_ID in evaluation["activatedAgents"]
    assert len(evaluation["actions"]) == 2
    assert tokens["available"] is True
    assert tokens["completedInvocations"] == 3
    # Paper profile: hierarchical input tokens (1,150) < distributed (1,400)
    # because child executors don't run redundant LLM calls.
    assert tokens["inputTokens"] == 1150
    assert tokens["outputTokens"] == 480


def test_concurrent_faults_succeed_for_both_architectures(
    tmp_path: Path,
) -> None:
    dist_eval, dist_tok = _run_offline_trial(
        tmp_path / "dist",
        architecture="distributed",
        n_switches=25,
        fault_count=3,
    )
    assert dist_eval["allActionsSucceeded"] is True
    assert dist_eval["activatedAgentCount"] == 6
    assert dist_tok["completedInvocations"] == 6

    hier_eval, hier_tok = _run_offline_trial(
        tmp_path / "hier",
        architecture="hierarchical",
        n_switches=25,
        fault_count=3,
    )
    assert hier_eval["allActionsSucceeded"] is True
    assert hier_eval["activatedAgentCount"] == 7  # global + 6 distinct switches
    assert hier_tok["completedInvocations"] == 9  # 3 global + 6 child executors
    assert hier_tok["inputTokens"] == 3 * 1150
    assert hier_tok["outputTokens"] == 3 * 480


def test_port_state_watcher_detects_link_down_transition_once() -> None:
    mesh = build_mesh(25)
    faults = select_link_faults(mesh, 2, seed=5)
    f0, f1 = faults

    snapshots = iter(
        [
            # Poll 1: all links UP
            json.dumps(
                [
                    {"ifname": f0.link.a_adapter, "operstate": "UP", "flags": ["UP"]},
                    {"ifname": f1.link.a_adapter, "operstate": "UP", "flags": ["UP"]},
                ]
            ),
            # Poll 2: fault 0 goes DOWN
            json.dumps(
                [
                    {"ifname": f0.link.a_adapter, "operstate": "DOWN", "flags": []},
                    {"ifname": f1.link.a_adapter, "operstate": "UP", "flags": ["UP"]},
                ]
            ),
            # Poll 3: both fault 0 and fault 1 DOWN (fault 0 must not re-fire)
            json.dumps(
                [
                    {"ifname": f0.link.a_adapter, "operstate": "DOWN", "flags": []},
                    {
                        "ifname": f1.link.a_adapter,
                        "operstate": "LOWERLAYERDOWN",
                        "flags": ["UP"],
                    },
                ]
            ),
        ]
    )

    assert parse_down_interfaces(
        json.dumps([{"ifname": "s1-eth1", "operstate": "DOWN", "flags": []}])
    ) == {"s1-eth1"}

    seen: list[DetectedFaultEvent] = []
    watcher = PortStateWatcher(
        faults,
        read_links=lambda: next(snapshots),
        on_fault_detected=seen.append,
        poll_interval_seconds=0.05,
    )
    assert watcher.poll_once() == []
    assert [ev.fault.fault_id for ev in watcher.poll_once()] == [f0.fault_id]
    assert [ev.fault.fault_id for ev in watcher.poll_once()] == [f1.fault_id]
    assert len(seen) == 2
    assert watcher.poll_count == 3
