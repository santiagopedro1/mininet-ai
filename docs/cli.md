# CLI and Live Control Reference

The `mininet-ai` CLI compiles, validates, runs, inspects, controls, and exports
experiments. Invoke it via `uv run mininet-ai ...` (or `sudo scripts/vm-run.sh
mininet-ai ...` inside the optional Vagrant VM).

## Commands at a glance

| Command | Purpose | Requires root / Mininet |
| --- | --- | --- |
| `validate` | Validate experiment, blueprint, and capability YAML | No |
| `plan` | Compile a deterministic deployment plan | No |
| `run` | Deploy and execute an experiment (or `--dry-run`, `-i`, `--detach`) | Only for `mininet-ovs` (without `--dry-run`) |
| `console` | Attach the interactive TUI console to a live run | Same host/user as `run` |
| `status` | Query a live run's status | Same host/user as `run` |
| `topology` | Inspect a live run's topology | Same host/user as `run` |
| `agents` | List compiled agent instances and manual-trigger support | Same host/user as `run` |
| `invoke` | Queue a manual intent on a running agent | Same host/user as `run` |
| `stop` | Request graceful shutdown of a live run | Same host/user as `run` |
| `export` | Export a finalized run into a host-readable bundle | Same host/user as storage |
| `export-offline` | Export from operator-prepared offline snapshots | Same host/user as snapshots |
| `schema` | Print JSON Schema for input and output contracts | No |

## Validation, planning, and dry runs

Validation, planning, and `--dry-run` require neither root privileges nor a
running Mininet/OVS or model service:

```bash
uv run mininet-ai validate path/to/experiment.yaml
uv run mininet-ai plan path/to/experiment.yaml
uv run mininet-ai plan path/to/experiment.yaml --format json
uv run mininet-ai run path/to/experiment.yaml --dry-run
```

`--dry-run` creates no runtime or saved-output directories.

## Running experiments

```bash
uv run mininet-ai run path/to/experiment.yaml \
  --intent 'agent-id@target=Your startup intent.' \
  --verbose
```

For `mininet-ovs` experiments on Linux, run with `sudo` (or inside the optional
Vagrant VM with `sudo scripts/vm-run.sh mininet-ai run ...`).

Key `run` flags:

- `-i`, `--interactive`: Start the run owner in a detached session and attach
  the OpenCode-style interactive console once ready. Individual agent/capability
  failures keep the interactive session alive instead of auto-stopping.
- `-d`, `--detach`: Start the run owner in the background, print its run ID,
  and exit so you can attach later with `mininet-ai console` (or
  `mininet-ai console <run-id>`).
- `--events important|quiet|all`: Set the initial background event filter for
  `--interactive`.
- `--intent AGENT=TEXT`: Submit one or more startup intents to agents configured
  with a manual trigger.
- `--stop-after-intents`: Stop automatically once all submitted startup intents
  finish. Without this flag, runs remain in the foreground until `Ctrl+C` or
  `mininet-ai stop <run-id>`, then drain accepted work and tear down the
  network. Note that for background workload capabilities (such as starting a
  long-running `iperf` server/client), process-start completion is not
  workload completion.
- `--results-dir ROOT`: Select the parent **live storage root** (see
  [Run logs, storage, and export](run-logs.md)).
- `--storage-config FILE`: Override individual log and database paths with a
  YAML configuration file.
- `--control-dir DIR`: Override the base directory used for control sockets.
- `-v`, `--verbose`: Add routine invocation, model, capability, and shared-state
  progress to stderr without changing saved diagnostics or `--format json`.
- `-f`, `--format json`: Emit machine-readable JSON on stdout (independent of
  verbosity; errors are not guaranteed to be JSON).

Startup announces the recorded run ID and absolute results directory on stderr;
final reporting repeats them where possible.

## Interactive console

Launch a live experiment straight into the interactive Textual console, or
attach to an already-running owner:

```bash
uv run mininet-ai run examples/getting-started/experiment.yaml -i
uv run mininet-ai run examples/getting-started/experiment.yaml --detach
uv run mininet-ai console              # auto-attaches when one active run exists
uv run mininet-ai console <run-id>     # attach to a specific run
```

Controls and keybindings:

- `Tab` / `Shift+Tab`: Cycle active target agent (or switch to `observer` mode
  when no manual agents exist), updating the composer accent bar and badge.
- `@`: Autocomplete agents (to route an intent) and topology resources.
- `/`: Open slash-command menu (`/help`, `/agents`, `/target`, `/topology`,
  `/state`, `/last`, `/events`, `/pause`, `/resume`, `/cancel`, `/sidebar`,
  `/copy`, `/detach`, `/stop`, `/exit`).
