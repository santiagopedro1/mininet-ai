"""Offline tests for the agentic intent, capability, and ExperimentRuntime wiring."""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest
import yaml
from agno.agent import Agent

from mininet_ai.agents import register_builtin_providers
from mininet_ai.agents.agno.models import DeterministicAgnoModel
from mininet_ai.compiler import compile_experiment
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.sdk import AgentContext, AgentResponse
from mininet_ai.specification.models import CapabilityDefinition
from mininet_ai.substrates.fake_runtime import FakeSubstrateRuntime

from noms27_usecasec.agents.intent import (
    build_path_intent,
    parse_path_choice,
    predicted_peak,
)
from noms27_usecasec.agents.path_capability import (
    PathInstaller,
    PathSelectionProvider,
    register_path_capability,
)
from noms27_usecasec.flows import traffic_matrix
from noms27_usecasec.install import install_commands
from noms27_usecasec.model import TrafficState
from noms27_usecasec.paths import candidate_paths
from noms27_usecasec.spec import (
    agentic_model,
    experiment_document,
    path_capability_document,
)
from noms27_usecasec.topology import build_fat_tree

K = 4


@pytest.fixture(scope="module")
def setup():
    tree = build_fat_tree(K)
    flow = traffic_matrix(tree, 2, 12.0, seed=7)[0]
    paths = candidate_paths(tree, flow.sender, flow.receiver)
    state = TrafficState({paths[0].forward_links[0]: 40.0}, capacity_mbps=100.0)
    return tree, flow, paths, state


def test_intent_carries_identical_candidate_inputs(setup):
    tree, flow, paths, state = setup
    intent = build_path_intent(flow, paths, state, tree)
    assert intent["apiVersion"] == "mininet-ai/path-selection-intent/v1alpha1"
    assert intent["flow"]["flowId"] == flow.flow_id
    assert [item["pathId"] for item in intent["candidates"]] == [
        path.path_id for path in paths
    ]
    first = intent["candidates"][0]
    assert first["predictedPeakUtilization"] == round(
        predicted_peak(flow, paths[0], state), 6
    )
    assert first["observedPeakUtilization"] == round(
        state.max_utilization(paths[0].forward_links), 6
    )


def test_parse_path_choice_rejects_unknown_or_extra_proposals(setup):
    _tree, flow, paths, _state = setup
    valid = AgentResponse(
        message="ok",
        proposals=[
            {
                "id": "p",
                "capability": "openflow.path.install",
                "target": "network",
                "arguments": {"flowId": flow.flow_id, "pathId": paths[0].path_id},
            }
        ],
    )
    assert (
        parse_path_choice(
            valid, expected_flow_id=flow.flow_id, candidates=paths
        )
        == paths[0].path_id
    )
    with pytest.raises(ValueError, match="exactly one"):
        parse_path_choice(
            AgentResponse(message="empty"),
            expected_flow_id=flow.flow_id,
            candidates=paths,
        )
    wrong = valid.model_copy(
        update={
            "proposals": (
                valid.proposals[0].model_copy(
                    update={
                        "arguments": {
                            "flowId": flow.flow_id,
                            "pathId": "not-a-candidate",
                        }
                    }
                ),
            )
        }
    )
    with pytest.raises(ValueError, match="unknown pathId"):
        parse_path_choice(
            wrong, expected_flow_id=flow.flow_id, candidates=paths
        )


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str) -> str:
        self.calls.append(argv)
        return ""


def test_path_installer_uses_the_shared_rule_builder(setup):
    tree, flow, paths, _state = setup
    recorder = Recorder()
    installer = PathInstaller(
        tree=tree,
        flows={flow.flow_id: flow},
        candidates={flow.flow_id: {path.path_id: path for path in paths}},
        command=recorder,
    )

    output = installer.install(flow.flow_id, paths[0].path_id)

    expected = install_commands(tree, flow, paths[0])
    assert recorder.calls == expected
    assert output["flowId"] == flow.flow_id
    assert output["pathId"] == paths[0].path_id
    assert output["ruleCount"] == len(expected)
    assert installer.path_for(flow.flow_id) is paths[0]

    recorder.calls.clear()
    installer.install(flow.flow_id, paths[1].path_id)
    assert installer.history[-1]["replacedPathId"] == paths[0].path_id
    assert len(recorder.calls) == 2 * len(expected)  # remove old, add new


