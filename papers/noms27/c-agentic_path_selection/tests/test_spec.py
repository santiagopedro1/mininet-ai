"""Generated experiment documents must compile as real mininet-ai plans."""

import pytest
import yaml
from mininet_ai.compiler import compile_experiment

from noms27_usecasec.spec import (
    AGENTIC_ARMS,
    ALL_ARMS,
    BASELINE_ARMS,
    DEFAULT_OLLAMA_HOST,
    DEFAULT_OLLAMA_MODEL,
    agentic_model,
    experiment_document,
    write_experiment,
)
from noms27_usecasec.topology import build_fat_tree


@pytest.fixture(scope="module")
def tree():
    return build_fat_tree(4)


def test_arms_match_paper():
    assert BASELINE_ARMS == ("shortest-path", "ecmp")
    assert AGENTIC_ARMS == ("agentic",)
    assert ALL_ARMS == ("shortest-path", "ecmp", "agentic")


@pytest.mark.parametrize("arm", ALL_ARMS)
def test_document_shape(tree, arm):
    document = experiment_document(tree, arm)
    assert document["apiVersion"] == "mininet-ai/v1alpha5"
    assert document["substrate"]["driver"] == "mininet-ovs"
    resources = document["substrate"]["topology"]["resources"]
    names = {item["name"] for item in resources}
    assert {"network", *tree.switches, *tree.hosts} == names
    links = document["substrate"]["topology"]["links"]
    assert len(links) == len(tree.links)
    assert all(link["bandwidth"] == 100.0 for link in links)
    assert all(link["maxQueueSize"] == 100 for link in links)


@pytest.mark.parametrize("arm", ALL_ARMS)
def test_compiles_offline(tree, arm, tmp_path):
    path = write_experiment(tmp_path / "experiment.yaml", experiment_document(tree, arm))
    yaml.safe_load(path.read_text())  # round-trips as valid YAML
    plan = compile_experiment(path)
    assert plan.digest
    assert len(plan.resources) >= len(tree.switches) + len(tree.hosts) + 1
    if arm in BASELINE_ARMS:
        assert plan.agents == ()
    else:
        assert [agent.id for agent in plan.agents] == ["path-selector"]


@pytest.mark.parametrize("arm", AGENTIC_ARMS)
def test_agentic_document_contract(tree, arm):
    document = experiment_document(tree, arm)
    blueprint = document["blueprints"][0]
    capability = document["capabilityDefinitions"][0]
    agent = document["agents"][0]

    assert blueprint["metadata"]["name"] == f"{arm}-path"
    assert capability["metadata"]["name"] == "openflow.path.install"
    assert capability["provider"] == "usecasec.path"
    assert capability["targets"] == ["network"]
    assert set(capability["input-schema"]["required"]) == {"flowId", "pathId"}
    assert capability["input-schema"]["additionalProperties"] is False

    assert agent["capabilities"] == ["openflow.path.install"]
    assert agent["triggers"] == [{"type": "manual", "name": "flow-arrival"}]
    assert agent["placement"]["layer"] == "global"
    assert agent["placement"]["targets"] == {"kind": "network", "names": ["network"]}
    assert agent["execution"]["maxConcurrency"] == 1


def test_agentic_blueprint_matches_paper_configuration(tree):
    document = experiment_document(tree, "agentic")
    blueprint = document["blueprints"][0]
    assert blueprint["implementation"] == {
        "type": "python",
        "entrypoint": (
            "mininet_ai.agents.agno.ollama_factory:"
            "create_deterministic_prompt_parsed_agent"
        ),
    }
    model = blueprint["model"]
    expected = agentic_model()
    assert model["provider"] == expected["provider"] == "ollama"
    assert model["name"] == expected["name"] == DEFAULT_OLLAMA_MODEL == "nemotron-3:30b"
    assert model["parameters"] == {"host": DEFAULT_OLLAMA_HOST}


def test_unknown_arm_rejected(tree):
    for removed in ("magic", "load-aware", "lp-te", "system-one", "system-two"):
        with pytest.raises(ValueError):
            experiment_document(tree, removed)


def test_model_overrides_are_used(tree):
    model = agentic_model(
        host="http://127.0.0.1:11434",
        name="custom-model:latest",
        think=False,
    )
    document = experiment_document(tree, "agentic", model=model)
    assert document["blueprints"][0]["model"] == model
