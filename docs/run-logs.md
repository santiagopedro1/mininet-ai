# Inspecting run results and logs

Every live CLI run writes progress to `logs/run.log` in its run artifact
directory (`/var/lib/mininet-ai/<run-id>/` for root;
`$XDG_STATE_HOME/mininet-ai/<run-id>/`, falling back to
`~/.local/state/mininet-ai/<run-id>/`, otherwise). Select the parent with
`run --results-dir ROOT`; `log_file` in an explicit `--storage-config FILE`
overrides the log path. See [CLI and live control](cli.md#storage-configuration)
for `storage.yaml` options.
Logging does not require `--verbose`. Default stderr progress shows run
milestones, applied network changes, and warnings/errors, not routine agent
reasoning. `--verbose` adds invocation/model starts and completions,
capability starts and all results (including no-ops), and shared-state updates.
Neither mode changes command results or `--format json` stdout. Saved diagnostic
detail does not depend on terminal verbosity. Default identical warnings are
grouped by source, agent, code and message (not invocation): the first is immediate,
repeat totals appear at most every 30 seconds while repetition continues, and
remaining totals flush at shutdown. Changed warnings and every error are immediate;
verbose stderr and saved diagnostics retain every occurrence.

Terminal progress uses local time, a four-character severity column, and a
source label:

```text
14:32:02 INFO [Run] Network ready
14:32:06 INFO [Agent:monitor-1] Applied network change
14:32:08 ERR  [Mininet] Link update failed agent=monitor-1
14:32:09 WARN [Run] Agno dependency warning diagnostic dependency=agno agent=unknown
```

`[Run]` identifies lifecycle/runtime coordination; `[Agent:<id>]` uses the
compiled agent-instance ID. `[Mininet]` identifies native diagnostics and
Mininet-backed network action results, not every capability or an action
implemented by the fake substrate. Host process start/stop is runtime activity,
not a default-visible network change. Authorization rejections are runtime errors.
Agent summaries describe reasoning, not successful execution of their proposals.
In interactive terminals sources are cyan, magenta, and blue respectively;
warning/error severity is yellow/red. `NO_COLOR` or non-TTY output disables
styling. Message markup is literal, terminal controls are escaped, and each
multiline continuation receives its own prefix.

The results root is a shared container: an existing directory such as
`/run/mininet-ai` may have permissions like 0755. It is not chmodded or required
to be owner-only. Private permissions are enforced on the run directories,
`memory/` (when used), and `control/`, rather than their shared parent. For
example, `--results-dir /run/mininet-ai` produces:

```text
/run/mininet-ai/                  # existing shared parent left unchanged
  <run-directory>/               # 0700, safe run ID or disjoint hashed name
    run.json                     # private versioned source/lifecycle bookkeeping
    summary.md                   # 0600, when safely generated at end reporting
    summary.json                 # 0600, equivalent facts for scripts
    evidence/ledger.json         # private readable recorded ledger, when available
    logs/run.log                 # 0600
    dbs/                         # 0700, database files 0600
    artifacts/                   # 0700
  memory/agno.sqlite3             # optional private agent-scoped memory
```

The independently selected control base is `/run/mininet-ai/control` for root;
it is not moved by `--results-dir`.

Existing output is not moved or deleted. Directory symlinks are still rejected,
and existing private children with unsafe permissions still fail validation.
A parent writable by other users allows them to interfere with child directory
names; use a parent you trust. `/run` is volatile: use a persistent local path
such as `/var/lib/mininet-ai/runs` when output must survive a reboot. VirtualBox
shared mounts such as `/vagrant` may still lack private permissions or SQLite
locking; accepting a shared parent does not make those filesystems suitable.

Saved lines use a full UTC ISO timestamp with timezone and full severity names
(`INFO`, `WARNING`, `ERROR`), followed by JSON-encoded `run_id` and the source
label. Managed export filters shared explicit logs by exact run identity and
supports both this format and the legacy timestamp/level format. Newlines and
terminal controls are escaped; saved logs contain no ANSI styling.
Audit lines also include the run, agent, and invocation IDs so concurrent work can
be correlated. Agent-start lines include the intent. Agent-completion lines
include the response message, proposal/delegation/shared-state update counts,
and available Agno model identity, session, duration, and token metrics.
Agent completion means reasoning finished, not that its proposed actions
succeeded: check the subsequent capability results.

Capability-start lines identify the proposal, capability, target, and reason.
Capability-completion lines show the request ID, status, changed flag, available
effect latency, and any issue code/message. Unsuccessful capability results
are logged at ERROR even when the executor returned a result instead of
raising an exception. This does not change scheduling or stop behavior.

Detail values use JSON encoding: strings are quoted, and newlines and control
characters are escaped to keep each audit entry on one physical line. Rich
markup in response messages is displayed literally. Missing optional values
are omitted. Full prompts, observations, action arguments, and provider output
are not dumped into the text log; the run ledger retains the full audit records.

Treat logs as sensitive: intents and agent responses can contain private data.
Log files retain owner-only permissions (0600).

## Private results inspection

1. Find the **recorded run ID and absolute results directory** on startup stderr
   and again in final reporting where possible. Startup reserves a location; it
   does not claim that final files already exist. A failure before reservation may
   have only diagnostics, without a usable run handle or final report.
2. Open `summary.md` for what happened, what remains uncertain and where evidence
   lives. Its embedded facts match `summary.json`. Execution/operation, observed
   interruption, cleanup, evidence finalization/completeness, inspection
   availability, export completion and experiment success are separate facts.
   Clean shutdown or file presence is not experimental success: generic inspection
   does not evaluate workload success criteria and independent measurements.
3. Follow `evidence/ledger.json` for the existing versioned ledger representation,
   manifest/provenance, ordered records and **complete recorded structured agent
   responses**. Proposals are not applied actions; applied actions are not verified
   recovery. Optional prompts, observations and raw Provider payloads are available
   only if already explicitly recorded. Inspection adds no capture and never
   manufactures omitted material.
4. Follow the actual diagnostic and workload artifact/measurement paths in the
   summary, including external overrides. Count entries name their populations,
   references and complete/partial/unknown coverage. Unknown totals are null, not
   zero; observed failures need not establish a complete population. Workload
   populations, clocks and measurement contracts remain unchanged.

Failed or interrupted runs can have safely generated views, but crashes need not
produce any. Client interruption does not prove remote Provider termination or
pending-work completion. Missing/malformed/conflicting sources leave affected
conclusions unknown while independently supported facts remain. Missing summaries
mean unavailable inspection, not absent evidence or success. A failed view write
identifies that view and surviving sources on stderr where possible; it does not
rewrite execution, cleanup or existing exit-status rules. Summary publication is
confirmed separately on stderr; attempted writes are not advertised as available.
Ledger coverage describes validated records, not overall evidence completeness.

These files remain private, potentially sensitive live results, **not export
bundles** or persistence backups. No database queries or export are needed to read
available views. Old saved runs are not backfilled, existing sources are not moved
or repaired, and certified bundles are not modified. Root changes do not search,
import, merge, reset or promote Learned Memory. Explicit legacy `agno_db` selection
through the storage YAML starts a new run, not an old session; existing session
identities, memory scopes and reuse boundaries remain unchanged. See
[alpha migration and storage configuration](compatibility.md#discoverable-results-breaking-alpha-cli-change).

## Dependency diagnostic boundaries

Built-in CLI runs own dependency logging through startup, rollback, draining,
and teardown, then flush/detach and restore foreign logger configuration before
closing the log and finalizing evidence. Library callers do not enable this
capture automatically. Concurrent embedded capture owners are rejected.

Native Mininet capture attaches to `mininet.log.lg` itself. Collection is fixed
at INFO, **not DEBUG**, regardless of `--verbose`. Reviewed lifecycle INFO call
sites in `net.py` (`build`, `buildFromTopo`, `configHosts`, `start`, `stop`,
`waitConnected`) and `node.py` (`batchShutdown`, `waitListening`,
`checkListening`, `defaultIntf`) are eligible; their fragments are assembled
without mixing threads or invocation identities. Routine accepted diagnostics
go to saved logs and verbose stderr. Native warnings/errors use safe summaries
with the originating function, not raw command-result excerpts, and appear by
default too. Command-echo INFO and native OUTPUT/test/interactive records are
not collected. Missing-newline fragments are bounded and flushed on close.

Agno's supported custom logging route emits normalized warning/error summaries,
not raw provider bodies, message arguments, or tracebacks. Known emission-time
invocations carry agent/invocation context; otherwise `[Run]` explicitly reports
`dependency=agno agent=unknown`. Async invocations receive their own context,
not the previous invocation's context. Agno INFO/DEBUG, unrelated SDK/Python
warning routes, arbitrary plugin writes, direct stdout/stderr writes, subprocess
streams, and daemon files are outside this capture guarantee. There is no global
stream/FD redirection; command return values and interactive consumers stay
untouched. Raw native DEBUG collection remains deferred.

On Python 3.14 Mininet's detached logger can retain stale level-enable caches.
Capture is configured before first native calls; a previously used logger that
cannot enable INFO is rejected with a fresh-process diagnostic rather than
silently losing lifecycle events. A localized CPython compatibility snapshot
restores the detached logger's private enablement cache as well as its level;
this prevents capture-created INFO/DEBUG flags from leaking into foreign
logging after exit. It does not repair or promise support for pre-existing stale
caches. Concurrent/pre-used embedded Mininet use is
not a supported substitute for the owned CLI integration.

Nonprivileged logger and deterministic-model tests do not prove live OVS or
remote provider behavior. Native integration claims require the VM tests and
provider-warning acceptance against the actual deployment environment.

## Source coordination and finalization

Built-in CLI runs persist version-1 `run.json` before opening output files. It
records effective paths, owner UID/PID/boot/start identity, lifecycle, source
identities and evidence finalization. It is local bookkeeping, not a signed
manifest. Run directories are never reused; unknown metadata versions fail.
Finalization follows stopped workers, successful cleanup and closed output
handles. Failed invocations can produce finalized failed experiments; crashes
or failed cleanup do not certify stable evidence. Normal export refuses those
runs, even if the owner/socket disappeared or locks became available after reboot.
An unsuccessful deployment with no returned run requires an explicit adapter
cleanup receipt; missing run information alone is never proof of clean rollback.
`run.json` preserves independent `operation` and structured `cleanup` fields
alongside overall `outcome`; older records default to unknown cleanup. Managed
export manifests preserve both fields as well. These are editable user evidence,
not trusted cleanup authority. Healthy Mininet/OVS teardown verifies its declared
local bridges, interfaces, tracked processes, controller artifacts, and active
runtime state; that receipt can finalize managed evidence. Failed rollback,
interrupted startup, and orphan recovery retain unknown cleanup until verified;
prepare consistent offline snapshots explicitly when needed.

Cooperating writers retain shared lifetime locks in the fixed private local
`/tmp/mininet-ai-locks-<effective-uid>` namespace; export takes nonblocking
exclusive locks through source reading. Physical aliases are deduplicated and
locks acquired in deterministic order. Standalone ledger/state/Agno stores also
participate. Lock files are not removed during normal cleanup; namespace or path
replacement is an error. The namespace is independent of results-root selection and XDG.
These guarantees do not cover hostile same-user/root edits or arbitrary external
writers. Runs with Python agents, plugins/custom providers, or arbitrary process
launch capabilities require operator-prepared offline snapshots instead.

## Bundle format (version 1)

[ADR 0010](adr/0010-agent-sessions-learned-memory-and-run-evidence.md) explains why
Agent Sessions and Learned Memory are distinct from Run Evidence. Export does not
reconstruct mutable learned-memory inputs used during reasoning.

### Exporting runs

To export a finalized run into a fresh bundle directory (create the parent
directory first):

```bash
mkdir -p ./results
mininet-ai export RUN_ID \
  --destination ./results/RUN_ID \
  --acknowledge-sensitive-data

# Or explicitly select the most recently recorded run in the artifact root:
mininet-ai export --latest \
  --destination ./results/latest \
  --acknowledge-sensitive-data
```

Managed `export` refuses live/unfinalized runs and untracked writers (including
Python agents, custom plugins/providers, and arbitrary `host.process.start`
capabilities). For those runs and older data, stop all writers, preserve the
source, prepare consistent private **offline snapshots on local storage**, then
use `export-offline`:

```bash
mininet-ai export-offline RUN_ID \
  --ledger-db /local/snapshot/ledger.sqlite3 \
  --shared-state-db /local/snapshot/shared-state.sqlite3 \
  --log-file /local/snapshot/run.log \
  --artifacts-dir /local/snapshot/artifacts \
  --destination ./results/RUN_ID \
  --acknowledge-sensitive-data \
  --acknowledge-offline-consistency
```

`export` requires `--acknowledge-sensitive-data`, either an explicit `RUN_ID`
or `--latest` (never both), and an exact new `--destination` whose parent
already exists. When `--latest` is passed, `export` selects the most recently
recorded run owned by the effective user in `--artifact-root` (refusing if that
newest run is still active or unfinalized, rather than silently falling back to
an older run). `export-offline` always requires an explicit `RUN_ID`,
`--acknowledge-sensitive-data`, `--acknowledge-offline-consistency`, and at
least one explicit source (omitted sources are marked missing). It records
operator-supplied provenance rather than claiming managed verification. Never
blindly copy an active SQLite database, merge memory stores, or `chown`
existing data automatically.

For bounded-decision runs, the ledger's existing envelope is unchanged: consumers
must inspect the nested `mininet-ai/agent-execution/v1alpha1` discriminator and
`mininet-ai/bounded-decision/v1alpha1` runtime payload. Bounded records have no
Agno session/run identity or Agno metrics; these fields are unavailable, not
zero-valued. Inspect the payload's `gaps`, provenance verification, action
effects, cancellation and remote-terminal status before drawing conclusions.
An exported bundle can be structurally complete while the decision record still
contains explicit unknown provenance or replay limitations; neither export
readability nor missing model evidence establishes live acceptance. See
[bounded-decision offline acceptance](implementation/bounded-decision-offline-acceptance.md).

- `manifest.json`: `schema_version`, `run_id`, `outcome`, `provenance`,
  `evidence_complete`, `missing_sources`, `excluded_sources`, effective `sources`
  and a `sha256` inventory (evidence payloads, not the manifest or marker itself).
- `ledger.json`: version, selected run ID, its manifest and ordered existing
  ledger-record representations. No unrelated-run records are included.
- `shared-state.json`: version, selected run ID and namespace/key/value entries
  with version, deletion marker, updater and timestamp.
- `run.log` and `artifacts/`: when available. Artifact symlinks and SQLite
  payloads are excluded and listed; unsafe special files fail. Agno stores and
  raw databases are not export inputs.
- `EXPORT_COMPLETE`: written last after publication and checksum verification.

Export stages privately on local storage, then uses exclusive creation to publish
host-readable output (requested directory/file modes 0755/0644) on the shared
destination. No source permissions are changed. Never use an existing destination
or a destination inside/aliasing a source tree. Failed exports have no completion
marker and return nonzero; diagnostics identify retained partial output.
Successful exports with genuinely missing evidence return zero and warn; supplied
missing, unreadable, unsafe or corrupt offline inputs fail instead of being skipped.
Completion is distinct from experiment success and evidence completeness. Shared
mounts need not honor modes or support directory fsync; exports are not promises
of atomic publication or power-loss durability. Consumers must check the marker.

## VM acceptance

Inside the disposable Vagrant VM, run from `/vagrant`:

```bash
sudo scripts/vm-run.sh python scripts/check-vm-storage.py
# Restart the VM, then verify the printed bundle path:
sudo scripts/vm-run.sh python scripts/check-vm-storage.py verify /vagrant/.storage-acceptance-...
```

The check uses actual Mininet without a model service or storage flags, verifies
private VM-local output, exports to `/vagrant`, and rejects explicitly unsafe
shared live storage. Verify host readability/checksums separately. It retains
diagnostic run data and uniquely named bundles; it does not overwrite existing
output. Automated tests do not prove arbitrary shared-filesystem SQLite locking.