- `Ctrl+P`: Open the command palette.
- `Ctrl+B`: Toggle the live right-hand session sidebar.
- `Ctrl+O`: Expand or collapse action/delegation details in the last turn.
- `Ctrl+C`: Clear composer input or dismiss the visual wait — **never** stops
  or exits the experiment.
- `Ctrl+D` / `/detach`: Detach from the console while leaving the experiment
  running in the background.
- `/stop` / `/exit`: Request graceful shutdown, wait for cleanup verification,
  and exit.

## Live inspection and control

While a run is active, you can inspect and control it from another terminal on
the same machine as the same OS user. When `<run-id>` is omitted, each command
auto-selects the active run if exactly one is running (or, for `status`,
`topology`, and `stop` on `mininet-ovs`, falls back to a persisted orphaned
Mininet run when the owner process has exited):

```bash
mininet-ai status [run-id]
mininet-ai topology [run-id]
mininet-ai agents [run-id]
mininet-ai invoke [run-id] <agent-instance-id> --intent 'Your intent text.'
mininet-ai stop [run-id]
```

Behavior and constraints:

- **Auto-detection**: Omitting `<run-id>` succeeds when a single active run
  exists in `--control-dir` (auto-detecting `--substrate` as well). If zero runs
  are active, the command exits nonzero; if multiple runs are active (for
  example, concurrent `fake` runs), it prints a table of active runs and exits
  nonzero so you can pass `<run-id>` explicitly.
- **No recompilation**: Live control commands contact the running foreground
  owner over its control socket. Neither `agents` nor `invoke` reads or
  recompiles experiment YAML; editing source files does not affect a running
  experiment.
- **`agents [run-id]`**: Lists compiled agent instance IDs and whether each
  accepts manual intents. With `--format json`, output includes the run ID, plan
  digest, `agents`, and `manualAgents`.
- **`invoke [run-id] <agent-instance-id>`**: `<agent-instance-id>` is always
  required; `<run-id>` is optional when a single run is active. Queues the
  intent in the owner's scheduler and returns an accepted event
  (`--format json`) or its ID. Acceptance is not execution success; follow the
  owner's log and run ledger for completion or failure. Only agents with a
  manual trigger accept `invoke`. Intents are limited to 8192 characters. There
  is no automatic retry after a timeout because the owner may have already
  accepted the intent.
- **`status` and `topology`**: Both support `--format json` and `--control-dir`.
- **Configuration belongs on `run`**: Models, plugins, and storage paths are
  configured on `run`, not on `invoke`.

### Control socket discovery

Default discovery works from any working directory:

- **Root**: `/run/mininet-ai/control`
- **Non-root users**: `$XDG_RUNTIME_DIR/mininet-ai/control` when
  `XDG_RUNTIME_DIR` is configured and valid, or `/tmp/mininet-ai-<uid>/control`
  when unset (regardless of `TMPDIR`). Invalid `XDG_RUNTIME_DIR` values fail
  rather than falling back.

Each run's endpoint is `<base>/<run-id-hash>/control.sock`. Directories are
private (`0700`), sockets are `0600`, and shutdown removes only the owner's
socket and empty run directory.

Pass `--control-dir` with the same absolute path on `run` and all control
commands to override the base directory. Sockets always use the local runtime
filesystem even when running from a shared mount such as `/vagrant`.

## Storage configuration

Live storage defaults to `/var/lib/mininet-ai` for root or
`$XDG_STATE_HOME/mininet-ai` (fallback `~/.local/state/mininet-ai`; relative XDG
paths are ignored) for other users.

To override individual output paths, pass `--storage-config storage.yaml` to
`run`:

```yaml
# storage.yaml — all four keys are optional
log_file: diagnostics/run.log
ledger_db: databases/ledger.sqlite3
shared_state_db: databases/shared-state.sqlite3
agno_db: databases/agno.sqlite3
```

Relative entries resolve against the configuration file's directory, not the
process working directory. Each entry overrides only its own default. Unknown or
duplicate keys, invalid values, and unreadable files fail without fallback.

When any agent requests `learned.scope: agent`, the default Agno store is
`<results-root>/memory/agno.sqlite3`, shared across runs under that root. See
[Run logs, storage, and export](run-logs.md) for full storage layout,
inspection (`summary.md`, `summary.json`, `evidence/ledger.json`), and
`export` / `export-offline` details.

## Exporting JSON schemas

Export machine-readable JSON Schemas for input documents and runtime contracts:

```bash
uv run mininet-ai schema experiment
uv run mininet-ai schema agent-blueprint
uv run mininet-ai schema capability
```

Additional supported schema targets: `deployment-plan`, `runtime-event`,
`coordination-message`, and `coordination-outcome`.
