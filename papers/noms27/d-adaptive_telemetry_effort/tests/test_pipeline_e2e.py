"""Offline end-to-end test through real ExperimentRuntime + TelemetryPipeline + SQLiteRunLedger."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

import yaml
from noms27_usecased.flaps import inject_flap_train, plan_flap_gaps
from noms27_usecased.metrics import extract_port_observations, score_flaps
from noms27_usecased.model import DEFAULT_FLAP_PORT
from noms27_usecased.spec import experiment_document

from mininet_ai.agents import register_builtin_providers
from mininet_ai.compiler import compile_experiment
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.ledger import SQLiteRunLedger
from mininet_ai.substrates import (
    FakeSubstrateRuntime,
    ObservationQuery,
    ObservationResult,
)


class _FlappableFakeSubstrate(FakeSubstrateRuntime):
    """Fake substrate that exposes live mutable ``ovs.port-state`` for s1."""

    def __init__(self) -> None:
        super().__init__()
        self._port_lock = threading.Lock()
        self._port_up: dict[str, bool] = {"s1-eth1": True, "s1-eth2": True}

    def set_port_up(self, port: str, up: bool) -> None:
        with self._port_lock:
            self._port_up[port] = up

    def observe(self, run_id: str, query: ObservationQuery) -> ObservationResult:
        if query.name != "ovs.port-state":
            return super().observe(run_id, query)
        now = datetime.now(UTC)
        with self._port_lock:
            snapshot = dict(self._port_up)
        values = {
            target: {
                "ports": [
                    {
                        "name": name,
                        "number": idx,
                        "state": "up" if is_up else "down",
                        "observedAt": now.isoformat(),
                    }
                    for idx, (name, is_up) in enumerate(
                        sorted(snapshot.items()), start=1
                    )
                ]
            }
            for target in query.targets
        }
        return ObservationResult(
            run_id=run_id,
            query=query,
            observed_at=now,
            values=values,
        )


def test_real_telemetry_pipeline_captures_long_flaps_and_records_to_ledger(
    tmp_path: Path,
) -> None:
    # Fast offline check: I = 25ms, T = 80ms (> 3*I) => 100% capture expected.
    doc = experiment_document(interval_ms=25, driver="fake")
    spec_path = tmp_path / "experiment.yaml"
    spec_path.write_text(yaml.safe_dump(doc, sort_keys=False))
    plan = compile_experiment(spec_path)

    substrate = _FlappableFakeSubstrate()
    registries = ProviderRegistries()
    register_builtin_providers(registries, substrate)
    ledger = SQLiteRunLedger(tmp_path / "ledger.sqlite3")
    runtime = ExperimentRuntime(plan, substrate, registries, ledger=ledger)

    try:
        run_info = runtime.start()
        sleep(0.08)
        gaps = plan_flap_gaps(
            flap_count=6, interval_ms=25, min_gap_seconds=0.05, seed=7
        )
        flaps = inject_flap_train(
            port=DEFAULT_FLAP_PORT,
            duration_ms=80,
            gaps_seconds=gaps,
            set_port_state=substrate.set_port_up,
        )
        sleep(0.08)
        report = runtime.stop()
        assert report.telemetry.samples > 0
        observations = extract_port_observations(
            ledger, run_info.id, target_port=DEFAULT_FLAP_PORT
        )
        scored = score_flaps(
            flaps,
            observations,
            duration_ms=80,
            interval_ms=25,
        )
    finally:
        if runtime.state.value in {"starting", "running"}:
            runtime.stop()
        ledger.close()

    assert scored["injectedFlaps"] == 6
    assert scored["totalObservations"] > 10
    assert scored["captureRate"] == 1.0
    assert all(lat <= 0.12 for lat in scored["detectionLatenciesSeconds"])
