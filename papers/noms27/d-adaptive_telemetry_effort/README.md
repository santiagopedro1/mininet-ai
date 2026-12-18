# NOMS 2027 Use Case D — Adaptive Telemetry Effort

Reproducible Mininet-AI (`mininet-ai/v1alpha5`) implementation of the **Adaptive Telemetry Effort** experiment (§IV-D of the NOMS 2027 paper): quantifying how periodic telemetry sampling intervals affect the observability and detection latency of transient switch-port interface flaps.

## Protocol Summary

- **Topology & Telemetry**: Single-switch Mininet/OVS topology (`h1 -- s1 -- h2`) with one `switch-agent@s1` sampling `ovs.port-state` at configurable interval `I` via native `TelemetryPipeline` (`observationPolicies`, `aggregation: latest`) and persisting every observation to `SQLiteRunLedger`. No external LLM server is required.
- **Interface Flap Injection**:
  - Injects `100` interface flaps per `(T, I)` configuration on `s1-eth2` (`ip link set dev s1-eth2 down` -> sleep `T` -> `up`).
  - Uses seeded phase-randomized inter-flap gaps (`min_gap + Uniform(0, I)`) so flap onsets avoid phase-locking against the periodic sampler and consecutive flaps remain unambiguously attributable.
- **Sweep Matrix** (`15` configurations = `1,500` flaps):
  - Flap durations: `T in {100, 200, 400}` ms
  - Sampling intervals: `I in {100, 250, 500, 1000, 2000}` ms
- **Metrics**:
  - **Capture Rate**: fraction of injected flaps observed in the `down` state, compared against the ideal periodic-sampling limit `min(1, T / I)`.
  - **Detection Latency**: elapsed time from flap onset to its first `down` observation in the run ledger, bounded ideally by `min(T, I)`.

## Layout

```
experiment.yaml             canonical anchor specification (I=250ms, v1alpha5)
src/noms27_usecased/
  model.py                  paper sweep constants, theoretical bounds, dataclasses
  spec.py                   mininet-ai/v1alpha5 Experiment YAML builder
  flaps.py                  phase-randomized flap scheduler and port flapper
  metrics.py                SQLiteRunLedger observation extractor and flap scorer
  recovery.py               safe Mininet/OVS orphan runtime teardown
  runner.py                 live Mininet/OVS single-configuration runner (root)
  batch.py                  subprocess-isolated 3x5 sweep driver
  plots.py                  paper figures (capture_rate, detection_latency, telemetry_legend)
tests/                      offline unit, compiler, live TelemetryPipeline, and plot tests
```

## Offline Checks (no root or Mininet required)

```bash
uv sync --offline || uv sync
uv run pytest tests/ -q
```

## Live Trials (Mininet/OVS host, root)

```bash
# Single configuration smoke run (T=200ms, I=250ms, 100 flaps):
sudo .venv/bin/python -m noms27_usecased.runner \
  --duration-ms 200 --interval-ms 250 --flaps 100 \
  --evidence results/smoke-t200-i250

# Full 3x5 paper sweep (100 flaps per configuration):
sudo .venv/bin/python -m noms27_usecased.batch \
  --durations 100,200,400 --intervals 100,250,500,1000,2000 \
  --flaps 100 --interleave --skip-existing \
  --root results/noms27-usecased
```

## Generate Paper Figures

```bash
uv run python -m noms27_usecased.plots results/noms27-usecased --formats pdf png
```

Writes `telemetry_legend`, `capture_rate`, and `detection_latency` to `<root>/plots/`.
