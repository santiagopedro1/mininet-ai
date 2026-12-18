"""Batch sweeps over arms, load points, and trials.

Each trial is a fresh subprocess (a trial that dies cannot corrupt its
siblings). Results aggregate into one batch-summary.json consumed by plots.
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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .flows import parse_skew
from .recovery import teardown_orphaned_runtime
from .runner import _parse_optional_bool, claim_ownership, validate_schedule
from .spec import DEFAULT_OLLAMA_HOST, DEFAULT_OLLAMA_MODEL

# The parent may run as root while the virtualenv belongs to the sudo invoker.
# Propagate this to every child runner so a later `uv sync` does not trip over
# root-owned __pycache__ entries.
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def parse_points(text: str) -> list[int]:
    points = [int(item) for item in text.split(",") if item.strip()]
    if not points or any(point <= 0 for point in points):
        raise ValueError("flow points must be positive, comma-separated integers")
    return points


def trial_order(
    arms: list[str],
    points: list[int],
    trials: int,
    *,
    interleave: bool = False,
    seed_base: int = 1000,
) -> list[tuple[str, int, int]]:
    """Deterministic schedule of ``(arm, point, trial)`` triples.

    The default keeps the historical arm-outermost order. ``interleave`` puts
    the arms of one ``(point, trial)`` next to each other, shuffled per cell
    from ``seed_base`` so no arm systematically follows another and a slow
    host drift lands on all arms instead of one. Both orders contain exactly
    the same trials, so ``--skip-existing`` resume semantics are unchanged.
    """
    if not interleave:
        return [
            (arm, point, trial)
            for arm in arms
            for point in points
            for trial in range(1, trials + 1)
        ]
    schedule: list[tuple[str, int, int]] = []
    for point in points:
        for trial in range(1, trials + 1):
            shuffled = list(arms)
            random.Random(f"{seed_base}:{point}:{trial}").shuffle(shuffled)
            schedule.extend((arm, point, trial) for arm in shuffled)
    return schedule


def trial_timeout_seconds(trial_args: dict[str, Any]) -> float | None:
    """Optional hard cap for one child runner.

    ``--trial-timeout 0`` (the default) means no cap: liveness is reported by
    ``progress.json`` and the batch log, not enforced by a timer. A positive
    value is an explicit operator choice for a host known to wedge.
    """
    explicit = float(trial_args.get("trial_timeout") or 0.0)
    return explicit if explicit > 0 else None


def terminate_process_group(proc: subprocess.Popen, grace: float = 10.0) -> None:
    """Stop a timed-out child and everything it spawned, then reap it."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass


def acquire_root_lock(root: Path) -> Any | None:
    """Hold one non-blocking lock per results root.

    Three concurrent sweeps on the same root was a real failure mode: they
    interleave evidence, fight over the Mininet/OVS state, and make every
    trial fail. Return ``None`` when another process owns the root.
    """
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


def write_progress(
    root: Path,
    *,
    total: int,
    completed: int,
    failures: int,
    status: str,
    arm: str | None = None,
    point: int | None = None,
    trial: int | None = None,
    started_at: str | None = None,
) -> None:
    """Small heartbeat file for ``watch``/monitoring, never a gate."""
    payload = {
        "pid": os.getpid(),
        "startedAt": started_at,
        "updatedAt": datetime.now(UTC).isoformat(),
        "status": status,
        "total": total,
        "completed": completed,
        "failures": failures,
        "current": (
            {"arm": arm, "flows": point, "trial": trial}
            if arm is not None
            else None
        ),
    }
    (root / "batch-progress.json").write_text(
        json.dumps(payload, indent=2) + "\n"
    )


