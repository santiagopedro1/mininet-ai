"""Live single-trial runner for the baseline path-selection arms.

Run on the Mininet/OVS host as root:

    sudo .venv/bin/python -m noms27_usecasec.runner --arm agentic --k 10 \
        --flows 25 --evidence results/trial-001

Protocol (identical for every arm):
1. Compile + deploy the fat-tree through ExperimentRuntime (mininet-ovs).
2. Install each flow's rules when the flow arrives, picking the path with the
   arm's chooser over the shared telemetry cache. Arrivals follow a fixed
   clock (``admission_started + i * stagger``) so a slow decision cannot add a
   second stagger to every later arrival.
3. After the last admission, let the fabric settle, stop the admission
   traffic, and restart every flow at once for one common ``--duration``
   window on the already-installed paths. Throughput is therefore not a
   per-flow lifetime average over different ramp shares: every flow is
   measured over the same fully-admitted interval.
4. Evidence: decisions, arrivals, telemetry series, raw iperf reports,
   measurements, cleanup verification, and a summary.json gate.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import stat
import statistics
import subprocess
import sys
import threading
import traceback

# Root runs must not leave root-owned __pycache__ inside the user's virtualenv.
sys.dont_write_bytecode = True
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import yaml
from mininet_ai.agents import register_builtin_providers
from mininet_ai.compiler import compile_experiment, save_deployment_plan
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.ledger import SQLiteRunLedger
from mininet_ai.substrates.mininet_ovs.observations import MininetOVSObservations
from mininet_ai.substrates.mininet_ovs.runtime import MininetOVSRuntime

from .agents import (
    PathInstaller,
    build_path_intent,
    parse_path_choice,
    register_path_capability,
)
from .agents.intent import predicted_peak
from .flows import (
    combine_reports,
    iperf_client_command,
    iperf_server_command,
    parse_iperf_client_report,
    parse_iperf_server_report,
    parse_skew,
    traffic_matrix,
)
from .install import install_commands
from .model import CandidatePath, TrafficState
from .paths import candidate_paths
from .recovery import teardown_orphaned_runtime
from .spec import (
    AGENT_ID,
    AGENTIC_ARMS,
    ALL_ARMS,
    BASELINE_ARMS,
    DEFAULT_OLLAMA_HOST,
    DEFAULT_OLLAMA_MODEL,
    agentic_model,
    experiment_document,
    write_experiment,
)
from .strategies import (
    EcmpSelector,
    ShortestPathSelector,
)
from .telemetry import LinkLoadMeter, MeterHealth
from .topology import build_fat_tree

# Arms whose decisions are only meaningful if the meter actually read counters.
TELEMETRY_DEPENDENT_ARMS = AGENTIC_ARMS


def command(*argv: str) -> str:
    result = subprocess.run(
        argv, capture_output=True, text=True, timeout=15, check=False
    )
    if result.returncode:
        raise RuntimeError(f"{argv!r}: {result.stderr.strip()}")
    return result.stdout


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str) + "\n")


def append_jsonl(path: Path, value: Any) -> None:
    with path.open("a") as stream:
        stream.write(json.dumps(value, default=str) + "\n")


def claim_ownership(path: Path) -> bool:
    """Hand root-written evidence to the account that invoked ``sudo``.

    Live trials must run as root, which otherwise leaves the evidence tree
    owned by root - including ``plan.json``, which the compiler writes with
    mode ``0600``. ``SUDO_UID``/``SUDO_GID`` name the human who launched the
    command; chown the whole tree to them so the next trial and the developer
    can read it. Shared VM mounts that refuse chown (vboxsf) only get a
    warning: a completed measurement must not be failed by bookkeeping.
    """
    if not path.exists():
        return False
    uid_text, gid_text = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not uid_text or not gid_text:
        return False
    try:
        uid, gid = int(uid_text), int(gid_text)
    except ValueError:
        return False
    for target in (path, *path.rglob("*")):
        try:
            os.chown(target, uid, gid)
        except OSError as error:
            print(
                f"WARNING: could not chown {target} to {uid}:{gid}: {error}",
                file=sys.stderr,
            )
            return False
    return True


def prepare_reused_ledger(path: Path) -> None:
    """Make a previously chowned ledger usable by the current euid.

    ``claim_ownership`` hands evidence to the sudo invoker after each trial,
    but a resumed trial runs as root and ``SQLiteRunLedger`` rejects a reused
    ledger whose owner is not the current euid or whose mode carries group/
    other bits. Repair only a regular file: symlinks and directories are left
    for the framework to reject with its own diagnostic.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        return
    if info.st_uid == os.geteuid() and not (stat.S_IMODE(info.st_mode) & 0o077):
        return
    os.chown(path, os.geteuid(), os.getegid())
    os.chmod(path, 0o600)


def jain(values: list[float]) -> float:
    if not values:
        return 0.0
    total = sum(values)
    squares = sum(value * value for value in values)
    return total * total / (len(values) * squares) if squares else 0.0


def validate_schedule(stagger: float, sample_interval: float) -> None:
    """Arrivals must not outrun telemetry publication.

    Shared by the runner and the batch sweep so a mis-scaled sweep fails once,
    up front, instead of in every child process. smoke-003 admitted four flows
    in 1.0 s against a 2.0 s sampler: nothing was ever decided on load.
    """
    if sample_interval <= 0:
        raise ValueError("--sample-interval must be positive")
    if stagger < sample_interval:
        raise ValueError(
            f"--stagger ({stagger:g}s) must be >= --sample-interval "
            f"({sample_interval:g}s): otherwise the whole admission sequence"
            " finishes before the meter publishes a view that carries earlier"
            " flows' load, and adaptive routing degenerates into shortest-path"
            " (see smoke-003)"
        )


def arm_stagger(arm: str, stagger: float, agent_stagger: float | None) -> float:
    """Arrival gap the arm will actually use.

    Agentic arms need the gap to exceed their slowest decision, which would
    add hours to the classical arms' admission phase for no benefit. Classical
    arms always keep ``stagger``; agentic arms prefer ``agent_stagger`` when
    the sweep supplied one.
    """
    if agent_stagger is not None and arm in AGENTIC_ARMS:
        return agent_stagger
    return stagger


def telemetry_informed(decisions: list[dict[str, Any]]) -> bool:
    """True when an admission sequence really decided on sampled telemetry.

    Two conditions, both earned the hard way in smoke-003: no decision may
    read a view that was never published (``samples == 0``), and the sequence
    must reach a second sample, because one sample diffs against itself and is
    structurally zero. Without this, a fast admission burst scores "passed"
    while the agentic arm was indistinguishable from shortest path.
    """
    if not decisions:
        return False
    counts = [item.get("telemetrySamplesAtDecision", 0) for item in decisions]
    if not all(counts):
        return False
    if len(counts) == 1:
        # A one-flow trial has no earlier flow whose traffic could appear in a
        # second sample. Requiring one would fail every 1-flow load point by
        # construction; the first published view is the only possible input.
        return counts[0] >= 1
    return max(counts) >= 2


def arrival_targets(started: float, stagger: float, count: int) -> list[float]:
    """Fixed-clock arrival targets, independent of decision completion.

    Using a fixed clock stops a slow decision from adding a *second* stagger
    to every later arrival: flow ``i`` is due at ``started + i * stagger`` even
    if flow ``i-1`` took longer than that. When the arm cannot keep the
    schedule the runner records the slip instead of silently stretching the
    admission span.
    """
    return [started + index * stagger for index in range(count)]


