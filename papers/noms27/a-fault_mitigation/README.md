# NOMS 2027 Use Case A — Fault Mitigation

Reproducible Mininet-AI (`mininet-ai/v1alpha5`) implementation of the **Fault Mitigation** experiment (§IV-A of the NOMS 2027 paper): comparing **Distributed** (`peers: topology-neighbors`) and **Hierarchical** (`global-agent -> switch-agent`) coordination across network scale and concurrent link failures.

## Protocol Summary

- **Topology**: Deterministic 4-wide grid/ladder mesh (`N` switches + endpoint hosts `h1` at `s1` and `h2` at `sN`), maintaining:
  - 2-edge-connectivity (zero bridges; every switch-to-switch link lies on a cycle),
  - bounded switch-to-switch degree `<= 4` (local telemetry stays `O(1)` as `N` grows), and
  - network diameter `~ N/4` (e.g., 27 hops at `N=100`, 52 hops at `N=200`).
- **Model**: Ollama-served `llama3.1:8b` by default (`--model`, `--ollama-host` configurable), deterministic sampling (`temperature=0, seed=0`).
- **Dataplane, Telemetry & Remediation**:
  - Pre-seeded `priority=100` primary `h1 <-> h2` corridor along Column 0 and `priority=110` `in_port`-scoped Column-1 local square-bypass transit rules, with static host ARP entries.
  - A shared `PortStateWatcher` (`watcher.py`) continuously polls Linux link state (`ip -j link`) across all `N` switches (`--poll-interval`, default `0.2s`), measuring real detection latency from the exact `ip link set down` fault-injection timestamp without spawning 200 subprocess threads or modifying `mininet-ai` core.
  - **Distributed**: each detected link failure activates the adjacent switch agent `switch-agent@s_u`, which observes local switch state (`ovs.port-state`, `openflow.flows`, `topology.neighbors`), installs its `priority=200` detour rule via `openflow.flow.install`, and delegates over the compiled `peer` edge (`topology-neighbors`) to `switch-agent@s_v`, which independently observes its local state and installs the reverse detour rule (2 Ollama LLM calls per fault).
  - **Hierarchical**: each detected link failure activates `global-agent` with a fault-scoped local neighborhood summary (1 Ollama LLM call per fault); `global-agent` coordinates both endpoints and delegates over compiled `parent` edges to deterministic local switch executors (`create_delegated_switch_executor`) that enforce `openflow.flow.install` through `CapabilityEngine` without redundant LLM calls.
- **Sweeps**:
  1. **Single Fault vs. Network Size**: `N in {5, 25, 50, 100, 200}`, `F = 1` link failure.
  2. **Concurrent Faults**: fixed `N = 100` switches (100 switch agents), `F in {1, 2, 3, 4, 5, 6}` simultaneous vertex-disjoint link failures.
- **Metrics**:
  - **Mitigation Time (s)**: monotonic interval from link-failure injection until the last `openflow.flow.install` remediation action completes, gated on post-mitigation `h1 <-> h2` ICMP reachability and clean Mininet/OVS teardown.
  - **Token Usage**: input and output tokens recorded in `SQLiteRunLedger` via `AuditRecorder`.

## Layout

```
experiment.yaml             canonical N=5 distributed anchor specification (v1alpha5)
src/noms27_usecasea/
  model.py                  domain dataclasses and paper sweep constants
  topology.py               4-wide 2-edge-connected mesh generator + diameter checks
  routing.py                primary/bypass OpenFlow rules, seeded disjoint faults, L3 simulator
  intent.py                 event-scoped distributed & hierarchical fault intents
  agents.py                 Agno Ollama factories (O(1) Global Agent + delegated switch executor)
  watcher.py                shared ip-link port-state watcher for live link-down detection
  spec.py                   mininet-ai/v1alpha5 Experiment YAML builders
  recovery.py               safe Mininet/OVS orphan runtime teardown
  runner.py                 single live trial (root, Mininet/OVS + Ollama) + ledger accounting
  batch.py                  subprocess-isolated single & concurrent fault sweeps
  plots.py                  paper figures (single/multi mitigation time, tokens, legends)
tests/                      offline unit, compiler, routing-simulator, and runtime tests
```

## Offline Checks (no root or live servers required)

```bash
uv sync --offline || uv sync
uv run pytest tests/ -q
```

## Live Trials (Mininet/OVS host, root)

```bash
# Single smoke trial (N=25, 1 fault, distributed):
sudo .venv/bin/python -m noms27_usecasea.runner \
  --architecture distributed --switches 25 --faults 1 \
  --ollama-host http://localhost:11434 --model llama3.1:8b \
  --evidence results/smoke-dist-n25

# Full paper sweep (single N={5,25,50,100,200} + concurrent F={1..6} at N=100, 10 trials):
sudo .venv/bin/python -m noms27_usecasea.batch \
  --sweep both --trials 10 --interleave --skip-existing \
  --ollama-host http://localhost:11434 --model llama3.1:8b \
  --root results/noms27-usecasea
```

## Generate Paper Figures

```bash
uv run python -m noms27_usecasea.plots results/noms27-usecasea \
  --concurrent-points 2,4,6 --formats pdf png
```

Writes `single_mitigation_time`, `multi_mitigation_time`, `single_tokens`, `multi_tokens`, `mitigation_time_legend`, and `tokens_legend` to `<root>/plots/`.
