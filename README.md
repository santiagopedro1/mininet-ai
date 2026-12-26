# Mininet AI

Mininet AI is a declarative experiment compiler and runtime for agentic
networking research. Define a topology, choose where agents attach, and specify
what they can observe and change.

Mininet AI owns the network lifecycle, scheduling, coordination, capability
authorization, shared operational state, and run ledger. Agents propose actions;
authorized capabilities execute them.

## Architecture and features

- **Declarative specifications (`mininet-ai/v1alpha5`)**: Author experiments,
  topologies, agent blueprints, and capabilities in YAML or Python. Compatible
  `v1alpha4` and `v1alpha3` specifications remain supported.
- **Deterministic deployment plans**: Compile specifications into repeatable
  plans with scoped placement, target selectors, and singleton, per-target, or
  per-group agent expansion.
- **Substrates**: Run offline against the `fake` substrate or live against
  Linux networking with the `mininet-ovs` substrate.
- **Triggers and scheduling**: Manual, interval, and event triggers with
  observation aggregation, detectors, bounded queues, concurrency limits, and
  restart policies.
- **Coordination**: Independent, centralized, hierarchical, and distributed
  coordination with conflict arbitration.
- **Capability authorization and safety**: Schema-validated proposals,
  capability-level authorization, deadlines, postcondition checks, and supported
  rollback operations.
- **Run ledger and evidence**: Persistent sessions, shared operational state,
  structured run summaries (`summary.md` / `summary.json`), an immutable run
  ledger (`evidence/ledger.json`), model usage metrics, and exportable run
  bundles.

Placement currently describes logical scope, not enforced process or namespace
isolation. Python agent factories run as trusted code in the orchestrator.

## Supported models

Mininet AI separates the agent's reasoning approach from its execution
mechanism:

- **Generative / deliberative agents (default `agno` execution)**: Executed
  through Agno, supporting any Agno-compatible provider (such as `ollama`,
  `openai`, or `anthropic`) as well as custom Agno Python factories and the
  built-in `mock` provider for deterministic offline runs. Generative models
  must support **structured output** (and tool/capability calling when
  capabilities are attached).
- **Bounded-decision / System One agents (`execution.kind: bounded-decision`)**:
  Direct typed-choice inference via native `/v1/systemone` endpoints, without
  chat completion or Agno sessions. Supported providers:
  - `llamacpp-systemone` (llama.cpp `/v1/systemone` server)
  - `ollama-systemone` (local Ollama `>= v0.35.0` `/v1/systemone` endpoint)

See [Decision-making approaches](docs/decision-making.md) and
[Bounded-decision execution](docs/bounded-decision.md) for details.

## Installation and quick start

Requires **Python 3.14+** and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run mininet-ai validate examples/getting-started/experiment.yaml
uv run mininet-ai plan examples/getting-started/experiment.yaml
uv run mininet-ai run examples/getting-started/experiment.yaml --dry-run
```

Validation, planning, and dry runs require neither root privileges nor a
running Mininet/OVS installation or model service.

## Running live experiments

Experiments using the `mininet-ovs` substrate require Linux with Mininet, Open
vSwitch, and `root` (`sudo`) privileges:

```bash
sudo uv run mininet-ai run path/to/experiment.yaml --verbose
# Or start in the interactive console (detach anytime with Ctrl+D):
sudo uv run mininet-ai run path/to/experiment.yaml -i
# Attach later to a running experiment (auto-detects the active run):
mininet-ai console
```

> [!TIP]
> There is also a `Vagrantfile` in the repository root if you want to provision
> a disposable Fedora Linux VM with Mininet, Open vSwitch, and diagnostic tools
> instead of installing them on your host. See
> [Development VM](docs/vm-environment.md).

While a run is active, you can inspect or control it from another terminal on
the same machine (`<run-id>` is optional when a single run is active):

```bash
mininet-ai status [run-id]
mininet-ai topology [run-id]
mininet-ai agents [run-id]
mininet-ai invoke [run-id] <agent-instance-id> --intent 'Your intent text.'
mininet-ai stop [run-id]
```

Each run writes logs, databases, summaries, and `evidence/ledger.json` under
`/var/lib/mininet-ai/<run-id>/` (for root) or `$XDG_STATE_HOME/mininet-ai/<run-id>/`.
See [CLI and live control](docs/cli.md) for all commands, control sockets, and
`--storage-config`, and [Run logs, storage, and export](docs/run-logs.md) for
evidence inspection and `export` / `export-offline` bundles.

## Examples

See the [examples index](examples/README.md) for maintained scenarios covering
`fake` and `mininet-ovs` substrates, coordination modes, and bounded-decision
recovery.

## Writing experiments

Use the [YAML authoring reference](docs/yaml-authoring-reference.md) when
writing or generating experiments, topologies, agent blueprints, or
capabilities. Always run both `validate` and `plan` before live execution.

Export JSON Schemas for input documents and runtime contracts with:

```bash
uv run mininet-ai schema experiment
uv run mininet-ai schema agent-blueprint
uv run mininet-ai schema capability
```

## Development

```bash
uv run pytest -q
uv run ruff check .
uv run pyright
```

Shared YAML test inputs live in
[`tests/fixtures/specifications/`](tests/fixtures/specifications/README.md).
Golden plans detect changes to the compiled contract; after an intentional
compiler or specification change, regenerate and review them:

```bash
uv run python -m tests.update_golden_plans
git diff -- tests/golden
```

If you use the optional disposable Vagrant VM, `scripts/test-vm.sh` runs the
full host-driven suite (tests, lint, types, OVS, live networking, and cleanup).

## Documentation

| Guide | Contents |
| --- | --- |
| [CLI and live control](docs/cli.md) | All CLI subcommands, live `invoke`/`stop`, control sockets, `storage.yaml` |
| [Run logs, storage, and export](docs/run-logs.md) | Storage layout, `summary.md`, `evidence/ledger.json`, `export`, `export-offline` |
| [YAML authoring reference](docs/yaml-authoring-reference.md) | Schema fields, placement, triggers, coordination, and validation |
| [Decision-making approaches](docs/decision-making.md) | System One vs. System Two, models vs. execution mechanisms |
| [Bounded-decision execution](docs/bounded-decision.md) | `/v1/systemone` providers, deadlines, cancellation, and recovery |
| [Compatibility and versioning](docs/compatibility.md) | Versioned contracts (`v1alpha5` and runtime contracts) and migration notes |
| [Development VM](docs/vm-environment.md) | Optional `Vagrantfile` setup, bundled networking tools, and VM checks |
| [Glossary](GLOSSARY.md) | Canonical project terminology |

## Papers

- **Mininet-AI: Emulating Network Agentic AI** — *2026 IEEE 12th International
  Conference on Network Softwarization (NetSoft 2026)*.
  DOI: [`10.1109/NetSoft70012.2026.11603423`](https://doi.org/10.1109/NetSoft70012.2026.11603423)