def run_trial(
    evidence_root: Path,
    arm: str,
    point: int,
    trial_index: int,
    trial_args: dict[str, Any],
) -> dict[str, Any]:
    evidence = evidence_root / arm / f"n{point:03d}" / f"trial-{trial_index:02d}"
    command = [
        sys.executable,
        "-m",
        "noms27_usecasec.runner",
        "--arm",
        arm,
        "--flows",
        str(point),
        "--evidence",
        str(evidence),
        "--seed",
        str(trial_args["seed_base"] + point * 100 + trial_index),
        "--k",
        str(trial_args["k"]),
        "--rate-mbps",
        str(trial_args["rate_mbps"]),
        "--stagger",
        str(trial_args["stagger"]),
        "--sample-interval",
        str(trial_args["sample_interval"]),
        "--warmup",
        str(trial_args["warmup"]),
        "--duration",
        str(trial_args["duration"]),
        "--grace",
        str(trial_args.get("grace", 60.0)),
        "--agent-timeout",
        str(trial_args["agent_timeout"]),
        "--agent-budget",
        str(trial_args["agent_budget"]),
        "--ollama-host",
        trial_args["ollama_host"],
        "--model",
        trial_args["model"],
    ]
    if trial_args.get("think") is not None:
        command += ["--think", "true" if trial_args["think"] else "false"]
    if trial_args.get("agent_stagger") is not None:
        command += ["--agent-stagger", str(trial_args["agent_stagger"])]
    if trial_args.get("skew"):
        command += ["--skew", str(trial_args["skew"])]
    timeout = trial_timeout_seconds(trial_args)
    print(
        "run:",
        " ".join(command[:8]),
        "...",
        "timeout=disabled" if timeout is None else f"timeout={timeout:.0f}s",
        flush=True,
    )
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
        summary = {
            "passed": False,
            "stopReason": "trial-timeout",
            "arm": arm,
            "flows": point,
            "measurements": {},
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
    # A child that dies before writing summary.json (for example while
    # stopping a failed runtime) still has to be representable in the batch.
    # Keep the cell identity here and persist the fallback so the failure is
    # auditable and a later resume does not treat it as missing.
    summary.setdefault("arm", arm)
    summary.setdefault("flows", point)
    summary.setdefault("passed", False)
    summary.setdefault("stopReason", f"exit-{code}")
    summary.setdefault("measurements", {})
    summary["trial"] = trial_index
    summary["exitCode"] = code
    if not summary_path.exists():
        evidence.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(summary, indent=2, default=str) + "\n"
        )
    return summary


