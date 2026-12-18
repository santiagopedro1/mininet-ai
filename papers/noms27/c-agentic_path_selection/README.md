# noms27-usecasec

Use Case C (*Agentic Path Selection*) from the NOMS 2027 Mininet-AI paper on the declarative `mininet-ai/v1alpha5` architecture.

## Paper protocol

- **Topology**: $k=10$ fat-tree (`125` OVS switches, `250` hosts; $k=4$ / $k=8$ available for pilot runs), 100 Mbps links with bounded queues.
- **Traffic**: 1 to 100 concurrent cross-pod UDP flows at 12 Mbps each (`iperf` v2 `-u -b 12M`).
- **Strategies (3 arms)**:
  - `shortest-path` — deterministic first-candidate shortest path per flow.
  - `ecmp` — equal-cost multi-path hash pinning across the equal-cost candidate set.
  - `agentic` — Global Coordinator invoking Ollama `nemotron-3:30b` (`http://localhost:11434` by default) over precomputed candidate paths and live directional link-utilization telemetry, installing chosen paths via the `openflow.path.install` capability.
- **Anchor specification**: [`experiment.yaml`](experiment.yaml) compiles cleanly offline (`k=4`, `agentic` arm).

## Layout

```
src/noms27_usecasec/
  model.py        shared dataclasses, directional link keys, Mbps units
  topology.py     k-ary fat-tree construction + mininet-ai resource emit
  paths.py        shortest candidate paths per host pair (one per core)
  flows.py        seeded traffic matrices; iperf command builders + report parse
  telemetry.py    dump-ports parsing; windowed directional link utilization
  install.py      OpenFlow rule/cookie construction shared by all arms
  strategies/     baseline selectors: shortest-path, ECMP
  agents/         agentic path-selection intent, capability provider, installer
  spec.py         experiment YAML documents per arm (v1alpha5)
  runner.py       one live trial (root, VM) with full evidence tree
  batch.py        sweep over arms x load points x trials; batch-summary.json
tests/            offline suite: python -m pytest
```

## Offline checks

```bash
uv sync
uv run pytest tests/ -q
uv run mininet-ai validate experiment.yaml
uv run mininet-ai plan experiment.yaml
```

## Live trials (Mininet-AI VM, root)

```bash
sudo python -m noms27_usecasec.runner --arm agentic --k 4 --flows 4 \
  --seed 1 --evidence results/smoke-001
sudo python -m noms27_usecasec.batch --arms shortest-path,ecmp,agentic \
  --points 1,10,25,50,75,100 --trials 10 --k 10 --root results/full
```

Each trial writes `trial-config.json`, `plan.json`, `decisions.jsonl`,
`telemetry-series.json`, raw `iperf/*.client.out`, `cleanup.json`, and a
gated `summary.json` (`passed` requires clean measurements **and** verified
cleanup). Batch runs aggregate mean/std per arm/load cell into
`batch-summary.json`.

## Protocol notes

- `k=10` fat-tree (125 switches, 250 hosts) gives 25 equal-cost candidate paths
  per cross-pod pair (`k=4` and `k=8` are pilot sizes).
- ECMP is emulated as per-flow hash pinning over the equal-cost candidate set
  (statistically equivalent to fabric-level flow hashing without OVS groups).
- Baseline arms write rules with `ovs-ofctl` directly using the same rule
  builder and cookies as the `openflow.path.install` capability used by the
  `agentic` arm.
- Flows are unidirectional UDP (`iperf` v2, 12 Mbps), so path utilization is
  measured on forward-direction links while return rules are still installed.
