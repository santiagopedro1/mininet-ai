"""Batch sweep driver for Use Case A (single-fault scale & concurrent faults).

Supports both sweeps described in ``04-UseCases.tex`` (§Fault Mitigation):

1. ``--sweep single``: single link failure across ``N in {5, 25, 50, 100, 200}``
   for ``distributed`` and ``hierarchical`` coordination.
2. ``--sweep concurrent``: ``F in {1..6}`` simultaneous link failures at fixed
   ``N = 100`` for ``distributed`` and ``hierarchical`` coordination.
3. ``--sweep both``: executes both sweeps under one root and writes a unified
   ``batch-summary.json`` directly consumable by ``noms27_usecasea.plots``.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import signal
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from .model import (
    ARCHITECTURES,
    PAPER_CONCURRENT_FAULT_COUNTS,
    PAPER_CONCURRENT_NETWORK_SIZE,
    PAPER_SINGLE_FAULT_SIZES,
    Architecture,
    SweepMode,
)
from .recovery import teardown_orphaned_runtime
from .runner import _parse_optional_bool, claim_ownership
from .spec import DEFAULT_OLLAMA_HOST, DEFAULT_OLLAMA_MODEL

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


@dataclass(frozen=True)
class ScheduledTrial:
    sweep: SweepMode
    architecture: Architecture
    switches: int
    faults: int
    trial: int

    def evidence_dir(self, root: Path) -> Path:
        if self.sweep == "single":
            return (
                root
                / "single"
                / self.architecture
                / f"n{self.switches:03d}"
                / f"trial-{self.trial:02d}"
            )
        return (
            root
            / "concurrent"
            / self.architecture
            / f"f{self.faults:02d}"
            / f"trial-{self.trial:02d}"
        )


def parse_positive_ints(text: str, *, label: str) -> list[int]:
    values = [int(item.strip()) for item in text.split(",") if item.strip()]
    if not values or any(v <= 0 for v in values):
        raise ValueError(f"{label} must be positive comma-separated integers")
    return values


def parse_architectures(text: str) -> list[Architecture]:
    items = [item.strip() for item in text.split(",") if item.strip()]
    if not items:
        raise ValueError("at least one architecture is required")
    invalid = [item for item in items if item not in ARCHITECTURES]
    if invalid:
        raise ValueError(
            f"unknown architecture(s) {invalid}; expected {ARCHITECTURES}"
        )
    return items  # type: ignore[return-value]


LiteralSweep = Literal["single", "concurrent", "both"]


def build_schedule(
    *,
    sweep: LiteralSweep,
    architectures: list[Architecture],
    sizes: list[int],
    concurrent_size: int,
    fault_counts: list[int],
    trials: int,
    interleave: bool = False,
    seed_base: int = 1000,
) -> list[ScheduledTrial]:
    schedule: list[ScheduledTrial] = []
    sweeps: tuple[SweepMode, ...] = (
        ("single", "concurrent") if sweep == "both" else (sweep,)
    )
    for mode in sweeps:
        points = (
            [(size, 1) for size in sizes]
            if mode == "single"
            else [(concurrent_size, f) for f in fault_counts]
        )
        if not interleave:
            for arch in architectures:
                for switches, faults in points:
                    for trial in range(1, trials + 1):
                        schedule.append(
                            ScheduledTrial(
                                sweep=mode,
                                architecture=arch,
                                switches=switches,
                                faults=faults,
                                trial=trial,
                            )
                        )
        else:
            for switches, faults in points:
                for trial in range(1, trials + 1):
                    shuffled = list(architectures)
                    random.Random(
                        f"{seed_base}:{mode}:{switches}:{faults}:{trial}"
                    ).shuffle(shuffled)
                    for arch in shuffled:
                        schedule.append(
                            ScheduledTrial(
                                sweep=mode,
                                architecture=arch,
                                switches=switches,
                                faults=faults,
                                trial=trial,
                            )
                        )
    return schedule


def acquire_root_lock(root: Path) -> Any | None:
    root.mkdir(parents=True, exist_ok=True)
    stream = (root / ".batch.lock").open("a+")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        stream.close()
        return None
    stream.seek(0)
    stream.truncate()
    stream.write(f"pid={os.getpid()}\n")
    stream.flush()
    return stream


def terminate_process_group(proc: subprocess.Popen[Any], grace: float = 10.0) -> None:
    if proc.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def _stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "std": None, "median": None}
    return {
        "mean": statistics.fmean(values),
        "std": statistics.stdev(values) if len(values) > 1 else 0.0,
        "median": statistics.median(values),
    }


def aggregate_summaries(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate trial summaries into single-fault and concurrent-fault cells."""
    grouped: dict[str, dict[str, dict[str, Any]]] = {
        "single": {},
        "concurrent": {},
    }
    for summary in summaries:
        sweep = str(summary.get("sweep") or "single")
        if sweep not in grouped:
            grouped[sweep] = {}
        arch = str(summary.get("architecture") or "unknown")
        switches = int(summary.get("switches") or 0)
        faults = int(summary.get("faults") or 1)
        cell_key = (
            f"{arch}:n{switches}" if sweep == "single" else f"{arch}:f{faults}"
        )
        cell = grouped[sweep].setdefault(
            cell_key,
            {
                "sweep": sweep,
                "architecture": arch,
                "switches": switches,
                "faults": faults,
                "trials": 0,
                "passed": 0,
                "mitigationTimes": [],
                "inputTokens": [],
                "outputTokens": [],
                "totalTokens": [],
            },
        )
        cell["trials"] += 1
        if summary.get("passed"):
            cell["passed"] += 1
            mtime = summary.get("mitigationTimeSeconds")
            if isinstance(mtime, (int, float)) and not isinstance(mtime, bool):
                cell["mitigationTimes"].append(float(mtime))
            tokens = summary.get("tokens")
            if isinstance(tokens, dict) and tokens.get("available"):
                for field, bucket in (
                    ("inputTokens", "inputTokens"),
                    ("outputTokens", "outputTokens"),
                    ("totalTokens", "totalTokens"),
                ):
                    val = tokens.get(field)
                    if isinstance(val, int) and not isinstance(val, bool):
                        cell[bucket].append(float(val))

    for sweep_cells in grouped.values():
        for cell in sweep_cells.values():
            mt = _stats(cell["mitigationTimes"])
            it = _stats(cell["inputTokens"])
            ot = _stats(cell["outputTokens"])
            tt = _stats(cell["totalTokens"])
            cell["mitigationTimeMean"] = mt["mean"]
            cell["mitigationTimeStd"] = mt["std"]
            cell["mitigationTimeMedian"] = mt["median"]
            cell["inputTokensMean"] = it["mean"]
            cell["inputTokensStd"] = it["std"]
            cell["outputTokensMean"] = ot["mean"]
            cell["outputTokensStd"] = ot["std"]
            cell["totalTokensMean"] = tt["mean"]
            cell["totalTokensStd"] = tt["std"]
    return grouped


