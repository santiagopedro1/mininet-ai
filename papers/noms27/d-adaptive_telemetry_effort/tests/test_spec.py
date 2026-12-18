"""Specification compilation tests across all paper sampling intervals."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from noms27_usecased.model import (
    DEFAULT_AGENT_ID,
    PAPER_SAMPLING_INTERVALS_MS,
    format_duration_ms,
)
from noms27_usecased.spec import experiment_document

from mininet_ai.compiler import compile_experiment

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def test_anchor_experiment_yaml_matches_generator_and_compiles() -> None:
    anchor_path = PACKAGE_ROOT / "experiment.yaml"
    assert anchor_path.exists()
    loaded = yaml.safe_load(anchor_path.read_text())
    assert loaded == experiment_document(interval_ms=250)

    plan = compile_experiment(anchor_path)
    assert plan.api_version == "mininet-ai/v1alpha5"
    assert len(plan.agents) == 1
    agent = plan.agents[0]
    assert agent.id == DEFAULT_AGENT_ID
    assert agent.observes == ("ovs.port-state",)
    assert len(agent.observation_policies) == 1
    policy = agent.observation_policies[0]
    assert policy.every == "250ms"
    assert policy.window == "250ms"
    assert policy.aggregation == "latest"


@pytest.mark.parametrize("interval_ms", PAPER_SAMPLING_INTERVALS_MS)
def test_all_paper_sampling_intervals_compile_for_mininet_ovs(
    interval_ms: int,
    tmp_path: Path,
) -> None:
    doc = experiment_document(interval_ms=interval_ms)
    spec_file = tmp_path / f"telemetry-{interval_ms}ms.yaml"
    spec_file.write_text(yaml.safe_dump(doc, sort_keys=False))

    plan = compile_experiment(spec_file)
    assert plan.api_version == "mininet-ai/v1alpha5"
    assert len(plan.agents) == 1
    policy = plan.agents[0].observation_policies[0]
    assert policy.every == format_duration_ms(interval_ms)
    assert policy.window == format_duration_ms(interval_ms)
    assert policy.aggregation == "latest"
