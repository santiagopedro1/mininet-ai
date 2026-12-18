"""Batch sweep driver for NOMS 2027 Use Case D (Adaptive Telemetry Effort).

Sweeps all ``(duration_ms, interval_ms)`` configurations from
``04-UseCases.tex`` (§Adaptive Telemetry Effort):
- Flap durations ``T in {100, 200, 400}`` ms
- Sampling intervals ``I in {100, 250, 500, 1000, 2000}`` ms
- ``100`` flaps per configuration (default ``--repeats 1``)

Each configuration runs in an isolated subprocess and aggregates into a single
``batch-summary.json`` directly consumed by ``noms27_usecased.plots``.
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
from typing import Any

from .flaps import DEFAULT_MIN_GAP_SECONDS
from .metrics import DEFAULT_RECOVERY_SLACK_SECONDS
from .model import (
    DEFAULT_FLAP_PORT,
    PAPER_FLAP_DURATIONS_MS,
    PAPER_FLAPS_PER_CONFIG,
    PAPER_SAMPLING_INTERVALS_MS,
    ideal_capture_rate,
    theoretical_latency_bound_seconds,
)
from .recovery import teardown_orphaned_runtime
from .runner import claim_ownership

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


@dataclass(frozen=True)
class ScheduledConfig:
    duration_ms: int
    interval_ms: int
    repeat: int

    def evidence_dir(self, root: Path) -> Path:
        return (
            root
            / f"t{self.duration_ms:04d}ms"
            / f"i{self.interval_ms:04d}ms"
            / f"repeat-{self.repeat:02d}"
        )


def parse_positive_ints(text: str, *, label: str) -> list[int]:
    values = [int(item.strip()) for item in text.split(",") if item.strip()]
    if not values or any(v <= 0 for v in values):
        raise ValueError(f"{label} must be positive comma-separated integers")
    return values


def build_schedule(
    *,
    durations_ms: list[int],
    intervals_ms: list[int],
    repeats: int = 1,
    interleave: bool = False,
    seed_base: int = 1000,
) -> list[ScheduledConfig]:
    if repeats < 1:
        raise ValueError(f"repeats must be >= 1, got {repeats!r}")
    schedule: list[ScheduledConfig] = []
    for repeat in range(1, repeats + 1):
        pairs = [
            ScheduledConfig(duration_ms=d, interval_ms=i, repeat=repeat)
            for d in durations_ms
            for i in intervals_ms
        ]
        if interleave:
            random.Random(f"{seed_base}:repeat-{repeat}").shuffle(pairs)
        schedule.extend(pairs)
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


def terminate_process_group(
    proc: subprocess.Popen[Any], grace: float = 10.0
) -> None:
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


def aggregate_summaries(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Pool per-flap outcomes per ``(duration_ms, interval_ms)`` cell."""
    cells: dict[str, dict[str, Any]] = {}
    for summary in summaries:
        duration_ms = int(summary.get("durationMs") or 0)
        interval_ms = int(summary.get("intervalMs") or 0)
        if duration_ms <= 0 or interval_ms <= 0:
            continue
        key = f"t{duration_ms}:i{interval_ms}"
        cell = cells.setdefault(
            key,
            {
                "durationMs": duration_ms,
                "intervalMs": interval_ms,
                "repeats": 0,
                "passed": 0,
                "injectedFlaps": 0,
                "capturedFlaps": 0,
                "detectionLatenciesSeconds": [],
                "captureRatesByRepeat": [],
                "idealCaptureRate": ideal_capture_rate(duration_ms, interval_ms),
                "theoreticalLatencyBoundSeconds": theoretical_latency_bound_seconds(
                    duration_ms, interval_ms
                ),
            },
        )
        cell["repeats"] += 1
        if not summary.get("passed"):
            continue
        cell["passed"] += 1
        metrics = summary.get("metrics")
        if not isinstance(metrics, dict):
            continue
        injected = int(metrics.get("injectedFlaps") or 0)
        captured = int(metrics.get("capturedFlaps") or 0)
        cell["injectedFlaps"] += injected
        cell["capturedFlaps"] += captured
        if injected > 0:
            cell["captureRatesByRepeat"].append(captured / injected)
        latencies = metrics.get("detectionLatenciesSeconds")
        if isinstance(latencies, list):
            cell["detectionLatenciesSeconds"].extend(
                float(v)
                for v in latencies
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            )

    for cell in cells.values():
        injected = cell["injectedFlaps"]
        captured = cell["capturedFlaps"]
        cell["captureRate"] = (captured / injected) if injected > 0 else None
        lats: list[float] = cell["detectionLatenciesSeconds"]
        cell["detectionLatencyMean"] = statistics.fmean(lats) if lats else None
        cell["detectionLatencyMedian"] = statistics.median(lats) if lats else None
        cell["detectionLatencyStd"] = (
            statistics.stdev(lats) if len(lats) > 1 else (0.0 if lats else None)
        )
        cell["detectionLatencyMax"] = max(lats) if lats else None
    return cells