def run_scheduled_trial(
    root: Path,
    item: ScheduledTrial,
    args: argparse.Namespace,
) -> dict[str, Any]:
    evidence = item.evidence_dir(root)
    seed = (
        args.seed_base
        + item.switches * 100
        + item.faults * 10
        + item.trial
    )
    command = [
        sys.executable,
        "-m",
        "noms27_usecasea.runner",
        "--architecture",
        item.architecture,
        "--switches",
        str(item.switches),
        "--faults",
        str(item.faults),
        "--seed",
        str(seed),
        "--evidence",
        str(evidence),
        "--ollama-host",
        args.ollama_host,
        "--model",
        args.model,
        "--bandwidth-mbps",
        str(args.bandwidth_mbps),
        "--poll-interval",
        str(args.poll_interval),
        "--agent-timeout",
        str(args.agent_timeout),
        "--mitigation-deadline",
        str(args.mitigation_deadline),
    ]
    if args.think is not None:
        command += ["--think", "true" if args.think else "false"]

    timeout = args.trial_timeout if args.trial_timeout > 0 else None
    proc = subprocess.Popen(command, start_new_session=True)
    timed_out = False
    started = time.monotonic()
    if timeout is None:
        code = proc.wait()
    else:
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            terminate_process_group(proc)
            code = (
                proc.returncode
                if proc.returncode is not None
                else -signal.SIGKILL
            )
    elapsed = time.monotonic() - started
    summary_path = evidence / "summary.json"
    if timed_out:
        cleanup = teardown_orphaned_runtime()
        summary: dict[str, Any] = {
            "passed": False,
            "stopReason": "trial-timeout",
            "architecture": item.architecture,
            "switches": item.switches,
            "faults": item.faults,
            "timeoutSeconds": timeout,
            "elapsedSeconds": elapsed,
            "timeoutCleanup": cleanup,
        }
        evidence.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(summary, indent=2, default=str) + "\n"
        )
    elif summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text())
        except (OSError, ValueError):
            summary = {}
    else:
        summary = {}
    if not isinstance(summary, dict):
        summary = {}
    summary.setdefault("architecture", item.architecture)
    summary.setdefault("switches", item.switches)
    summary.setdefault("faults", item.faults)
    summary.setdefault("passed", False)
    summary.setdefault("stopReason", f"exit-{code}")
    summary["sweep"] = item.sweep
    summary["trial"] = item.trial
    summary["exitCode"] = code
    evidence.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2, default=str) + "\n")
    return summary


