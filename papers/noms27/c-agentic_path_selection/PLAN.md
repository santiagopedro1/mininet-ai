# Use Case C — Agentic Path Selection Protocol

Protocol summary for reproducing Use Case C (*Agentic Path Selection*, NOMS 2027 §IV-C) on the declarative `mininet-ai/v1alpha5` runtime.

## Setup (held constant across all strategies)

| Parameter | Value |
| --- | --- |
| Topology | Fat-tree **$k=10$** (25 core + 50 agg + 50 edge = 125 switches, 250 hosts); pilots at **$k=4$** and **$k=8$** |
| Dataplane | OVS bridges, `failMode: secure`, `tc` `bandwidth: 100` Mbps on every link, bounded queues |
| Traffic | Concurrent cross-pod UDP flows, 12 Mbps each (`iperf` v2 `-u -b 12M`); load sweep **{1, 10, 25, 50, 75, 100}** flows |
| Trials | 10 per `(strategy, load point)`, seeded flow matrices |
| Candidate paths | Precomputed shortest paths per OD pair (one per core switch), identical across all strategies |
| Telemetry | `ovs-ofctl dump-ports`, sampled every `1 s` over a `10 s` sliding window |
| Enforcement | Shared OpenFlow rule/cookie builder (`install.py`), enforced via `openflow.path.install` in the `agentic` arm |

## Strategies (3 arms)

1. **`shortest-path`** — deterministic first-candidate shortest path per flow.
2. **`ecmp`** — deterministic hash pinning over the equal-cost candidate set.
3. **`agentic`** — Global Coordinator invoking Ollama `nemotron-3:30b` (temperature 0, seed 0) over candidate paths and directional link utilization, returning a closed-set `pathId` installed through the trusted `openflow.path.install` capability.

## Throughput Fairness Measurement Protocol

Arrivals follow a fixed `admission_started + i * stagger` clock, and admission
and measurement are separate phases: after the last flow is admitted and a
warmup completes, the runner stops admission traffic and restarts every flow
simultaneously on its installed path for one common `duration` window.
Per-flow throughput is therefore measured over a shared steady-state window,
unaffected by decision latency during admission. `arrivals.jsonl`,
`summary.measurement`, and `iperf/measure/` capture provenance.
