"""Specification compilation and prompt-scoping tests for Use Case A."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from noms27_usecasea.agents import scope_global_context_json
from noms27_usecasea.intent import (
    GLOBAL_AGENT_ID,
    build_hierarchical_global_intent,
    encode_intent,
    switch_agent_id,
)
from noms27_usecasea.model import (
    ARCHITECTURES,
    PAPER_SINGLE_FAULT_SIZES,
    Architecture,
)
from noms27_usecasea.routing import select_link_faults
from noms27_usecasea.spec import experiment_document
from noms27_usecasea.topology import build_mesh

from mininet_ai.compiler import compile_experiment

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def test_anchor_experiment_yaml_matches_generator_and_compiles() -> None:
    anchor_path = PACKAGE_ROOT / "experiment.yaml"
    assert anchor_path.exists()
    loaded_yaml = yaml.safe_load(anchor_path.read_text())
    expected = experiment_document(
        build_mesh(5),
        "distributed",
        portable_entrypoints=True,
    )
    assert loaded_yaml == expected

    plan = compile_experiment(anchor_path)
    assert plan.api_version == "mininet-ai/v1alpha5"
    assert len(plan.agents) == 5
    assert plan.coordination.mode.value == "distributed"


@pytest.mark.parametrize("architecture", ARCHITECTURES)
@pytest.mark.parametrize("n_switches", PAPER_SINGLE_FAULT_SIZES)
def test_all_paper_scales_and_architectures_compile_for_mininet_ovs(
    architecture: Architecture,
    n_switches: int,
    tmp_path: Path,
) -> None:
    mesh = build_mesh(n_switches)
    doc = experiment_document(mesh, architecture)
    spec_file = tmp_path / f"{architecture}-n{n_switches}.yaml"
    spec_file.write_text(yaml.safe_dump(doc, sort_keys=False))

    plan = compile_experiment(spec_file)
    assert plan.api_version == "mininet-ai/v1alpha5"
    if architecture == "distributed":
        assert len(plan.agents) == n_switches
        assert plan.coordination.mode.value == "distributed"
        # Every switch-to-switch link creates two directed peer edges.
        assert len(plan.coordination.edges) == 2 * len(mesh.switch_links())
    else:
        assert len(plan.agents) == n_switches + 1
        assert plan.coordination.mode.value == "hierarchical"
        assert len(plan.coordination.edges) == n_switches
        assert {edge.source for edge in plan.coordination.edges} == {
            GLOBAL_AGENT_ID
        }


def test_global_context_scoping_keeps_prompt_destinations_constant_at_n200() -> None:
    mesh = build_mesh(200)
    fault = select_link_faults(mesh, 1, seed=7)[0]
    global_intent = build_hierarchical_global_intent(mesh, fault)
    all_destinations = [
        switch_agent_id(f"s{idx}") for idx in range(1, mesh.n_switches + 1)
    ]
    raw_context = json.dumps(
        {
            "agentId": GLOBAL_AGENT_ID,
            "coordination": {
                "allowedDestinations": all_destinations,
                "kind": "intent",
            },
            "intent": encode_intent(global_intent),
        }
    )
    scoped_text = scope_global_context_json(raw_context)
    scoped = json.loads(scoped_text)
    filtered = scoped["coordination"]["allowedDestinations"]
    assert 2 <= len(filtered) <= 10
    for sw in fault.adjacent_switches:
        assert switch_agent_id(sw) in filtered