def invocation_metrics(payload: Any) -> dict[str, Any] | None:
    """Normalized token metrics from one audit payload.

    The ledger record exposes the audit payload as ``item.data`` and the
    agent runtime block as ``item.data["data"]["runtime"]``. Accept both that
    nesting and a flattened ``{"runtime": ...}`` shape so a framework change
    cannot silently turn every token total into ``None``.
    """
    if not isinstance(payload, dict):
        return None
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict):
        inner = payload.get("data")
        runtime = inner.get("runtime") if isinstance(inner, dict) else None
    metrics = runtime.get("metrics") if isinstance(runtime, dict) else None
    return metrics if isinstance(metrics, dict) else None


def candidate_peak(state: TrafficState, candidates: list[CandidatePath]) -> float:
    """Highest utilization the selector sees across a flow's candidates.

    ``telemetryPeakAtDecision`` records the load on the *chosen* path, which a
    correctly working agentic arm drives toward zero. This companion number
    records what it saw on the paths it rejected, so a trial can prove the
    avoidance was informed rather than a lexicographic tie.
    """
    return max(
        (state.max_utilization(candidate.forward_links) for candidate in candidates),
        default=0.0,
    )


def _replace_legacy_cleanup(value: Any, replacement: dict[str, Any]) -> None:
    """Swap every substrate cleanup record that is unknown-by-construction."""
    if isinstance(value, dict):
        if value.get("status") == "unknown" and "evidence_gaps" in value:
            value.clear()
            value.update(copy.deepcopy(replacement))
            return
        for item in value.values():
            _replace_legacy_cleanup(item, replacement)
    elif isinstance(value, list):
        for item in value:
            _replace_legacy_cleanup(item, replacement)


def reconcile_runtime_report(
    report: dict[str, Any] | None,
    cleanup: dict[str, Any],
) -> dict[str, Any] | None:
    """Fold the substrate's blanket cleanup uncertainty into local evidence.

    ``MininetOVSRuntime``'s legacy adapter marks every planned resource as
    unknown with an evidence gap, so even a clean trial comes back
    ``state=failed`` with ``experiment.cleanup.unverified``. The runner's own
    probe is stronger: after teardown it lists interfaces and OVS bridges and
    requires none of the scenario names to survive.

    When that probe passed and the only framework objection is the legacy
    cleanup gap, project one coherent verdict and keep the overridden issues
    under ``adjudicated_issues``. Real cleanup failures and unrelated issues
    are left exactly as the framework reported them.
    """
    if report is None:
        return None
    reconciled = copy.deepcopy(report)
    issues = list(reconciled.get("issues") or [])
    previous = list(reconciled.get("previous_issues") or [])
    blocking = [
        issue
        for issue in (*issues, *previous)
        if (issue.get("phase"), issue.get("code"))
        != ("cleanup", "experiment.cleanup.unverified")
    ]
    if not cleanup.get("verified") or blocking or not (issues or previous):
        return reconciled
    evidence = list(cleanup.get("evidence") or [])
    if not evidence:
        evidence = [
            "runner post-teardown probe found no scenario interfaces or bridges"
        ]
    replacement = {
        "status": "verified",
        "remaining_resources": [],
        "unknown_resources": [],
        "evidence": evidence,
        "evidence_gaps": [],
    }
    _replace_legacy_cleanup(reconciled, replacement)
    reconciled["state"] = "stopped"
    reconciled["issues"] = []
    reconciled["previous_issues"] = []
    reconciled["adjudicated_issues"] = [*issues, *previous]
    reconciled["reconciliation"] = (
        "Mininet-OVS reports cleanup as unknown for every planned resource by"
        " construction; the runner's post-teardown probe found no scenario"
        " interfaces or bridges, so the local verified outcome is authoritative."
        " The unmodified framework report is runtime-report.json."
    )
    return reconciled


def trial_passed(
    stop_reason: str,
    cleanup: dict[str, Any],
    measurements: dict[str, Any],
    flow_count: int,
    arm: str,
    *,
    telemetry_blind: bool = False,
    decisions: list[dict[str, Any]] | None = None,
    agent_ok: bool = True,
) -> bool:
    """Gate a trial.

    A trial only counts with clean measurements and a verified teardown. Arms
    that decide on live load additionally need a meter that parsed counters
    *and* decisions that actually read them: smoke-001/002 scored a blind
    meter, and smoke-003 passed with a healthy meter whose views were never
    published before admission. Agentic arms additionally need one validated
    agent decision and a successful capability execution per flow.
    """
    if stop_reason != "measured" or not cleanup.get("verified"):
        return False
    if measurements.get("parsableFlows") != flow_count:
        return False
    if arm in AGENTIC_ARMS and not agent_ok:
        return False
    if arm not in TELEMETRY_DEPENDENT_ARMS:
        return True
    return not telemetry_blind and telemetry_informed(decisions or [])


@dataclass(frozen=True)
class TelemetrySnapshot:
    """A published telemetry view, carrying the provenance to audit it."""

    state: TrafficState
    tick: float
    samples: int

    def age_seconds(self, now: float) -> float:
        return max(now - self.tick, 0.0)


class TelemetryCache:
    """Background sampler so every arm decides on the same shared view."""

    def __init__(
        self,
        meter: LinkLoadMeter,
        capacity_mbps: float,
        interval_seconds: float,
        window_seconds: float,
        evidence: Path,
    ) -> None:
        self._meter = meter
        self._interval = interval_seconds
        self._window = window_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._snapshot = TelemetrySnapshot(
            TrafficState({}, capacity_mbps), tick=0.0, samples=0
        )
        self._published_at = 0.0
        self._series: list[dict[str, Any]] = []
        self._evidence = evidence

    def start(self) -> None:
        # Publish a sampled view *before* the first admission. smoke-003
        # published only from the background loop's first tick, so a burst of
        # admissions all decided on the constructor default: an arm deciding on
        # nothing while the meter happily reported "not blind".
        self._publish(self._meter.sample())
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _publish(self, tick: float) -> None:
        state = self._meter.traffic_state(self._window)
        with self._lock:
            self._snapshot = TelemetrySnapshot(
                state=state, tick=tick, samples=self._meter.samples_taken
            )
            self._published_at = monotonic()
            if state.link_load_mbps:
                peak_link, peak_mbps = max(
                    state.link_load_mbps.items(), key=lambda item: item[1]
                )
                self._series.append(
                    {
                        "tick": tick,
                        "peakUtilization": peak_mbps / state.capacity_mbps,
                        "peakLink": peak_link,
                        "activeLinks": len(state.link_load_mbps),
                        "meanUtilization": sum(state.link_load_mbps.values())
                        / len(state.link_load_mbps)
                        / state.capacity_mbps,
                    }
                )

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            self._publish(self._meter.sample())
            self._meter.prune(keep_seconds=self._window * 4 + 30)

    def wait_for_view_newer_than(
        self, when: float, timeout: float
    ) -> tuple[TelemetrySnapshot, float]:
        """Block until a view published after ``when`` exists; return it.

        Makes the telemetry-informed invariant structural instead of a timing hope: one
        sample pass costs a ``dump-ports`` per bridge, so publishes drift past
        their nominal period and an admission can still outrun them. Yields the
        latest view on timeout, so a stall degrades into recorded provenance
        rather than a silent decision on stale data.
        """
        started = monotonic()
        deadline = started + timeout
        while True:
            with self._lock:
                snapshot, published = self._snapshot, self._published_at
            if published > when or monotonic() >= deadline:
                return snapshot, monotonic() - started
            sleep(0.02)

    @property
    def state(self) -> TrafficState:
        return self.snapshot.state

    @property
    def snapshot(self) -> TelemetrySnapshot:
        with self._lock:
            return self._snapshot

    @property
    def health(self) -> MeterHealth:
        """Whether the meter really saw counters, or just parsed nothing."""
        return self._meter.health

    def stop(self) -> list[dict[str, Any]]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self._interval * 5 + 5)
        write_json(self._evidence / "telemetry-series.json", self._series)
        return self._series