def test_path_installer_rejects_an_unlisted_path(setup):
    tree, flow, paths, _state = setup
    installer = PathInstaller(
        tree=tree,
        flows={flow.flow_id: flow},
        candidates={flow.flow_id: {path.path_id: path for path in paths}},
        command=Recorder(),
    )
    with pytest.raises(ValueError, match="not a candidate"):
        installer.install(flow.flow_id, "h1>h2|invented")


def test_path_provider_returns_typed_action_failure(setup):
    tree, flow, paths, _state = setup
    installer = PathInstaller(
        tree=tree,
        flows={flow.flow_id: flow},
        candidates={flow.flow_id: {path.path_id: path for path in paths}},
        command=Recorder(),
    )
    provider = PathSelectionProvider(
        CapabilityDefinition.model_validate(path_capability_document()),
        installer,
    )

    class Proposal:
        arguments = {"flowId": flow.flow_id, "pathId": "invented"}

    with pytest.raises(Exception, match="not a candidate"):
        provider.execute(None, Proposal())


def test_agentic_agent_runs_through_experiment_runtime(
    setup, tmp_path, monkeypatch
):
    tree, flow, paths, state = setup

    def fake_factory(definition):
        return Agent(
            id=definition.instance.id,
            name=definition.instance.id,
            model=DeterministicAgnoModel(
                AgentResponse(
                    message=f"select {paths[1].path_id}",
                    proposals=[
                        {
                            "id": "p1",
                            "capability": "openflow.path.install",
                            "target": "network",
                            "arguments": {
                                "flowId": flow.flow_id,
                                "pathId": paths[1].path_id,
                            },
                        }
                    ],
                ),
                usage={"inputTokens": 200, "outputTokens": 25, "totalTokens": 225},
            ),
            input_schema=AgentContext,
            output_schema=AgentResponse,
            structured_outputs=False,
            telemetry=False,
        )

    monkeypatch.setattr(
        "mininet_ai.agents.agno.ollama_factory.create_deterministic_prompt_parsed_agent",
        fake_factory,
    )
    document = experiment_document(tree, "agentic", model=agentic_model())
    document["substrate"]["driver"] = "fake"
    source = tmp_path / "experiment.yaml"
    source.write_text(yaml.safe_dump(document, sort_keys=False))
    plan = compile_experiment(source)

    calls: list[tuple[str, ...]] = []
    installer = PathInstaller(
        tree=tree,
        flows={flow.flow_id: flow},
        candidates={flow.flow_id: {path.path_id: path for path in paths}},
        command=lambda *argv: calls.append(argv) or "",
    )
    substrate = FakeSubstrateRuntime()
    registries = ProviderRegistries()
    register_builtin_providers(registries, substrate)
    register_path_capability(registries, installer)
    done = threading.Event()
    records: list[Any] = []

    def listener(record):
        records.append(record)
        done.set()

    runtime = ExperimentRuntime(
        plan, substrate, registries, invocation_listener=listener
    )
    runtime.start()
    try:
        runtime.submit_intent(
            "path-selector",
            json.dumps(build_path_intent(flow, paths, state, tree)),
            source="test",
        )
        assert done.wait(10), "manual path-selection intent did not complete"
        result = records[0].result
        assert result.status.value == "succeeded"
        assert result.response is not None
        assert result.response.proposals[0].arguments == {
            "flowId": flow.flow_id,
            "pathId": paths[1].path_id,
        }
        assert [item.status.value for item in result.action_results] == ["succeeded"]
        assert calls == install_commands(tree, flow, paths[1])
    finally:
        runtime.stop()
