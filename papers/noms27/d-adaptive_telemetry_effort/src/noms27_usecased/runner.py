"""Live single-configuration runner for NOMS 2027 Use Case D.

Run on the Mininet/OVS host as root:

    sudo .venv/bin/python -m noms27_usecased.runner \
        --duration-ms 200 --interval-ms 250 --flaps 100 \
        --evidence results/t200-i250

Protocol:
1. Compile and deploy the single-switch ``h1 -- s1 -- h2`` specification with
   ``observationPolicies`` sampling ``ovs.port-state`` every ``I`` ms using
   ``latest`` aggregation through ``ExperimentRuntime`` + ``SQLiteRunLedger``.
2. Wait for baseline sampling to stabilize, then inject ``N`` phase-randomized
   interface flaps of duration ``T`` ms on ``s1-eth2`` via
   ``ip link set dev s1-eth2 down/up``.
3. Drain one final sampling interval, stop ``ExperimentRuntime``, extract all
   ``ovs.port-state`` events from ``SQLiteRunLedger``, compute capture rate and
   per-flap detection latencies, verify clean teardown, and write
   ``summary.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import traceback

# Root runs must not leave root-owned __pycache__ inside the user's virtualenv.
sys.dont_write_bytecode = True

from pathlib import Path
from time import sleep
from typing import Any

import yaml

from mininet_ai.agents import register_builtin_providers
from mininet_ai.compiler import compile_experiment, save_deployment_plan
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.ledger import SQLiteRunLedger
from mininet_ai.substrates.mininet_ovs.runtime import MininetOVSRuntime

from .flaps import DEFAULT_MIN_GAP_SECONDS, inject_flap_train, plan_flap_gaps
from .metrics import (
    DEFAULT_RECOVERY_SLACK_SECONDS,
    extract_port_observations,
    score_flaps,
)
from .model import (
    DEFAULT_FLAP_PORT,
    DEFAULT_SWITCH_NAME,
    PAPER_FLAPS_PER_CONFIG,
    FlapRecord,
)
from .recovery import teardown_orphaned_runtime
from .spec import experiment_document, write_experiment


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


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as stream:
        for row in rows:
            stream.write(json.dumps(row, default=str) + "\n")


def claim_ownership(path: Path) -> bool:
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


class TelemetryTrial:
    """Execute one live Mininet/OVS interface-flap telemetry trial."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.evidence: Path = args.evidence
        self._ledger: SQLiteRunLedger | None = None

    def _leftover_resources(self) -> tuple[list[str], list[str]]:
        links = {
            item["ifname"]
            for item in json.loads(run_host_command("ip", "-j", "link"))
        }
        bridges = set(run_host_command("ovs-vsctl", "list-br").splitlines())
        leftover_bridges = sorted(bridges & {DEFAULT_SWITCH_NAME})
        prefixes = (DEFAULT_SWITCH_NAME, "h1", "h2")
        leftover_links = sorted(
            name
            for name in links
            if any(
                name == node or name.startswith(f"{node}-")
                for node in prefixes
            )
        )
        return leftover_bridges, leftover_links

    def require_clean_host(self) -> None:
        if os.geteuid() != 0:
            raise PermissionError("live Mininet/OVS trials require root")
        bridges, links = self._leftover_resources()
        if bridges or links:
            raise RuntimeError(
                f"scenario resources already in use: bridges={bridges}, links={links}"
            )

    def verify_clean_after_stop(self) -> dict[str, Any]:
        bridges, links = self._leftover_resources()
        return {
            "clean": not bridges and not links,
            "leftoverBridges": bridges,
            "leftoverInterfaces": links,
        }

    def build_runtime(self) -> ExperimentRuntime:
        document = experiment_document(
            interval_ms=self.args.interval_ms,
            bandwidth_mbps=self.args.bandwidth_mbps,
        )
        source = write_experiment(self.evidence / "experiment.yaml", document)
        yaml.safe_load(source.read_text())
        plan = compile_experiment(source)
        save_deployment_plan(plan, self.evidence / "plan.json")

        substrate = MininetOVSRuntime()
        registries = ProviderRegistries()
        register_builtin_providers(registries, substrate)

        ledger_path = self.evidence / "ledger.sqlite3"
        prepare_reused_ledger(ledger_path)
        ledger = SQLiteRunLedger(ledger_path)
        self._ledger = ledger
        return ExperimentRuntime(
            plan,
            substrate,
            registries,
            ledger=ledger,
        )

    @staticmethod
    def _set_port_state(port: str, up: bool) -> None:
        state = "up" if up else "down"
        run_host_command("ip", "link", "set", "dev", port, state)

    def run(self) -> int:
        self.evidence.mkdir(parents=True, exist_ok=True)
        write_json(
            self.evidence / "trial-config.json",
            {
                "durationMs": self.args.duration_ms,
                "intervalMs": self.args.interval_ms,
                "flaps": self.args.flaps,
                "port": self.args.port,
                "minGapSeconds": self.args.min_gap,
                "recoverySlackSeconds": self.args.recovery_slack,
                "seed": self.args.seed,
            },
        )
        recovery_note = teardown_orphaned_runtime()
        if recovery_note:
            print(f"runtime recovery: {recovery_note}", file=sys.stderr)
        self.require_clean_host()

        runtime = self.build_runtime()
        flaps: list[FlapRecord] = []
        metrics: dict[str, Any] = {}
        stop_reason = "not-started"
        cleanup_check: dict[str, Any] = {"clean": False}
        telemetry_report: dict[str, Any] = {}

        try:
            run_info = runtime.start()
            interval_s = self.args.interval_ms / 1000.0
            # Let TelemetryPipeline collect initial healthy samples before flap 1.
            warmup = max(0.5, min(2.0, 2.0 * interval_s))
            sleep(warmup)

            gaps = plan_flap_gaps(
                flap_count=self.args.flaps,
                interval_ms=self.args.interval_ms,
                min_gap_seconds=self.args.min_gap,
                seed=self.args.seed,
            )
            flaps = inject_flap_train(
                port=self.args.port,
                duration_ms=self.args.duration_ms,
                gaps_seconds=gaps,
                set_port_state=self._set_port_state,
            )
            # Drain one full sampling interval after the last flap recovers.
            sleep(interval_s + 0.25)

            report = runtime.stop()
            telemetry_report = report.telemetry.model_dump(
                mode="json", by_alias=True
            )

            assert self._ledger is not None
            observations = extract_port_observations(
                self._ledger,
                run_info.id,
                target_port=self.args.port,
            )
            metrics = score_flaps(
                flaps,
                observations,
                duration_ms=self.args.duration_ms,
                interval_ms=self.args.interval_ms,
                recovery_slack_seconds=self.args.recovery_slack,
            )
            write_jsonl(
                self.evidence / "flaps.jsonl",
                [
                    {
                        "flapIndex": item.flap_index,
                        "port": item.port,
                        "targetDurationMs": item.target_duration_ms,
                        "onsetUtc": item.onset_utc.isoformat(),
                        "recoveryUtc": item.recovery_utc.isoformat(),
                        "measuredDurationSeconds": item.measured_duration_seconds,
                        "preGapSeconds": item.pre_gap_seconds,
                    }
                    for item in flaps
                ],
            )
            write_jsonl(
                self.evidence / "observations.jsonl",
                [
                    {
                        "eventId": obs.event_id,
                        "agentId": obs.agent_id,
                        "switch": obs.switch,
                        "port": obs.port,
                        "state": obs.state,
                        "observedAt": obs.observed_at.isoformat(),
                    }
                    for obs in observations
                ],
            )
            stop_reason = (
                "completed"
                if metrics.get("totalObservations", 0) > 0
                else "no-observations-recorded"
            )
        except Exception as error:
            stop_reason = f"exception:{type(error).__name__}"
            write_json(
                self.evidence / "failure.json",
                {
                    "type": type(error).__name__,
                    "error": str(error),
                    "traceback": traceback.format_exc(),
                },
            )
        finally:
            try:
                if runtime.state.value in {"starting", "running"}:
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
            and len(flaps) == self.args.flaps
            and bool(metrics.get("totalObservations", 0) > 0)
            and bool(cleanup_check.get("clean"))
        )
        if stop_reason == "completed" and not cleanup_check.get("clean"):
            stop_reason = "cleanup-verification-failed"

        summary = {
            "passed": passed,
            "stopReason": stop_reason,
            "durationMs": self.args.duration_ms,
            "intervalMs": self.args.interval_ms,
            "flaps": self.args.flaps,
            "port": self.args.port,
            "seed": self.args.seed,
            "telemetryReport": telemetry_report,
            "metrics": metrics,
            "cleanup": cleanup_check,
        }
        write_json(self.evidence / "summary.json", summary)
        claim_ownership(self.evidence)
        return 0 if passed else 1


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--duration-ms",
        type=int,
        required=True,
        help="interface flap duration T in milliseconds (paper: 100, 200, 400)",
    )
    parser.add_argument(
        "--interval-ms",
        type=int,
        required=True,
        help="telemetry sampling interval I in ms (paper: 100, 250, 500, 1000, 2000)",
    )
    parser.add_argument(
        "--flaps",
        type=int,
        default=PAPER_FLAPS_PER_CONFIG,
        help="number of interface flaps to inject (paper: 100)",
    )
    parser.add_argument("--port", default=DEFAULT_FLAP_PORT)
    parser.add_argument(
        "--min-gap",
        type=float,
        default=DEFAULT_MIN_GAP_SECONDS,
        help="minimum recovery gap in seconds between consecutive flaps",
    )
    parser.add_argument(
        "--recovery-slack",
        type=float,
        default=DEFAULT_RECOVERY_SLACK_SECONDS,
        help="tail attribution tolerance in seconds around flap recovery",
    )
    parser.add_argument("--bandwidth-mbps", type=float, default=100.0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--evidence",
        type=Path,
        required=True,
        help="output evidence directory for this trial",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        return TelemetryTrial(args).run()
    finally:
        claim_ownership(args.evidence)


if __name__ == "__main__":
    raise SystemExit(main())