class TrialProgress:
    """Live phase file plus periodic log lines for one trial.

    The batch log is the human view; ``progress.json`` is a stable snapshot
    that ``watch``/``cat`` can read without parsing log text. Progress is
    observational only: failure to write it never fails a measurement.
    """

    def __init__(self, path: Path, *, interval: float = 5.0) -> None:
        self.path = path
        self.interval = interval
        self.started = monotonic()
        self.phase = "starting"
        self.detail: dict[str, Any] = {}
        self._last_print = 0.0

    def update(
        self,
        phase: str | None = None,
        *,
        force: bool = False,
        **detail: Any,
    ) -> None:
        if phase and phase != self.phase:
            self.phase = phase
            self.detail = {}
        self.detail.update(detail)
        now = monotonic()
        payload = {
            "phase": self.phase,
            "elapsedSeconds": round(now - self.started, 3),
            "updatedAt": datetime.now(UTC).isoformat(),
            **self.detail,
        }
        try:
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(json.dumps(payload, indent=2) + "\n")
            temporary.replace(self.path)
        except OSError:
            pass
        if force or now - self._last_print >= self.interval:
            self._last_print = now
            print(
                f"[progress] {self.phase} "
                + json.dumps(self.detail, default=str),
                flush=True,
            )

    def finish(self, *, passed: bool, stop_reason: str) -> None:
        self.update(
            "done",
            force=True,
            passed=passed,
            stopReason=stop_reason,
        )