def write_batch_summary(
    root: Path,
    summaries: list[dict[str, Any]],
    failures: int,
) -> None:
    payload = {
        "completedAt": datetime.now(UTC).isoformat(),
        "trials": len(summaries),
        "failures": failures,
        "cells": aggregate_summaries(summaries),
    }
    (root / "batch-summary.json").write_text(
        json.dumps(payload, indent=2, default=str) + "\n"
    )


def write_progress(
    root: Path,
    *,
    status: str,
    total: int,
    completed: int,
    failures: int,
    started_at: str,
    current: ScheduledTrial | None = None,
) -> None:
    payload = {
        "pid": os.getpid(),
        "startedAt": started_at,
        "updatedAt": datetime.now(UTC).isoformat(),
        "status": status,
        "total": total,
        "completed": completed,
        "failures": failures,
        "current": (
            {
                "sweep": current.sweep,
                "architecture": current.architecture,
                "switches": current.switches,
                "faults": current.faults,
                "trial": current.trial,
            }
            if current is not None
            else None
        ),
    }
    (root / "batch-progress.json").write_text(
        json.dumps(payload, indent=2) + "\n"
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sweep",
        choices=("single", "concurrent", "both"),
        default="both",
        help="paper sweep to execute (default: both)",
    )
    parser.add_argument(
        "--architectures",
        default=",".join(ARCHITECTURES),
        help="comma-separated coordination architectures",
    )
    parser.add_argument(
        "--sizes",
        default=",".join(str(n) for n in PAPER_SINGLE_FAULT_SIZES),
        help="comma-separated switch counts N for single-fault sweep",
    )
    parser.add_argument(
        "--concurrent-size",
        type=int,
        default=PAPER_CONCURRENT_NETWORK_SIZE,
        help="fixed switch count N for concurrent-fault sweep (paper: 100)",
    )
    parser.add_argument(
        "--faults",
        default=",".join(str(f) for f in PAPER_CONCURRENT_FAULT_COUNTS),
        help="comma-separated simultaneous fault counts F for concurrent sweep",
    )
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--seed-base", type=int, default=1000)
    parser.add_argument("--ollama-host", default=DEFAULT_OLLAMA_HOST)
    parser.add_argument("--model", default=DEFAULT_OLLAMA_MODEL)
    parser.add_argument(
        "--think",
        type=_parse_optional_bool,
        default=None,
    )
    parser.add_argument("--bandwidth-mbps", type=float, default=100.0)
    parser.add_argument("--poll-interval", type=float, default=0.2)
    parser.add_argument("--agent-timeout", type=float, default=120.0)
    parser.add_argument("--mitigation-deadline", type=float, default=300.0)
    parser.add_argument("--trial-timeout", type=float, default=0.0)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(
            f"results/batch-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        ),
    )
    parser.add_argument("--skip-existing", action="store_true")
    parser.add_argument("--interleave", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        architectures = parse_architectures(args.architectures)
        sizes = parse_positive_ints(args.sizes, label="--sizes")
        fault_counts = parse_positive_ints(args.faults, label="--faults")
    except ValueError as error:
        parser.error(str(error))

    schedule = build_schedule(
        sweep=args.sweep,
        architectures=architectures,
        sizes=sizes,
        concurrent_size=args.concurrent_size,
        fault_counts=fault_counts,
        trials=args.trials,
        interleave=args.interleave,
        seed_base=args.seed_base,
    )
    args.root.mkdir(parents=True, exist_ok=True)
    lock = acquire_root_lock(args.root)
    if lock is None:
        print(
            f"error: another sweep already owns {args.root}",
            file=sys.stderr,
        )
        return 1

    started_at = datetime.now(UTC).isoformat()
    summaries: list[dict[str, Any]] = []
    failures = 0
    try:
        write_progress(
            args.root,
            status="running",
            total=len(schedule),
            completed=0,
            failures=0,
            started_at=started_at,
        )
        for item in schedule:
            write_progress(
                args.root,
                status="running",
                total=len(schedule),
                completed=len(summaries),
                failures=failures,
                started_at=started_at,
                current=item,
            )
            prior = item.evidence_dir(args.root) / "summary.json"
            if args.skip_existing and prior.exists():
                try:
                    cached = json.loads(prior.read_text())
                except (OSError, ValueError):
                    cached = {}
                if isinstance(cached, dict) and cached.get("passed"):
                    cached["sweep"] = item.sweep
                    summaries.append(cached)
                    continue
            summary = run_scheduled_trial(args.root, item, args)
            summaries.append(summary)
            if not summary.get("passed"):
                failures += 1
            write_batch_summary(args.root, summaries, failures)
        write_batch_summary(args.root, summaries, failures)
        write_progress(
            args.root,
            status="done",
            total=len(schedule),
            completed=len(summaries),
            failures=failures,
            started_at=started_at,
        )
    finally:
        claim_ownership(args.root)
        lock.close()
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