def aggregate(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    cells: dict[str, dict[str, Any]] = {}
    for summary in summaries:
        # Never let one malformed/crashed child hide every completed cell.
        key = f"{summary.get('arm', 'unknown')}:{summary.get('flows', '?')}"
        cell = cells.setdefault(key, {"aggregate": [], "perFlow": [],
                                      "peak": [], "decisions": [],
                                      "agentSeconds": [], "agentTokens": [],
                                      "admissionOverBudget": 0,
                                      "passed": 0, "trials": 0})
        cell["trials"] += 1
        cell["passed"] += bool(summary.get("passed"))
        measurements = summary.get("measurements", {})
        if summary.get("passed"):
            cell["aggregate"].append(measurements.get("aggregateDeliveredPps", 0.0))
            cell["perFlow"].append(measurements.get("meanPerFlowPps", 0.0))
            cell["decisions"].append(summary.get("medianDecisionSeconds") or 0.0)
        agent = summary.get("agent")
        if isinstance(agent, dict):
            if isinstance(agent.get("medianAgentTotalSeconds"), (int, float)):
                cell["agentSeconds"].append(agent["medianAgentTotalSeconds"])
            tokens = agent.get("tokens")
            if isinstance(tokens, dict) and isinstance(
                tokens.get("totalTokens"), int
            ):
                cell["agentTokens"].append(tokens["totalTokens"])
            cell["admissionOverBudget"] += bool(agent.get("admissionOverBudget"))
    for cell in cells.values():
        for metric in ("aggregate", "perFlow", "decisions", "agentSeconds",
                       "agentTokens"):
            values = cell[metric]
            cell[f"{metric}Mean"] = statistics.fmean(values) if values else None
            cell[f"{metric}Std"] = (
                statistics.stdev(values) if len(values) > 1 else None
            )
    return cells


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arms", default="shortest-path,ecmp,agentic")
    parser.add_argument("--points", default="1,10,25,50,75,100")
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--rate-mbps", type=float, default=12.0)
    parser.add_argument(
        "--stagger",
        type=float,
        default=6.0,
        help="fixed seconds between new-flow arrivals; must be >= "
        "--sample-interval and should exceed the slowest agent decision",
    )
    parser.add_argument(
        "--agent-stagger",
        type=float,
        default=None,
        help="arrival gap for the agentic arm when it must exceed"
        " --stagger; defaults to --stagger (baseline arms always use"
        " --stagger)",
    )
    parser.add_argument(
        "--skew",
        default="",
        help="destination-pod skew POD:RATIO (e.g. 3:0.7): about RATIO of"
        " receivers land in POD; disabled by default (uniform matrix)",
    )
    parser.add_argument(
        "--sample-interval",
        type=float,
        default=1.0,
        help="telemetry sampling period in seconds (default: 1.0 s)",
    )
    parser.add_argument("--warmup", type=float, default=5.0)
    parser.add_argument("--duration", type=float, default=45.0)
    parser.add_argument(
        "--grace",
        type=float,
        default=60.0,
        help="extra seconds the runner may wait for an iperf report",
    )
    parser.add_argument(
        "--trial-timeout",
        type=float,
        default=0.0,
        help="optional hard cap for one trial in seconds; 0 (default) waits"
        " indefinitely and reports progress instead",
    )
    parser.add_argument("--agent-timeout", type=float, default=120.0)
    parser.add_argument("--agent-budget", type=float, default=20.0)
    parser.add_argument("--ollama-host", default=DEFAULT_OLLAMA_HOST)
    parser.add_argument("--model", default=DEFAULT_OLLAMA_MODEL)
    parser.add_argument("--think", type=_parse_optional_bool, default=None)
    parser.add_argument("--seed-base", type=int, default=1000)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(
            f"results/batch-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        ),
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Reuse trials whose summary.json already passed",
    )
    parser.add_argument(
        "--interleave-arms",
        action="store_true",
        help="run the arms of one (point, trial) adjacently in a deterministic"
        " shuffled order so arm comparisons are drift-free",
    )
    args = parser.parse_args(argv)
    arms = [arm.strip() for arm in args.arms.split(",") if arm.strip()]
    points = parse_points(args.points)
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
    if skew is not None and skew[0] >= args.k:
        parser.error(f"--skew pod {skew[0]} is outside k={args.k} pods")
    trial_args = {key: getattr(args, key) for key in (
        "k", "rate_mbps", "stagger", "sample_interval", "warmup", "duration",
        "grace", "trial_timeout", "seed_base", "agent_timeout",
        "agent_budget", "ollama_host", "model", "think",
        "agent_stagger", "skew"
    )}
    args.root.mkdir(parents=True, exist_ok=True)
    lock = acquire_root_lock(args.root)
    if lock is None:
        print(
            f"error: another sweep already owns {args.root};"
            " wait for it to exit or use a different --root",
            file=sys.stderr,
        )
        return 1
    schedule = trial_order(
        arms,
        points,
        args.trials,
        interleave=args.interleave_arms,
        seed_base=args.seed_base,
    )
    total = len(schedule)
    started_at = datetime.now(UTC).isoformat()
    summaries: list[dict[str, Any]] = []
    failures = 0
    try:
        write_progress(
            args.root,
            total=total,
            completed=0,
            failures=0,
            status="running",
            started_at=started_at,
        )
        for arm, point, index in schedule:
            write_progress(
                args.root,
                total=total,
                completed=len(summaries),
                failures=failures,
                status="running",
                arm=arm,
                point=point,
                trial=index,
                started_at=started_at,
            )
            evidence = (
                args.root / arm / f"n{point:03d}" / f"trial-{index:02d}"
            )
            prior = evidence / "summary.json"
            if (
                args.skip_existing
                and prior.exists()
                and json.loads(prior.read_text()).get("passed")
            ):
                summaries.append(json.loads(prior.read_text()))
                write_progress(
                    args.root,
                    total=total,
                    completed=len(summaries),
                    failures=failures,
                    status="running",
                    started_at=started_at,
                )
                continue
            summary = run_trial(args.root, arm, point, index, trial_args)
            summaries.append(summary)
            failures += not summary["passed"]
            write_batch(args.root, summaries, failures)
            write_progress(
                args.root,
                total=total,
                completed=len(summaries),
                failures=failures,
                status="running",
                started_at=started_at,
            )
        write_batch(args.root, summaries, failures)
        write_progress(
            args.root,
            total=total,
            completed=len(summaries),
            failures=failures,
            status="done",
            started_at=started_at,
        )
    finally:
        # Child trials chown their own evidence; this also covers the batch
        # summary, reused trials, and anything left behind by an interruption.
        claim_ownership(args.root)
        lock.close()
    return 0 if failures == 0 else 1


def write_batch(root: Path, summaries: list[dict[str, Any]], failures: int) -> None:
    payload = {
        "completedAt": datetime.now(UTC).isoformat(),
        "trials": len(summaries),
        "failures": failures,
        "cells": aggregate(summaries),
    }
    (root / "batch-summary.json").write_text(
        json.dumps(payload, indent=2, default=str) + "\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
