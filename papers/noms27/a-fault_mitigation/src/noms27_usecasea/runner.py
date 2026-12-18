"""Live single-trial runner for NOMS 2027 Use Case A (Fault Mitigation).

Run on the Mininet/OVS host as root:

    sudo .venv/bin/python -m noms27_usecasea.runner \
        --architecture distributed --switches 25 --faults 1 \
        --evidence results/trial-001

Protocol (identical for distributed and hierarchical architectures):
1. Compile and deploy the 4-wide mesh (``N`` switches + ``h1``, ``h2``) with
   ``N`` local switch agents (plus ``global-agent@network`` in hierarchical
   mode) through ``ExperimentRuntime`` (``mininet-ovs``) and ``SQLiteRunLedger``.
2. Seed baseline ``priority=100`` primary corridor flows, ``priority=110``
   Column-1 local bypass transit flows, and static host ARP entries; verify
   pre-fault ``h1 <-> h2`` reachability.
3. Inject ``F`` simultaneous link failures by bringing down both endpoint OVS
   switch ports (``ip link set dev <port> down``), verify primary connectivity
   is severed, start the mitigation clock, and dispatch event-scoped fault
   activations (``2F`` adjacent switch agents in ``distributed``; ``F`` global
   coordinator events delegating to ``2F`` switch agents in ``hierarchical``).
4. Record ``mitigationTimeSeconds`` at completion of the last
   ``openflow.flow.install`` remediation action, verify post-mitigation
   ``h1 <-> h2`` connectivity and OVS flow tables, extract input/output token
   usage from the run ledger, tear down cleanly, and write ``summary.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import threading
import traceback

# Root runs must not leave root-owned __pycache__ inside the user's virtualenv.
sys.dont_write_bytecode = True

from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

import yaml

from mininet_ai.agents import register_builtin_providers
from mininet_ai.audit import AuditRecorder
from mininet_ai.compiler import compile_experiment, save_deployment_plan
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.ledger import LedgerAuditSink, RunLedger, SQLiteRunLedger
from mininet_ai.substrates.mininet_ovs.observations import MininetOVSObservations
from mininet_ai.substrates.mininet_ovs.runtime import MininetOVSRuntime

from .intent import (
    FLOW_INSTALL_CAPABILITY,
    GLOBAL_AGENT_ID,
    build_distributed_fault_intent,
    build_hierarchical_global_intent,
    encode_intent,
    switch_agent_id,
)
from .model import ARCHITECTURES, Architecture, LinkFaultSpec
from .recovery import teardown_orphaned_runtime
from .routing import (
    baseline_install_commands,
    select_link_faults,
    static_arp_commands,
)
from .spec import (
    DEFAULT_OLLAMA_HOST,
    DEFAULT_OLLAMA_MODEL,
    experiment_document,
    ollama_model_config,
    write_experiment,
)
from .topology import H1_IPV4, H2_IPV4, MeshTopology, build_mesh
from .watcher import DetectedFaultEvent, PortStateWatcher


def run_host_command(*argv: str, timeout: float = 15.0) -> str:
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{argv!r} failed: {result.stderr.strip()}")
    return result.stdout


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str) + "\n")


def append_jsonl(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(value, default=str) + "\n")


def claim_ownership(path: Path) -> bool:
    """Hand root-written evidence back to ``SUDO_UID:SUDO_GID``."""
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
    """Ensure a previously chowned SQLite ledger is owned/0600 for current euid."""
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


def invocation_metrics(payload: Any) -> dict[str, Any] | None:
    """Extract Agno token metrics from one ledger audit payload."""
    if not isinstance(payload, dict):
        return None
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict):
        inner = payload.get("data")
        runtime = inner.get("runtime") if isinstance(inner, dict) else None
    metrics = runtime.get("metrics") if isinstance(runtime, dict) else None
    return metrics if isinstance(metrics, dict) else None


def collect_ledger_token_usage(
    ledger: RunLedger,
    run_id: str,
) -> dict[str, Any]:
    """Aggregate input/output/total tokens and per-agent breakdowns from a ledger."""
    totals = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}
    per_agent: dict[str, dict[str, int]] = {}
    invocation_count = 0
    found = False
    for item in ledger.records(run_id):
        if (
            item.category.value != "invocation"
            or item.type != "agent.invocation.completed"
        ):
            continue
        data: dict[str, Any] = (
            dict(item.data) if isinstance(item.data, dict) else {}
        )
        raw_inner = data.get("data")
        inner: dict[str, Any] = (
            dict(raw_inner) if isinstance(raw_inner, dict) else data
        )
        agent_id = str(inner.get("agentId") or data.get("agentId") or "unknown")
        metrics = invocation_metrics(data)
        if metrics is None:
            continue
        invocation_count += 1
        found = True
        agent_bucket = per_agent.setdefault(
            agent_id,
            {
                "invocations": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "totalTokens": 0,
            },
        )
        agent_bucket["invocations"] += 1
        for key in ("inputTokens", "outputTokens", "totalTokens"):
            value = metrics.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                totals[key] += value
                agent_bucket[key] += value
    return {
        "available": found,
        "completedInvocations": invocation_count,
        **totals,
        "perAgent": per_agent,
    }


def extract_completed_actions(records: list[Any]) -> list[dict[str, Any]]:
    """Collect every executed ActionResult across direct and coordinated records."""
    actions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for record in records:
        invocations = (
            [item.result for item in record.coordination.invocations]
            if record.coordination is not None and record.coordination.invocations
            else [record.result]
        )
        for inv in invocations:
            proposals_by_id = (
                {prop.id: prop for prop in inv.response.proposals}
                if inv.response is not None
                else {}
            )
            for action in inv.action_results:
                dedup_key = (inv.invocation_id, action.request_id)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                proposal = proposals_by_id.get(action.request_id)
                capability = (
                    proposal.capability
                    if proposal is not None
                    else str(action.output.get("capability") or "")
                )
                target = (
                    proposal.target
                    if proposal is not None
                    else str(
                        action.output.get("switch")
                        or action.output.get("target")
                        or ""
                    )
                )
                actions.append(
                    {
                        "requestId": action.request_id,
                        "agentId": inv.agent_id,
                        "capability": capability,
                        "target": target,
                        "status": action.status.value,
                        "changed": action.changed,
                        "completedAt": action.completed_at.isoformat(),
                        "output": action.output,
                    }
                )
    return actions


def evaluate_mitigation_records(
    records: list[Any],
    faults: list[LinkFaultSpec],
    *,
    injected_tick: float,
    completion_ticks: list[float],
) -> dict[str, Any]:
    """Verify that every expected endpoint detour flow succeeded and compute timing."""
    expected_switches = {
        repair.switch for fault in faults for repair in fault.repairs
    }
    actions = extract_completed_actions(records)
    succeeded_switches = {
        item["target"]
        for item in actions
        if item["capability"] == FLOW_INSTALL_CAPABILITY
        and item["status"] == "succeeded"
    }
    missing_switches = sorted(expected_switches - succeeded_switches)
    invocation_failures: list[str] = []
    coordination_issues: list[dict[str, Any]] = []
    activated_agents: set[str] = set()
    for record in records:
        if record.coordination is not None:
            for issue in record.coordination.issues:
                coordination_issues.append(
                    issue.model_dump(mode="json", by_alias=True)
                )
            for item in record.coordination.invocations:
                activated_agents.add(item.result.agent_id)
                if item.result.status.value != "succeeded":
                    invocation_failures.append(
                        f"{item.result.agent_id}:{item.result.status.value}"
                    )
        else:
            activated_agents.add(record.result.agent_id)
            if record.result.status.value != "succeeded":
                invocation_failures.append(
                    f"{record.result.agent_id}:{record.result.status.value}"
                )

    mitigation_seconds = (
        max(completion_ticks) - injected_tick if completion_ticks else None
    )
    all_actions_ok = (
        not missing_switches
        and not invocation_failures
        and not coordination_issues
        and mitigation_seconds is not None
    )
    return {
        "allActionsSucceeded": all_actions_ok,
        "mitigationTimeSeconds": mitigation_seconds,
        "expectedRepairCount": len(expected_switches),
        "succeededRepairSwitches": sorted(succeeded_switches),
        "missingRepairSwitches": missing_switches,
        "activatedAgents": sorted(activated_agents),
        "activatedAgentCount": len(activated_agents),
        "invocationFailures": invocation_failures,
        "coordinationIssues": coordination_issues,
        "actions": actions,
    }


def expected_root_requests(architecture: Architecture, fault_count: int) -> int:
    """Number of external event intents submitted upon fault detection.

    Both architectures submit one root intent per detected link fault:
    - ``distributed``: ``switch-agent@s_u`` repairs ``s_u`` and delegates over
      its compiled ``peer`` edge to ``switch-agent@s_v``.
    - ``hierarchical``: ``global-agent`` coordinates and delegates over
      ``parent`` edges to ``switch-agent@s_u`` and ``switch-agent@s_v``.
    """
    del architecture
    return fault_count


class FaultMitigationTrial:
    """Execute one live Mininet/OVS fault-mitigation trial."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.evidence: Path = args.evidence
        self.architecture: Architecture = args.architecture
        self.mesh: MeshTopology = build_mesh(
            args.switches,
            link_bandwidth_mbps=args.bandwidth_mbps,
        )
        self.faults: list[LinkFaultSpec] = select_link_faults(
            self.mesh,
            args.faults,
            seed=args.seed,
        )
        self.network: Any = None
        self._ledger: SQLiteRunLedger | None = None
        self._runtime: ExperimentRuntime | None = None
        self._lock = threading.Lock()
        self._all_done = threading.Event()
        self._submitted_event_ids: set[str] = set()
        self._completed_records: list[Any] = []
        self._completion_ticks: list[float] = []
        self._expected_count = expected_root_requests(
            self.architecture, len(self.faults)
        )

    def require_clean_host(self) -> None:
        if os.geteuid() != 0:
            raise PermissionError("live Mininet/OVS trials require root")
        links = {
            item["ifname"]
            for item in json.loads(run_host_command("ip", "-j", "link"))
        }
        scenario_names = set(self.mesh.switches) | set(self.mesh.hosts)
        bridges = set(run_host_command("ovs-vsctl", "list-br").splitlines())
        leftover_bridges = sorted(bridges & set(self.mesh.switches))
        leftover_links = sorted(
            name
            for name in links
            if any(
                name == node or name.startswith(f"{node}-")
                for node in scenario_names
            )
        )
        if leftover_bridges or leftover_links:
            raise RuntimeError(
                "scenario resource names are already in use: "
                f"{len(leftover_bridges)} bridges {leftover_bridges[:10]}, "
                f"{len(leftover_links)} interfaces {leftover_links[:10]}"
            )

    def verify_clean_after_stop(self) -> dict[str, Any]:
        links = {
            item["ifname"]
            for item in json.loads(run_host_command("ip", "-j", "link"))
        }
        scenario_names = set(self.mesh.switches) | set(self.mesh.hosts)
        bridges = set(run_host_command("ovs-vsctl", "list-br").splitlines())
        leftover_bridges = sorted(bridges & set(self.mesh.switches))
        leftover_links = sorted(
            name
            for name in links
            if any(
                name == node or name.startswith(f"{node}-")
                for node in scenario_names
            )
        )
        clean = not leftover_bridges and not leftover_links
        return {
            "clean": clean,
            "leftoverBridges": leftover_bridges,
            "leftoverInterfaces": leftover_links,
        }

    def warm_ollama(self) -> None:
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
        if not isinstance(response, dict) or "message" not in response:
            raise RuntimeError(f"unexpected Ollama warmup response: {response!r}")

    def build_runtime(self) -> ExperimentRuntime:
        model = ollama_model_config(
            host=self.args.ollama_host,
            name=self.args.model,
            think=self.args.think,
        )
        document = experiment_document(
            self.mesh,
            self.architecture,
            model=model,
            reasoning_timeout=f"{self.args.agent_timeout:g}s",
        )
        source = write_experiment(self.evidence / "experiment.yaml", document)
        yaml.safe_load(source.read_text())
        plan = compile_experiment(source)
        save_deployment_plan(plan, self.evidence / "plan.json")

        trial = self

        class CapturingObservations(MininetOVSObservations):
            def __init__(self, compiled_plan: Any, network: Any) -> None:
                super().__init__(compiled_plan, network)
                trial.network = network

        substrate = MininetOVSRuntime(observation_factory=CapturingObservations)
        registries = ProviderRegistries()
        register_builtin_providers(registries, substrate)

        ledger_path = self.evidence / "ledger.sqlite3"
        prepare_reused_ledger(ledger_path)
        ledger = SQLiteRunLedger(ledger_path)
        self._ledger = ledger
        audit = AuditRecorder(LedgerAuditSink(ledger))
        self._runtime = ExperimentRuntime(
            plan,
            substrate,
            registries,
            audit=audit,
            ledger=ledger,
            invocation_listener=self._on_invocation,
        )
        return self._runtime

    def _on_invocation(self, record: Any) -> None:
        tick = monotonic()
        payload = record.model_dump(mode="json", by_alias=True)
        append_jsonl(self.evidence / "agent-invocations.jsonl", payload)
        with self._lock:
            self._completed_records.append(record)
            self._completion_ticks.append(tick)
            if len(self._completed_records) >= self._expected_count:
                self._all_done.set()

    def seed_dataplane(self) -> None:
        for argv in baseline_install_commands(self.mesh):
            run_host_command(*argv)
        if self.network is None:
            raise RuntimeError("Mininet network handle was not captured on deploy")
        for host_name, commands in static_arp_commands(self.mesh).items():
            host_node = self.network.get(host_name)
            for argv in commands:
                proc = host_node.popen(
                    list(argv),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                _out, err = proc.communicate(timeout=10)
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"ARP seed failed on {host_name}: {err.strip()}"
                    )

    def probe_connectivity(self, *, count: int = 2, timeout_s: int = 1) -> bool:
        """Run bidirectional ICMP ping checks inside ``h1`` and ``h2`` namespaces."""
        if self.network is None:
            return False
        for src_name, dst_ip in (("h1", H2_IPV4), ("h2", H1_IPV4)):
            host_node = self.network.get(src_name)
            proc = host_node.popen(
                [
                    "ping",
                    "-c",
                    str(count),
                    "-W",
                    str(timeout_s),
                    "-i",
                    "0.2",
                    dst_ip,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            proc.communicate(timeout=max(5.0, count * timeout_s + 2.0))
            if proc.returncode != 0:
                return False
        return True

    def inject_link_faults(self) -> list[dict[str, Any]]:
        """Disable both switch interfaces for every selected link fault."""
        injected: list[dict[str, Any]] = []
        for fault in self.faults:
            for adapter in (fault.link.a_adapter, fault.link.b_adapter):
                run_host_command("ip", "link", "set", "dev", adapter, "down")
            injected.append(
                {
                    "faultId": fault.fault_id,
                    "row": fault.row,
                    "link": fault.link.name,
                    "adaptersDown": [
                        fault.link.a_adapter,
                        fault.link.b_adapter,
                    ],
                    "adjacentSwitches": list(fault.adjacent_switches),
                }
            )
        return injected

    def dispatch_single_fault(
        self,
        runtime: ExperimentRuntime,
        fault: LinkFaultSpec,
    ) -> dict[str, Any]:
        """Submit one event-scoped activation for a detected link fault."""
        if self.architecture == "distributed":
            agent_id = switch_agent_id(fault.forward_repair.switch)
            intent_obj = build_distributed_fault_intent(self.mesh, fault)
            mode = "distributed"
        else:
            agent_id = GLOBAL_AGENT_ID
            intent_obj = build_hierarchical_global_intent(self.mesh, fault)
            mode = "hierarchical"
        event = runtime.submit_intent(
            agent_id,
            encode_intent(intent_obj),
            source="link-fault-detector",
        )
        with self._lock:
            self._submitted_event_ids.add(event.event_id)
        return {
            "eventId": event.event_id,
            "faultId": fault.fault_id,
            "targetAgentId": agent_id,
            "mode": mode,
        }

    def run(self) -> int:
        self.evidence.mkdir(parents=True, exist_ok=True)
        diameter = self.mesh.diameter()
        write_json(
            self.evidence / "trial-config.json",
            {
                "architecture": self.architecture,
                "switches": self.mesh.n_switches,
                "diameter": diameter,
                "faultCount": len(self.faults),
                "seed": self.args.seed,
                "model": self.args.model,
                "ollamaHost": self.args.ollama_host,
                "think": self.args.think,
                "mitigationDeadlineSeconds": self.args.mitigation_deadline,
            },
        )
        recovery_note = teardown_orphaned_runtime()
        if recovery_note:
            print(f"runtime recovery: {recovery_note}", file=sys.stderr)
        self.require_clean_host()

        try:
            self.warm_ollama()
        except Exception as error:
            write_json(
                self.evidence / "failure.json",
                {
                    "phase": "warmup",
                    "type": type(error).__name__,
                    "error": str(error),
                    "traceback": traceback.format_exc(),
                },
            )
            write_json(
                self.evidence / "summary.json",
                {
                    "passed": False,
                    "stopReason": "agent-warmup-failed",
                    "architecture": self.architecture,
                    "switches": self.mesh.n_switches,
                    "faults": len(self.faults),
                    "seed": self.args.seed,
                },
            )
            return 1

        runtime = self.build_runtime()
        stop_reason = "not-started"
        passed = False
        evaluation: dict[str, Any] = {}
        tokens: dict[str, Any] = {}
        pre_fault_reachable = False
        post_mitigation_reachable = False
        injected_records: list[dict[str, Any]] = []
        dispatched_records: list[dict[str, Any]] = []
        detection_latencies: list[float] = []
        watcher: PortStateWatcher | None = None
        cleanup_check: dict[str, Any] = {"clean": False}

        try:
            runtime.start()
            self.seed_dataplane()
            pre_fault_reachable = self.probe_connectivity(count=2, timeout_s=1)
            if not pre_fault_reachable:
                raise RuntimeError(
                    "baseline pre-fault ping between h1 and h2 failed"
                )

            injected_tick_holder: list[float] = []
            dispatch_lock = threading.Lock()

            def on_detected(detected: DetectedFaultEvent) -> None:
                record = self.dispatch_single_fault(runtime, detected.fault)
                with dispatch_lock:
                    dispatched_records.append(record)
                    if injected_tick_holder:
                        detection_latencies.append(
                            max(0.0, detected.detected_tick - injected_tick_holder[0])
                        )

            watcher = PortStateWatcher(
                self.faults,
                read_links=lambda: run_host_command("ip", "-j", "link"),
                on_fault_detected=on_detected,
                poll_interval_seconds=self.args.poll_interval,
            )
            watcher.start()

            injected_utc = datetime.now(UTC).isoformat()
            injected_tick = monotonic()
            injected_tick_holder.append(injected_tick)
            injected_records = self.inject_link_faults()

            finished = self._all_done.wait(timeout=self.args.mitigation_deadline)
            watcher.stop()

            write_json(
                self.evidence / "faults.json",
                {
                    "injectedAt": injected_utc,
                    "faults": injected_records,
                    "dispatchedEvents": dispatched_records,
                    "detectionLatenciesSeconds": detection_latencies,
                    "watcherPolls": watcher.poll_count,
                    "watcherErrors": watcher.errors,
                },
            )

            with self._lock:
                records = list(self._completed_records)
                ticks = list(self._completion_ticks)

            evaluation = evaluate_mitigation_records(
                records,
                self.faults,
                injected_tick=injected_tick,
                completion_ticks=ticks,
            )
            evaluation["detectionLatenciesSeconds"] = detection_latencies
            evaluation["watcherPolls"] = watcher.poll_count
            if not finished:
                stop_reason = "mitigation-deadline-exceeded"
            elif not evaluation["allActionsSucceeded"]:
                stop_reason = "remediation-actions-incomplete"
            else:
                post_mitigation_reachable = self.probe_connectivity(
                    count=2, timeout_s=1
                )
                if not post_mitigation_reachable:
                    stop_reason = "post-mitigation-connectivity-failed"
                else:
                    stop_reason = "completed"

            if self._ledger is not None:
                tokens = collect_ledger_token_usage(self._ledger, runtime.run.id)
        except Exception as error:
            stop_reason = f"exception:{type(error).__name__}"
            write_json(
                self.evidence / "failure.json",
                {
                    "phase": "execution",
                    "type": type(error).__name__,
                    "error": str(error),
                    "traceback": traceback.format_exc(),
                },
            )
        finally:
            if watcher is not None:
                watcher.stop()
            try:
                runtime.stop()
            except Exception as error:
                write_json(
                    self.evidence / "teardown-error.json",
                    {"type": type(error).__name__, "error": str(error)},
                )
            if self._ledger is not None:
                self._ledger.close()
            cleanup_check = self.verify_clean_after_stop()
            write_json(self.evidence / "cleanup.json", cleanup_check)

        passed = (
            stop_reason == "completed"
            and pre_fault_reachable
            and post_mitigation_reachable
            and bool(evaluation.get("allActionsSucceeded"))
            and bool(cleanup_check.get("clean"))
        )
        if stop_reason == "completed" and not cleanup_check.get("clean"):
            stop_reason = "cleanup-verification-failed"

        summary = {
            "passed": passed,
            "stopReason": stop_reason,
            "architecture": self.architecture,
            "switches": self.mesh.n_switches,
            "diameter": diameter,
            "faults": len(self.faults),
            "seed": self.args.seed,
            "model": self.args.model,
            "mitigationTimeSeconds": evaluation.get("mitigationTimeSeconds"),
            "connectivity": {
                "preFaultReachable": pre_fault_reachable,
                "postMitigationReachable": post_mitigation_reachable,
            },
            "mitigation": evaluation,
            "tokens": tokens,
            "cleanup": cleanup_check,
        }
        write_json(self.evidence / "summary.json", summary)
        claim_ownership(self.evidence)
        return 0 if passed else 1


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


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--architecture",
        choices=ARCHITECTURES,
        required=True,
        help="coordination architecture to evaluate",
    )
    parser.add_argument(
        "--switches",
        type=int,
        default=25,
        help="number of switches N in the 4-wide mesh (N >= 4)",
    )
    parser.add_argument(
        "--faults",
        type=int,
        default=1,
        help="number of simultaneous primary-corridor link failures F",
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--evidence",
        type=Path,
        required=True,
        help="output evidence directory for this trial",
    )
    parser.add_argument("--ollama-host", default=DEFAULT_OLLAMA_HOST)
    parser.add_argument("--model", default=DEFAULT_OLLAMA_MODEL)
    parser.add_argument(
        "--think",
        type=_parse_optional_bool,
        default=None,
        help="optional Ollama think flag (true, false, or auto)",
    )
    parser.add_argument("--bandwidth-mbps", type=float, default=100.0)
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.2,
        help="port-state watcher polling interval in seconds (default: 0.2s)",
    )
    parser.add_argument("--agent-timeout", type=float, default=120.0)
    parser.add_argument(
        "--mitigation-deadline",
        type=float,
        default=300.0,
        help="maximum seconds to wait for all remediation actions",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        trial = FaultMitigationTrial(args)
        return trial.run()
    finally:
        claim_ownership(args.evidence)


if __name__ == "__main__":
    raise SystemExit(main())