class BaselineTrial:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.evidence = args.evidence
        self.agentic = args.arm in AGENTIC_ARMS
        self.tree = build_fat_tree(args.k)
        self.stagger = arm_stagger(
            args.arm, args.stagger, args.agent_stagger
        )
        self.flows = traffic_matrix(
            self.tree,
            args.flows,
            args.rate_mbps,
            seed=args.seed,
            skew_pod=args.skew_pod,
            skew_ratio=args.skew_ratio,
        )
        self.candidates = {
            flow.flow_id: candidate_paths(self.tree, flow.sender, flow.receiver)
            for flow in self.flows
        }
        self.candidates_by_id = {
            flow_id: {path.path_id: path for path in paths}
            for flow_id, paths in self.candidates.items()
        }
        self.network: Any = None
        self.assignment: dict[str, Any] = {}
        self.decisions: list[dict[str, Any]] = []
        self.clients: dict[str, tuple[Any, Any, float]] = {}
        self.servers: dict[str, Any] = {}
        self.server_handles: list[Any] = []
        self.end_tick: float | None = None
        self.admission_started: float | None = None
        self.admission_seconds: float | None = None
        self.planned_admission_seconds: float | None = None
        self.measurement_started: float | None = None
        self.measurement_restart_seconds: float | None = None
        self.arrival_lags: list[float] = []
        self.schedule_slips: list[float] = []
        self._iperf_phase: str | None = None
        self._selector = None if self.agentic else self.selector()
        self._ledger: SQLiteRunLedger | None = None
        self._runtime: ExperimentRuntime | None = None
        self._installer: PathInstaller | None = None
        self._flow_by_id = {flow.flow_id: flow for flow in self.flows}
        self._agent_lock = threading.Lock()
        self._agent_finished = threading.Event()
        self._agent_record: Any = None
        self._agent_usage: dict[str, int] | None = None

    # ------------------------------------------------------------- lifecycle
    def require_clean_host(self) -> None:
        if os.geteuid() != 0:
            raise PermissionError("live trials require root")
        links = {
            item["ifname"] for item in json.loads(command("ip", "-j", "link"))
        }
        scenario_names = set(self.tree.switches) | set(self.tree.hosts)
        bridges = set(command("ovs-vsctl", "list-br").splitlines())
        leftover_bridges = sorted(bridges & set(self.tree.switches))
        leftover_links = sorted(
            name for name in links if name.startswith(tuple(scenario_names))
        )
        if leftover_bridges or leftover_links:
            raise RuntimeError(
                "scenario resource names are already in use:"
                f" {len(leftover_bridges)} bridges {leftover_bridges[:10]},"
                f" {len(leftover_links)} interfaces {leftover_links[:10]}."
                " Clean the Mininet/OVS host before starting another trial."
            )

    def runtime(self) -> ExperimentRuntime:
        if self.agentic:
            model = agentic_model(
                host=self.args.ollama_host,
                name=self.args.model,
                think=self.args.think,
            )
            agent_timeout = f"{self.args.agent_timeout:g}s"
        else:
            model = None
            agent_timeout = None
        document = experiment_document(
            self.tree,
            self.args.arm,
            queue_size=self.args.queue_size,
            model=model,
            agent_timeout=agent_timeout,
        )
        source = write_experiment(self.evidence / "experiment.yaml", document)
        yaml.safe_load(source.read_text())
        plan = compile_experiment(source)
        save_deployment_plan(plan, self.evidence / "plan.json")
        trial = self

        class CapturingObservations(MininetOVSObservations):
            def __init__(self, plan, network):
                super().__init__(plan, network)
                trial.network = network

        substrate = MininetOVSRuntime(observation_factory=CapturingObservations)
        registries = ProviderRegistries()
        register_builtin_providers(registries, substrate)
        if self.agentic:
            self._installer = PathInstaller(
                tree=self.tree,
                flows=self._flow_by_id,
                candidates=self.candidates_by_id,
                command=command,
            )
            register_path_capability(registries, self._installer)
        ledger_path = self.evidence / "ledger.sqlite3"
        prepare_reused_ledger(ledger_path)
        ledger = SQLiteRunLedger(ledger_path)
        self._ledger = ledger
        audit = None
        if self.agentic:
            from mininet_ai.audit import AuditRecorder
            from mininet_ai.runtime.ledger import LedgerAuditSink

            # Agno token metrics live in the audit payload. Sending audit
            # records to the same ledger makes them recoverable at summary time
            # without inventing values the runtime did not observe.
            audit = AuditRecorder(LedgerAuditSink(ledger))
        self._runtime = ExperimentRuntime(
            plan,
            substrate,
            registries,
            audit=audit,
            ledger=ledger,
            invocation_listener=self._on_agent_invocation if self.agentic else None,
        )
        return self._runtime

    def _on_agent_invocation(self, record: Any) -> None:
        """Capture one completed manual intent for the flow-admission loop."""
        if record.agent_id != AGENT_ID:
            return
        payload = record.model_dump(mode="json", by_alias=True)
        append_jsonl(self.evidence / "agent-invocations.jsonl", payload)
        with self._agent_lock:
            self._agent_record = record
        self._agent_finished.set()

    def _collect_agent_usage(self) -> None:
        """Sum normalized token usage from the ledger's invocation records.

        Agno metrics live in the audit payload, not in ``AgentInvocationResult``.
        Keep the ledger open until this runs; a missing metrics block is
        reported as unavailable rather than synthesized.
        """
        if not (self.agentic and self._ledger is not None and self._runtime):
            return
        totals = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}
        found = False
        try:
            records = self._ledger.records(self._runtime.run.id)
        except Exception:  # noqa: BLE001 - metrics must not fail a trial
            return
        for item in records:
            if (
                item.category.value != "invocation"
                or item.type != "agent.invocation.completed"
            ):
                continue
            metrics = invocation_metrics(item.data)
            if metrics is None:
                continue
            found = True
            for key in totals:
                value = metrics.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    totals[key] += value
        if found:
            self._agent_usage = totals

    def _agent_tokens(self) -> dict[str, int] | None:
        """Return normalized ledger token totals for the agentic arm."""
        return self._agent_usage

    def warm_agent(self) -> None:
        """Verify the Ollama model service before touching the topology."""
        from mininet_ai.transports.http import HttpxJsonTransport

        payload: dict[str, Any] = {
            "model": self.args.model,
            "messages": [{"role": "user", "content": "Reply OK."}],
            "stream": False,
            "keep_alive": -1,
            "options": {"num_predict": 2, "temperature": 0},
        }
        if self.args.think is not None:
            payload["think"] = self.args.think
        write_json(self.evidence / "agent-warmup-request.json", payload)
        response = HttpxJsonTransport().post_json(
            self.args.ollama_host.rstrip("/") + "/api/chat",
            payload,
            headers={"Content-Type": "application/json"},
            timeout_seconds=self.args.agent_timeout,
            max_response_bytes=1_048_576,
        )
        write_json(self.evidence / "agent-warmup-response.json", response)
        if (
            not isinstance(response, dict)
            or response.get("error")
            or response.get("done") is not True
            or not isinstance(response.get("message"), dict)
        ):
            raise RuntimeError("Agent warm-up did not complete successfully")

    def seed_neighbors(self) -> None:
        for flow in self.flows:
            sender = self.tree.hosts[flow.sender]
            receiver = self.tree.hosts[flow.receiver]
            self.network.get(flow.sender).pexec(
                [
                    "ip",
                    "neigh",
                    "replace",
                    receiver.ipv4,
                    "lladdr",
                    receiver.mac,
                    "nud",
                    "permanent",
                    "dev",
                    f"{sender.name}-eth0",
                ]
            )
            self.network.get(flow.receiver).pexec(
                [
                    "ip",
                    "neigh",
                    "replace",
                    sender.ipv4,
                    "lladdr",
                    sender.mac,
                    "nud",
                    "permanent",
                    "dev",
                    f"{receiver.name}-eth0",
                ]
            )

    # ------------------------------------------------------------ flow arms
    def selector(self):
        return {
            "shortest-path": ShortestPathSelector,
            "ecmp": EcmpSelector,
        }[self.args.arm]()

    def decide(
        self, flow, cache: TelemetryCache, *, wait_after: float | None = None
    ) -> str:
        waited = 0.0
        snapshot = cache.snapshot
        if wait_after is not None:
            # Decide on exactly the view the barrier released, not a newer one
            # that landed while we were reading.
            snapshot, waited = cache.wait_for_view_newer_than(
                wait_after, self.args.sample_interval * 4 + 1.0
            )
        started = monotonic()
        path = self._selector.select(
            flow, self.candidates[flow.flow_id], snapshot.state
        )
        for argv in install_commands(self.tree, flow, path):
            command(*argv)
        elapsed = monotonic() - started
        self.assignment[flow.flow_id] = path
        record = {
            "flowId": flow.flow_id,
            "sender": flow.sender,
            "receiver": flow.receiver,
            "pathId": path.path_id,
            "decisionSeconds": elapsed,
            "telemetryPeakAtDecision": snapshot.state.max_utilization(
                path.forward_links
            ),
            # A working agentic arm minimizes the chosen peak, so that
            # number alone cannot show it read anything. This is the load it
            # saw on the candidates it rejected.
            "telemetryCandidatePeak": candidate_peak(
                snapshot.state, self.candidates[flow.flow_id]
            ),
            # Provenance, not decoration: smoke-003 admitted four flows on a
            # view that had never been published, and the numbers looked fine.
            "telemetrySamplesAtDecision": snapshot.samples,
            "telemetrySampleAgeSeconds": snapshot.age_seconds(started),
            "telemetryWaitSeconds": round(waited, 6),
            "observedAt": datetime.now(UTC).isoformat(),
        }
        self.decisions.append(record)
        append_jsonl(self.evidence / "decisions.jsonl", record)
        return path.path_id

    # --------------------------------------------------------- agentic arm
    def _telemetry_meta(self, snapshot: TelemetrySnapshot, waited: float) -> dict[str, Any]:
        return {
            "samples": snapshot.samples,
            "sampleAgeSeconds": round(snapshot.age_seconds(monotonic()), 6),
            "windowSeconds": self.args.window,
            "waitSeconds": round(waited, 6),
        }

    def decide_with_agent(
        self,
        flow,
        cache: TelemetryCache,
        *,
        wait_after: float | None = None,
    ) -> str:
        """Submit one manual intent and wait for a validated path proposal.

        The intent and the telemetry barrier are identical to the classical
        arms. Only the chooser differs, so model latency is the agentic arm's
        measured overhead rather than a hidden change in inputs.
        """
        if self._runtime is None:
            raise RuntimeError("agent decision requested before runtime start")
        waited = 0.0
        snapshot = cache.snapshot
        if wait_after is not None:
            snapshot, waited = cache.wait_for_view_newer_than(
                wait_after, self.args.sample_interval * 4 + 1.0
            )
        # Match the classical arms: the telemetry barrier is provenance, not
        # decision latency. Model and capability time start after the view.
        decision_started = monotonic()
        candidates = self.candidates[flow.flow_id]
        intent = build_path_intent(
            flow,
            candidates,
            snapshot.state,
            self.tree,
            telemetry_meta=self._telemetry_meta(snapshot, waited),
        )
        append_jsonl(
            self.evidence / "agent-intents.jsonl",
            {
                "flowId": flow.flow_id,
                "intent": intent,
                "submittedAt": datetime.now(UTC).isoformat(),
            },
        )
        self._agent_finished.clear()
        with self._agent_lock:
            self._agent_record = None
        self._runtime.submit_intent(
            AGENT_ID,
            json.dumps(intent, sort_keys=True, separators=(",", ":")),
            source=f"runner-flow-arrival:{flow.flow_id}",
        )
        if not self._agent_finished.wait(self.args.agent_timeout):
            self._agent_failure(
                flow,
                f"agent decision exceeded {self.args.agent_timeout:g}s",
                None,
            )
        with self._agent_lock:
            record = self._agent_record
        if record is None:
            self._agent_failure(flow, "agent invocation produced no record", None)
            raise AssertionError("unreachable")
        result = record.result
        if result.status.value != "succeeded":
            issue = (
                result.issue.model_dump(mode="json", by_alias=True)
                if result.issue is not None
                else None
            )
            self._agent_failure(
                flow,
                f"agent invocation ended {result.status.value}",
                {"issue": issue, "record": record.model_dump(mode="json", by_alias=True)},
            )
        if len(result.action_results) != 1:
            self._agent_failure(
                flow,
                "agent invocation did not execute exactly one capability",
                record.model_dump(mode="json", by_alias=True),
            )
        action = result.action_results[0]
        if action.status.value != "succeeded":
            self._agent_failure(
                flow,
                f"path capability ended {action.status.value}",
                action.model_dump(mode="json", by_alias=True),
            )
        try:
            path_id = parse_path_choice(
                result.response,
                expected_flow_id=flow.flow_id,
                candidates=candidates,
            )
        except ValueError as error:
            self._agent_failure(
                flow,
                f"invalid agent path proposal: {error}",
                record.model_dump(mode="json", by_alias=True),
            )
            raise AssertionError("unreachable")
        path = self.candidates_by_id[flow.flow_id][path_id]
        if self._installer is None or self._installer.path_for(flow.flow_id) is None:
            self._agent_failure(
                flow,
                "capability reported success but no path was installed",
                record.model_dump(mode="json", by_alias=True),
            )
        elapsed = monotonic() - decision_started
        self.assignment[flow.flow_id] = path
        best_predicted = min(
            (
                predicted_peak(flow, candidate, snapshot.state)
                for candidate in candidates
            ),
            default=0.0,
        )
        chosen_predicted = predicted_peak(flow, path, snapshot.state)
        record_payload = {
            "flowId": flow.flow_id,
            "sender": flow.sender,
            "receiver": flow.receiver,
            "pathId": path.path_id,
            "decisionSeconds": elapsed,
            "telemetryPeakAtDecision": snapshot.state.max_utilization(
                path.forward_links
            ),
            "telemetryCandidatePeak": candidate_peak(snapshot.state, candidates),
            "telemetrySamplesAtDecision": snapshot.samples,
            "telemetrySampleAgeSeconds": snapshot.age_seconds(decision_started),
            "telemetryWaitSeconds": round(waited, 6),
            "observedAt": datetime.now(UTC).isoformat(),
            "agentStatus": "succeeded",
            "agentInvocationId": result.invocation_id,
            "agentModel": self.args.model,
            "agentMessage": (
                result.response.message if result.response is not None else None
            ),
            "agentProposal": (
                result.response.proposals[0].model_dump(mode="json", by_alias=True)
                if result.response is not None and result.response.proposals
                else None
            ),
            "agentAction": action.model_dump(mode="json", by_alias=True),
            "agentTimings": result.timings.model_dump(mode="json", by_alias=True),
            "chosenPredictedPeak": chosen_predicted,
            "bestCandidatePredictedPeak": best_predicted,
            "optimalityGap": chosen_predicted - best_predicted,
        }
        self.decisions.append(record_payload)
        append_jsonl(self.evidence / "decisions.jsonl", record_payload)
        return path.path_id

    def _agent_failure(
        self,
        flow,
        reason: str,
        detail: Any,
    ) -> None:
        payload = {
            "flowId": flow.flow_id,
            "reason": reason,
            "detail": detail,
            "observedAt": datetime.now(UTC).isoformat(),
        }
        write_json(self.evidence / f"agent-failure-{flow.flow_id}.json", payload)
        append_jsonl(self.evidence / "agent-failures.jsonl", payload)
        raise RuntimeError(f"agent decision failed for {flow.flow_id}: {reason}")

    # ------------------------------------------------------------- traffic
    def iperf_dir(self, phase: str | None = None) -> Path:
        """Raw iperf evidence directory, created on demand.

        Kept lazy so ``start_flow``/``collect`` work no matter who created the
        evidence tree: a missing directory used to turn every parsed report
        into a silent ``measurement-error.json``. ``phase`` separates the
        admission traffic from the common measurement run so a parser can
        never pick up a longer admission report by accident.
        """
        path = self.evidence / "iperf"
        resolved = self._iperf_phase if phase is None else phase
        if resolved:
            path = path / resolved
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _start_server(
        self,
        flow,
        *,
        phase: str | None = None,
        report_interval: float | None = None,
    ) -> None:
        # Node.popen() returns a single subprocess.Popen; only pexec()
        # returns a tuple. Servers log to a file so their never-read output can
        # not fill a pipe buffer and stall iperf.
        server_handle = (
            self.iperf_dir(phase) / f"{flow.flow_id}.server.out"
        ).open("w")
        self.server_handles.append(server_handle)
        self.servers[flow.receiver] = self.network.get(flow.receiver).popen(
            iperf_server_command(flow.port, report_interval),
            shell=False,
            stdout=server_handle,
            stderr=subprocess.STDOUT,
        )

    def _start_client(
        self,
        flow,
        duration_seconds: int,
        *,
        phase: str | None = None,
        report_interval: float | None = None,
    ) -> None:
        client_host = self.network.get(flow.sender)
        self.clients[flow.flow_id] = (
            client_host.popen(
                iperf_client_command(
                    self.tree.hosts[flow.receiver].ipv4,
                    flow.port,
                    flow.rate_mbps,
                    duration_seconds,
                    report_interval,
                ),
                shell=False,
                stderr=subprocess.STDOUT,
            ),
            flow,
            monotonic(),
        )

    def start_flow(
        self,
        flow,
        *,
        duration_seconds: int | None = None,
        phase: str | None = None,
        report_interval: float | None = None,
    ) -> None:
        """Start one flow for the admission phase (or an explicit duration)."""
        if duration_seconds is None:
            duration_seconds = max(
                int(self.end_tick - monotonic()), self.args.duration_min
            )
        self._start_server(
            flow, phase=phase, report_interval=report_interval
        )
        self._start_client(
            flow,
            duration_seconds,
            phase=phase,
            report_interval=report_interval,
        )

    def _reset_traffic(self) -> None:
        """Stop and reap the admission phase before measuring a common window."""
        self._stop_traffic()
        for proc, _flow, _started in self.clients.values():
            # ``pkill`` already delivered the signal; cap the reap so one stuck
            # local handle cannot turn a 100-flow reset into a 100-minute wait.
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:  # noqa: BLE001 - teardown is best effort
                    pass
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
        self.clients.clear()
        self.servers.clear()
        self._close_logs()

    def _start_measurement_phase(self) -> None:
        """Start every flow at once and measure one identical window.

        Decisions are made during the admission phase, where earlier flows'
        load is real. The throughput number, however, must not depend on how
        long a flow was admitted before the last one: each flow is restarted
        here and gets the same ``--duration`` window against the already
        installed paths. Servers come up first so no flow loses its first
        datagrams to a bind race.
        """
        started_at = monotonic()
        self._iperf_phase = "measure"
        self.clients.clear()
        self.servers.clear()
        self._close_logs()
        # iperf v2's report interval is whole seconds; the telemetry sampler
        # may run faster, and the evidence only needs the time series.
        report_interval = max(1, int(round(self.args.sample_interval)))
        for flow in self.flows:
            self._start_server(
                flow,
                phase="measure",
                report_interval=report_interval,
            )
        # Give iperf's UDP sockets a moment to bind before the first datagram.
        sleep(min(0.5, max(0.05, self.args.sample_interval / 2)))
        self.measurement_started = monotonic()
        duration = max(1, int(round(self.args.duration)))
        for flow in self.flows:
            self._start_client(
                flow,
                duration,
                phase="measure",
                report_interval=report_interval,
            )
        self.end_tick = self.measurement_started + self.args.duration
        self.measurement_restart_seconds = monotonic() - started_at

    def _read_report(self, proc: Any) -> str:
        """Drain a client's merged stdout/stderr, killing it if it overstays."""
        try:
            data, _err = proc.communicate(timeout=self.args.grace)
        except subprocess.TimeoutExpired:
            proc.kill()
            data, _err = proc.communicate(timeout=self.args.grace)
        return (data or b"").decode("utf-8", "replace")

    def _server_text(self, flow_id: str, phase: str | None = None) -> str:
        path = self.iperf_dir(phase) / f"{flow_id}.server.out"
        return path.read_text() if path.exists() else ""

    def collect(self) -> dict[str, Any]:
        """Join client reports with server counters into measurements.

        Client pipes are drained first, so a flow whose ``-t`` outlives
        ``end_tick`` still gets to print its ``Sent`` line; only then is the
        traffic stopped, because an iperf server writes its receive-side
        summary on exit and that line is the only place iperf 2.2.x reports
        delivered datagrams.
        """
        clients: dict[str, tuple[str, float]] = {}
        for flow_id, (proc, _flow, started) in self.clients.items():
            text = self._read_report(proc)
            (self.iperf_dir() / f"{flow_id}.client.out").write_text(text)
            clients[flow_id] = (text, max(self.end_tick - started, 1.0))
        self._stop_traffic()
        self._close_logs()

        per_flow: dict[str, Any] = {}
        for flow_id, (text, runtime) in clients.items():
            duration = int(round(runtime))
            per_flow[flow_id] = {
                **combine_reports(
                    parse_iperf_client_report(text, duration),
                    parse_iperf_server_report(self._server_text(flow_id), duration),
                    duration,
                ),
                "runtimeSeconds": runtime,
            }
        delivered = [item["deliveredPps"] for item in per_flow.values()]
        return {
            # Every flow measured here ran in the same post-admission restart
            # window for exactly --duration seconds, so a per-flow average is
            # no longer contaminated by how long that flow sat in the ramp.
            "mode": (
                "common-window"
                if self.measurement_started is not None
                else "per-flow-lifetime"
            ),
            "windowSeconds": self.args.duration,
            "perFlow": per_flow,
            "aggregateDeliveredPps": sum(delivered),
            "meanPerFlowPps": statistics.fmean(delivered) if delivered else 0.0,
            "parsableFlows": sum(item["parsed"] for item in per_flow.values()),
            "jainFairness": jain(delivered),
        }

    # ------------------------------------------------------------------ main
    def run(self) -> int:
        args = self.args
        args.evidence.mkdir(parents=True, exist_ok=True)
        progress = TrialProgress(args.evidence / "progress.json")
        progress.update(
            "starting",
            force=True,
            arm=args.arm,
            flows=len(self.flows),
            k=args.k,
        )
        write_json(
            args.evidence / "trial-config.json",
            {
                **{key: str(value) for key, value in vars(args).items()},
                "switchCount": len(self.tree.switches),
                "hostCount": len(self.tree.hosts),
                "candidateCounts": sorted(
                    {len(self.candidates[flow.flow_id]) for flow in self.flows}
                ),
            },
        )
        # A killed runner cannot clean up after itself, and the old run's
        # bridges/interfaces make require_clean_host() refuse the next trial.
        # Recover the recorded run *before* the cleanliness gate: recovery is
        # the only step that can remove those resources safely.
        runtime_recovery: str | None = None
        progress.update("preflight", force=True)
        runtime_recovery = teardown_orphaned_runtime()
        if runtime_recovery:
            print(f"runtime recovery: {runtime_recovery}", file=sys.stderr)
        progress.update(
            "preflight",
            force=True,
            recovery=runtime_recovery,
        )
        self.require_clean_host()
        if self.agentic:
            try:
                self.warm_agent()
            except Exception as error:  # noqa: BLE001 - evidence before exit
                write_json(
                    args.evidence / "failure.json",
                    {
                        "type": type(error).__name__,
                        "error": str(error),
                        "traceback": "".join(
                            traceback.format_exception(
                                type(error), error, error.__traceback__
                            )
                        ),
                    },
                )
                write_json(
                    args.evidence / "summary.json",
                    {
                        "passed": False,
                        "stopReason": "agent-warmup-failed",
                        "arm": args.arm,
                        "k": args.k,
                        "flows": args.flows,
                        "seed": args.seed,
                    },
                )
                progress.finish(
                    passed=False, stop_reason="agent-warmup-failed"
                )
                return 1
        runtime = self.runtime()
        report = None
        raw_report = None
        stop_error: dict[str, Any] | None = None
        stop_reason = "not-started"
        measurements: dict[str, Any] = {}
        cache: TelemetryCache | None = None
        try:
            progress.update("runtime", force=True, recovery=runtime_recovery)
            runtime.start()
            progress.update("telemetry", force=True)
            meter = LinkLoadMeter(
                self.tree,
                command,
                capture_path=args.evidence / "telemetry-dump-ports.txt",
            )
            cache = TelemetryCache(
                meter,
                self.tree.capacity_mbps,
                args.sample_interval,
                args.window,
                args.evidence,
            )
            cache.start()
            self.seed_neighbors()
            # Both agentic arms reserve the same per-flow reasoning budget.
            # The reserve is an upper bound for reporting and for the admission
            # deadline; it no longer sets the trial length, because the measured
            # window starts only after the last flow has been admitted.
            budget_per_flow = (
                args.agent_budget if self.agentic else args.sample_interval
            )
            self.planned_admission_seconds = (
                self.stagger * len(self.flows)
                + budget_per_flow * len(self.flows)
            )
            admission_client_seconds = max(
                int(
                    self.planned_admission_seconds
                    + args.warmup
                    + args.duration
                    + args.grace
                ),
                int(args.duration) + 1,
            )
            self.admission_started = monotonic()
            admission_deadline = (
                self.admission_started
                + self.planned_admission_seconds
                + max(2.0 * args.sample_interval, 5.0)
            )
            self.end_tick = self.admission_started + admission_client_seconds
            self._iperf_phase = "admission"
            targets = arrival_targets(
                self.admission_started, self.stagger, len(self.flows)
            )
            progress.update(
                "admission",
                force=True,
                flows=len(self.flows),
                admitted=0,
            )
            admitted_at: float | None = None
            for index, flow in enumerate(self.flows):
                target = targets[index]
                # Fixed clock: an overrun never adds a second stagger to every
                # later arrival. The next target is used as-is, and the slip is
                # recorded rather than silently stretching the admission span.
                sleep(max(0.0, target - monotonic()))
                if monotonic() > admission_deadline:
                    raise RuntimeError(
                        "admission exceeded its planning budget"
                        f" ({self.planned_admission_seconds:.1f}s); raise"
                        " --stagger/--agent-stagger/--agent-budget or lower"
                        " the load point"
                    )
                decision_started = monotonic()
                # Every flow after the first waits for a view published after
                # the previous flow's traffic began, so B1 decides on load that
                # actually exists instead of on whatever the clock allowed.
                if self.agentic:
                    self.decide_with_agent(flow, cache, wait_after=admitted_at)
                else:
                    self.decide(flow, cache, wait_after=admitted_at)
                self.start_flow(
                    flow,
                    duration_seconds=admission_client_seconds,
                    phase="admission",
                )
                started = monotonic()
                admitted_at = started
                next_target = (
                    targets[index + 1]
                    if index + 1 < len(targets)
                    else target + self.stagger
                )
                arrival_lag = max(0.0, started - target)
                schedule_slip = max(0.0, started - next_target)
                self.arrival_lags.append(arrival_lag)
                self.schedule_slips.append(schedule_slip)
                append_jsonl(
                    args.evidence / "arrivals.jsonl",
                    {
                        "flowId": flow.flow_id,
                        "scheduledOffsetSeconds": round(
                            target - self.admission_started, 6
                        ),
                        "decisionStartedOffsetSeconds": round(
                            decision_started - self.admission_started, 6
                        ),
                        "flowStartedOffsetSeconds": round(
                            started - self.admission_started, 6
                        ),
                        "arrivalLagSeconds": round(arrival_lag, 6),
                        "scheduleSlipSeconds": round(schedule_slip, 6),
                        "telemetrySamplesAtDecision": (
                            self.decisions[-1].get(
                                "telemetrySamplesAtDecision", 0
                            )
                            if self.decisions
                            else 0
                        ),
                    },
                )
                progress.update(
                    "admission",
                    admitted=index + 1,
                    flows=len(self.flows),
                )
            self.admission_seconds = monotonic() - self.admission_started
            progress.update(
                "settle",
                force=True,
                admissionSeconds=round(self.admission_seconds, 3),
            )
            # Let the last admission settle while earlier flows are still
            # running, then stop that traffic and measure one fresh, identical
            # window per flow. The restart is what keeps the throughput number
            # independent of each flow's admission order and of model latency.
            sleep(max(0.0, args.warmup))
            progress.update("restart", force=True)
            self._reset_traffic()
            self._start_measurement_phase()
            progress.update(
                "measurement",
                force=True,
                durationSeconds=args.duration,
            )
            while True:
                remaining = self.end_tick - monotonic()
                if remaining <= 0:
                    break
                sleep(min(5.0, remaining))
                progress.update(
                    "measurement",
                    remainingSeconds=round(
                        max(0.0, self.end_tick - monotonic()), 3
                    ),
                )
            stop_reason = "measured"
            progress.update("stopping", force=True)
        except Exception as error:  # noqa: BLE001 - evidence first, nonzero exit
            stop_reason = "run-error"
            write_json(
                args.evidence / "failure.json",
                {
                    "type": type(error).__name__,
                    "error": str(error),
                    "traceback": "".join(
                        traceback.format_exception(
                            type(error), error, error.__traceback__
                        )
                    ),
                },
            )
        finally:
            progress.update("cleanup", force=True)
            if cache:
                cache.stop()
            # Clients hold unread pipes when the run died early; stopping the
            # traffic first is what lets collect() return instead of blocking
            # forever and skipping the teardown below.
            if stop_reason != "measured":
                self._stop_traffic()
            measurements = self._safe_collect()
            self._stop_traffic()
            self._close_logs()
            # Stop the run while the ledger is still open. Closing the ledger
            # first leaves teardown unrecordable, which made the framework
            # report state=failed and "cleanup is not verified" for trials that
            # were in fact clean.
            #
            # ``ExperimentRuntime.stop`` raises when the framework already
            # marked the run failed ("cannot stop experiment runtime from
            # failed"). That must not skip the summary: record the stop error,
            # close the ledger, probe cleanup, and let the trial fail cleanly.
            try:
                report = runtime.stop(drain=False, timeout_seconds=60)
            except Exception as error:  # noqa: BLE001 - evidence before exit
                stop_error = {
                    "type": type(error).__name__,
                    "error": str(error),
                    "traceback": "".join(
                        traceback.format_exception(
                            type(error), error, error.__traceback__
                        )
                    ),
                }
                write_json(args.evidence / "stop-error.json", stop_error)
                if stop_reason == "measured":
                    stop_reason = "stop-error"
                report = None
            self._collect_agent_usage()
            if self._ledger:
                try:
                    self._ledger.close()
                except Exception as error:  # noqa: BLE001
                    write_json(
                        args.evidence / "ledger-close-error.json",
                        {"type": type(error).__name__, "error": str(error)},
                    )
            try:
                cleanup = self._verify_cleanup()
            except Exception as error:  # noqa: BLE001 - still write a summary
                cleanup = {
                    "verified": False,
                    "remainingInterfaces": [],
                    "bridgesPresent": [],
                    "evidence": [],
                    "error": f"{type(error).__name__}: {error}",
                }
            write_json(args.evidence / "cleanup.json", cleanup)
            if report is not None:
                # Keep the framework's own words, including its blanket
                # cleanup gap, beside the summary rather than inside it.
                raw_report = report.model_dump(mode="json", by_alias=True)
                write_json(args.evidence / "runtime-report.json", raw_report)
        telemetry_health = cache.health.as_dict() if cache else None
        blind_telemetry = bool(cache and cache.health.blind)
        informed = telemetry_informed(self.decisions)
        agent_ok = (not self.agentic) or (
            len(self.decisions) == len(self.flows)
            and all(
                item.get("agentStatus") == "succeeded" for item in self.decisions
            )
        )
        agent_metrics = None
        if self.agentic:
            total_seconds = [
                item["agentTimings"].get("totalSeconds")
                for item in self.decisions
                if isinstance(item.get("agentTimings"), dict)
                and isinstance(item["agentTimings"].get("totalSeconds"), (int, float))
            ]
            reasoning_seconds = [
                item["agentTimings"].get("reasoningSeconds")
                for item in self.decisions
                if isinstance(item.get("agentTimings"), dict)
                and isinstance(
                    item["agentTimings"].get("reasoningSeconds"), (int, float)
                )
            ]
            gaps = [
                item["optimalityGap"]
                for item in self.decisions
                if isinstance(item.get("optimalityGap"), (int, float))
            ]
            agent_metrics = {
                "id": AGENT_ID,
                "model": self.args.model,
                "invocations": len(self.decisions),
                "failures": max(len(self.flows) - len(self.decisions), 0),
                "medianAgentTotalSeconds": (
                    statistics.median(total_seconds) if total_seconds else None
                ),
                "medianAgentReasoningSeconds": (
                    statistics.median(reasoning_seconds)
                    if reasoning_seconds
                    else None
                ),
                "medianOptimalityGap": statistics.median(gaps) if gaps else None,
                "tokens": self._agent_tokens(),
                "admissionSeconds": self.admission_seconds,
                "plannedAdmissionSeconds": self.planned_admission_seconds,
                "admissionOverBudget": (
                    self.admission_seconds is not None
                    and self.planned_admission_seconds is not None
                    and self.admission_seconds > self.planned_admission_seconds
                ),
                "installerHistory": (
                    self._installer.history if self._installer is not None else []
                ),
            }
        skew_flows = (
            sum(
                self.tree.hosts[flow.receiver].pod == args.skew_pod
                for flow in self.flows
            )
            if args.skew_pod is not None
            else 0
        )
        summary = {
            "passed": trial_passed(
                stop_reason,
                cleanup,
                measurements,
                len(self.flows),
                args.arm,
                telemetry_blind=blind_telemetry,
                decisions=self.decisions,
                agent_ok=agent_ok,
            ),
            "stopReason": stop_reason,
            "arm": args.arm,
            "k": args.k,
            "flows": args.flows,
            "seed": args.seed,
            "rateMbps": args.rate_mbps,
            "staggerSeconds": self.stagger,
            "agentStaggerSeconds": args.agent_stagger,
            "skew": {
                "pod": args.skew_pod,
                "requestedRatio": args.skew_ratio,
                "flowsInPod": skew_flows,
                "realizedRatio": (
                    skew_flows / len(self.flows) if self.flows else 0.0
                ),
            },
            "decisions": len(self.decisions),
            "medianDecisionSeconds": (
                statistics.median(
                    item["decisionSeconds"] for item in self.decisions
                )
                if self.decisions
                else None
            ),
            "agent": agent_metrics,
            "telemetry": telemetry_health,
            "telemetryInformed": informed,
            "decisionSampleCounts": [
                item["telemetrySamplesAtDecision"] for item in self.decisions
            ],
            "measurement": {
                "mode": measurements.get("mode"),
                "windowSeconds": args.duration,
                "warmupSeconds": args.warmup,
                "admissionSeconds": self.admission_seconds,
                "plannedAdmissionSeconds": self.planned_admission_seconds,
                "arrivalScheduleSlipped": any(
                    slip > 1e-6 for slip in self.schedule_slips
                ),
                "maxArrivalSlipSeconds": max(self.schedule_slips, default=0.0),
                "maxArrivalLagSeconds": max(self.arrival_lags, default=0.0),
                "restartSeconds": self.measurement_restart_seconds,
                # Monotonic ticks align this block with telemetry-series.json.
                "admissionStartedTick": self.admission_started,
                "measurementStartTick": self.measurement_started,
                "measurementEndTick": self.end_tick,
                "measurementStartSeconds": (
                    self.measurement_started - self.admission_started
                    if self.measurement_started is not None
                    and self.admission_started is not None
                    else None
                ),
                "measurementEndSeconds": (
                    self.end_tick - self.admission_started
                    if self.end_tick is not None
                    and self.admission_started is not None
                    and self.measurement_started is not None
                    else None
                ),
            },
            "measurements": measurements,
            "cleanup": cleanup,
            "stopError": stop_error,
            "runtimeRecovery": runtime_recovery,
            "runtimeReport": reconcile_runtime_report(raw_report, cleanup),
        }
        write_json(args.evidence / "summary.json", summary)
        progress.finish(passed=summary["passed"], stop_reason=stop_reason)
        print(json.dumps(summary["measurements"], indent=2))
        if blind_telemetry:
            print(
                f"WARNING: telemetry meter was blind (0 counter fields parsed"
                f" across {telemetry_health['bridges']} bridges), so {args.arm}"
                " decisions carried no load signal at all. Inspect the dialect"
                f" capture at {telemetry_health['raw_capture']}.",
                file=sys.stderr,
            )
        elif args.arm in TELEMETRY_DEPENDENT_ARMS and not informed:
            print(
                f"WARNING: {args.arm} decided on views that were never sampled"
                f" in time (per-decision sample counts "
                f"{summary['decisionSampleCounts']}). Admissions finish before"
                " the meter publishes: raise --stagger (or --agent-stagger for"
                " agentic arms) to at least --sample-interval.",
                file=sys.stderr,
            )
        if summary["measurement"]["arrivalScheduleSlipped"]:
            print(
                f"WARNING: arrivals slipped the fixed schedule by up to"
                f" {summary['measurement']['maxArrivalSlipSeconds']:.2f}s."
                " The arm cannot keep its arrival gap; raise --stagger (or"
                " --agent-stagger for agentic arms) above the slowest decision"
                " or the per-arrival load states will differ between arms.",
                file=sys.stderr,
            )
        verdict = sys.stdout if summary["passed"] else sys.stderr
        print(
            f"{'PASS' if summary['passed'] else 'FAIL'}"
            f" arm={args.arm} k={args.k} flows={args.flows} seed={args.seed}"
            f" stopReason={stop_reason}"
            f" parsable={measurements.get('parsableFlows')}/{len(self.flows)}"
            f" blindTelemetry={blind_telemetry}"
            f" telemetryInformed={informed}"
            f" cleanupVerified={cleanup['verified']}",
            file=verdict,
        )
        return 0 if summary["passed"] else 1

    def _safe_collect(self) -> dict[str, Any]:
        try:
            return self.collect()
        except Exception as error:  # noqa: BLE001
            write_json(
                self.evidence / "measurement-error.json",
                {
                    "type": type(error).__name__,
                    "error": str(error),
                    "traceback": "".join(
                        traceback.format_exception(
                            type(error), error, error.__traceback__
                        )
                    ),
                },
            )
            return {"perFlow": {}, "error": str(error)}

    def _stop_traffic(self) -> None:
        if self.network is None:
            return
        hosts = {flow.sender for flow in self.flows} | {
            flow.receiver for flow in self.flows
        }
        for name in sorted(hosts):
            try:
                self.network.get(name).pexec(["pkill", "-9", "-f", "iperf"])
            except Exception:
                pass  # teardown of the runtime is the real cleanup boundary
        for proc in self.servers.values():
            try:
                proc.terminate()
                proc.wait(timeout=self.args.grace)
            except Exception:
                pass

    def _close_logs(self) -> None:
        for handle in self.server_handles:
            try:
                handle.close()
            except OSError:
                pass
        self.server_handles.clear()

    def _verify_cleanup(self) -> dict[str, Any]:
        links = {item["ifname"] for item in json.loads(command("ip", "-j", "link"))}
        bridges = set(command("ovs-vsctl", "list-br").splitlines())
        remaining = sorted(
            name for name in links if name.split("-")[0] in self.tree.switches or
            name.split("-")[0] in self.tree.hosts
        )
        present = sorted(bridges & set(self.tree.switches))
        verified = not remaining and not present
        return {
            "verified": verified,
            "remainingInterfaces": remaining,
            "bridgesPresent": present,
            "evidence": (
                [
                    "ip -j link: no interface named after any scenario switch"
                    " or host remains",
                    f"ovs-vsctl list-br: none of the {len(self.tree.switches)}"
                    " scenario bridges remains",
                ]
                if verified
                else []
            ),
        }