def run_scheduled_config(
    root: Path,
    item: ScheduledConfig,
    args: argparse.Namespace,
) -> dict[str, Any]:
    evidence = item.evidence_dir(root)
    seed = (
        args.seed_base
        + item.duration_ms * 100
        + item.interval_ms
        + item.repeat
    )
    command = [
        sys.executable,
        "-m",
        "noms27_usecased.runner",
        "--duration-ms",
        str(item.duration_ms),
        "--interval-ms",
        str(item.interval_ms),
        "--flaps",
        str(args.flaps),
        "--port",
        args.port,
        "--min-gap",
        str(args.min_gap),
        "--recovery-slack",
        str(args.recovery_slack),
        "--bandwidth-mbps",
        str(args.bandwidth_mbps),
        "--seed",
        str(seed),
        "--evidence",
        str(evidence),
    ]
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
            "durationMs": item.duration_ms,
            "intervalMs": item.interval_ms,
            "flaps": args.flaps,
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
    summary.setdefault("durationMs", item.duration_ms)
    summary.setdefault("intervalMs", item.interval_ms)
    summary.setdefault("flaps", args.flaps)
    summary.setdefault("passed", False)
    summary.setdefault("stopReason", f"exit-{code}")
    summary["repeat"] = item.repeat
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
        "runs": len(summaries),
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
    current: ScheduledConfig | None = None,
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
                "durationMs": current.duration_ms,
                "intervalMs": current.interval_ms,
                "repeat": current.repeat,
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
        "--durations",
        default=",".join(str(d) for d in PAPER_FLAP_DURATIONS_MS),
        help="comma-separated flap durations T in ms (paper: 100,200,400)",
    )
    parser.add_argument(
        "--intervals",
        default=",".join(str(i) for i in PAPER_SAMPLING_INTERVALS_MS),
        help="comma-separated sampling intervals I in ms (paper: 100,250,500,1000,2000)",
    )
    parser.add_argument("--flaps", type=int, default=PAPER_FLAPS_PER_CONFIG)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--port", default=DEFAULT_FLAP_PORT)
    parser.add_argument("--min-gap", type=float, default=DEFAULT_MIN_GAP_SECONDS)
    parser.add_argument(
        "--recovery-slack",
        type=float,
        default=DEFAULT_RECOVERY_SLACK_SECONDS,
    )
    parser.add_argument("--bandwidth-mbps", type=float, default=100.0)
    parser.add_argument("--seed-base", type=int, default=1000)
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
        durations = parse_positive_ints(args.durations, label="--durations")
        intervals = parse_positive_ints(args.intervals, label="--intervals")
    except ValueError as error:
        parser.error(str(error))

    schedule = build_schedule(
        durations_ms=durations,
        intervals_ms=intervals,
        repeats=args.repeats,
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
                    summaries.append(cached)
                    continue
            summary = run_scheduled_config(args.root, item, args)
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