def _parse_optional_bool(value: str) -> bool | None:
    lowered = value.strip().lower()
    if lowered in {"none", "auto", ""}:
        return None
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    raise argparse.ArgumentTypeError(
        f"expected true, false, or auto; got {value!r}"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", required=True, choices=ALL_ARMS)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--flows", type=int, required=True)
    parser.add_argument("--rate-mbps", type=float, default=12.0)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--queue-size", type=int, default=100)
    parser.add_argument(
        "--stagger",
        type=float,
        default=6.0,
        help="fixed seconds between new-flow arrivals; must be >= "
        "--sample-interval and should exceed the slowest decision so the "
        "schedule (and therefore the load state seen per arrival) is the same "
        "for every arm",
    )
    parser.add_argument(
        "--agent-stagger",
        type=float,
        default=None,
        help="arrival gap for the agentic arm when it must exceed"
        " --stagger; defaults to --stagger",
    )
    parser.add_argument(
        "--skew",
        default="",
        help="destination-pod skew POD:RATIO (e.g. 3:0.7); empty disables it",
    )
    parser.add_argument(
        "--warmup",
        type=float,
        default=5.0,
        help="seconds to let all admitted flows settle after the last arrival, "
        "before the common measurement window restarts",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=45.0,
        help="common measurement window, in seconds, shared by every flow",
    )
    parser.add_argument("--duration-min", type=int, default=10)
    parser.add_argument(
        "--grace",
        type=float,
        default=60.0,
        help="extra seconds to wait for an iperf client to finish before"
        " killing it; also bounds report collection",
    )
    parser.add_argument(
        "--sample-interval",
        type=float,
        default=1.0,
        help="telemetry sampling period in seconds (default: 1.0 s)",
    )
    parser.add_argument("--window", type=float, default=10.0)
    parser.add_argument(
        "--agent-timeout",
        type=float,
        default=120.0,
        help="seconds to wait for one Global Coordinator decision",
    )
    parser.add_argument(
        "--agent-budget",
        type=float,
        default=20.0,
        help="per-flow admission planning budget for the agentic arm; used for "
        "reporting and the hard admission deadline, not to set the measurement "
        "window",
    )
    parser.add_argument(
        "--ollama-host",
        default=DEFAULT_OLLAMA_HOST,
        help="Ollama host for the Global Coordinator agent",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_OLLAMA_MODEL,
        help="Ollama model name for the Global Coordinator (paper: nemotron-3:30b)",
    )
    parser.add_argument(
        "--think",
        type=_parse_optional_bool,
        default=None,
        help="optional Ollama think flag (true, false, or auto)",
    )
    args = parser.parse_args(argv)
    for name in ("agent_timeout", "agent_budget"):
        if getattr(args, name) <= 0:
            parser.error(f"--{name.replace('_', '-')} must be positive")
    try:
        validate_schedule(args.stagger, args.sample_interval)
        if args.agent_stagger is not None:
            validate_schedule(args.agent_stagger, args.sample_interval)
    except ValueError as error:
        parser.error(str(error))
    try:
        skew = parse_skew(args.skew)
    except ValueError as error:
        parser.error(str(error))
    args.skew_pod = skew[0] if skew else None
    args.skew_ratio = skew[1] if skew else 0.0
    if args.skew_pod is not None and args.skew_pod >= args.k:
        parser.error(f"--skew pod {args.skew_pod} is outside k={args.k} pods")
    if args.flows * 2 > (args.k ** 3) // 4:
        parser.error(f"k={args.k} cannot host {args.flows} endpoint-disjoint flows")
    return args


def main(argv: list[str] | None = None) -> int:
    trial = BaselineTrial(parse_args(argv))
    try:
        return trial.run()
    finally:
        # Success, failure, or traceback: the evidence on disk belongs to the
        # sudo invoker, not root.
        claim_ownership(trial.evidence)


if __name__ == "__main__":
    raise SystemExit(main())
