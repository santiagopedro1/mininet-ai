"""Frozen validation/held-out experiment: python -m noms27.validation --output PATH."""

import argparse
import json
import math
import random
import statistics
import subprocess
import sys
from pathlib import Path

from noms27.challenging import make_challenging_snapshot
from noms27.data import DEMANDS, LABELS
from noms27.experiment import summarize


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def generate_splits(root: Path, seed: int, scenarios: int) -> None:
    """Disjoint loads, grouped by scenario so class counterparts never cross splits."""
    rng = random.Random(seed)
    loads = [load for load in range(100, 1000, 10) if load not in DEMANDS]
    if not 1 <= scenarios <= len(loads) // 2:
        raise ValueError("scenarios must be between 1 and 42")
    rng.shuffle(loads)
    for split_index, split in enumerate(("validation", "heldout")):
        directory = root / split
        (directory / "logs").mkdir(parents=True, exist_ok=False)
        manifest = []
        for index in range(scenarios):
            demand = loads[split_index * scenarios + index]
            switches = 3 + index % 3
            location = rng.randint(1, switches)
            for label in LABELS:
                snapshot, truth = make_challenging_snapshot(
                    label, index, switches, fault_index=location, medium=True, demand_mbps=demand)
                sample_id = f"sample_{len(manifest) + 1:03d}"
                filename = f"logs/{sample_id}.json"
                write_json(directory / filename, snapshot)
                manifest.append({"id": sample_id, "file": filename, "difficulty": "medium",
                                 "scenario": index, "demand_mbps": demand, "switches": switches,
                                 **truth})
        write_json(directory / "manifest.json", manifest)


def read_trials(directory: Path) -> list[dict]:
    return [json.loads(line) for line in (directory / "trials.jsonl").read_text().splitlines()]


def paired_trials(rows):
    pairs = {}
    for row in rows:
        if row["case"] in (1, 5):
            key = (row["sample_id"], row["repeat"])
            pair = pairs.setdefault(key, {})
            if row["case"] in pair:
                raise ValueError("Duplicate baseline trial")
            pair[row["case"]] = row
    if not pairs or any(set(pair) != {1, 5} for pair in pairs.values()):
        raise ValueError("Need paired S1 and S2 baseline trials")
    if any(row["error"] for pair in pairs.values() for row in pair.values()):
        raise ValueError("Resolve baseline API failures before threshold calibration")
    return [(pair[5], pair[1]) for pair in pairs.values()]


def confidence_diagnostics(rows):
    s1 = [row for row in rows if row["case"] == 5 and not row["error"]]
    good = [row["answer"]["confidence"] for row in s1 if row["prediction"] == row["truth"]]
    bad = [row["answer"]["confidence"] for row in s1 if row["prediction"] != row["truth"]]
    def stats(values):
        return {"count": len(values), "min": min(values), "median": statistics.median(values),
                "max": max(values)} if values else {"count": 0}
    return {"correct": stats(good), "incorrect": stats(bad),
            "error_ranking_auc": (sum((b < g) + .5 * (b == g) for b in bad for g in good)
                                  / (len(bad) * len(good))) if bad and good else None,
            "mistakes": [{"sample_id": row["sample_id"], "truth": row["truth"],
                          "prediction": row["prediction"], "confidence": row["answer"]["confidence"]}
                         for row in s1 if row["prediction"] != row["truth"]]}


def select_threshold(rows):
    pairs = paired_trials(rows)
    candidates = {0.0, 1.0}
    candidates.update(math.nextafter(s1["answer"]["confidence"], math.inf)
                      for s1, _ in pairs if s1["answer"]["confidence"] < 1)
    sweep = []
    for threshold in sorted(candidates):
        routed = []
        for s1, s2 in pairs:
            escalated = s1["answer"]["confidence"] < threshold
            chosen = s2 if escalated else s1
            routed.append({**chosen, "case": 6, "s2_calls": int(escalated),
                           "latency_seconds": s1["latency_seconds"] +
                           (s2["latency_seconds"] if escalated else 0)})
        metrics = summarize(routed)["6"]
        # Paired call sums estimate latency; they are not measured cascade timings.
        sweep.append({"threshold": threshold, "accuracy": metrics["accuracy"],
                      "s2_calls": metrics["s2_calls"],
                      "estimated_mean_latency_seconds": metrics["mean_latency_seconds"]})
    chosen = min(sweep, key=lambda row: (-row["accuracy"], row["s2_calls"], row["threshold"]))
    return {"selection_rule": "maximize validation accuracy, then minimize S2 calls, then threshold",
            "chosen": chosen, "sweep": sweep, "confidence": confidence_diagnostics(rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=2718)
    parser.add_argument("--scenarios", type=int, default=12, help="Per split, each with four class counterparts")
    args = parser.parse_args()
    if not 1 <= args.scenarios <= 42:
        parser.error("scenarios must be between 1 and 42")
    root = args.output
    root.mkdir(parents=True, exist_ok=False)
    write_json(root / "protocol.json", {
        "seed": args.seed, "scenarios_per_split": args.scenarios,
        "samples_per_split": 4 * args.scenarios, "switch_counts": [3, 4, 5],
        "selection": "maximize validation accuracy; tie-break by fewer S2 calls then lower threshold",
        "split": "disjoint sampled loads, excluding pilot loads; class counterparts grouped",
        "scope": "new synthetic parameters within the same medium fault templates, not unseen mechanisms",
        "think": False, "num_ctx": 32768, "max_tokens": 8192,
        "cascade": "direct S1, then independent S2 if S1 confidence < frozen threshold"})
    generate_splits(root / "data", args.seed, args.scenarios)

    def run(split, cases, threshold=None):
        command = [sys.executable, "-m", "noms27", "run", "--data", str(root / "data" / split),
                   "--output", str(root / split), "--cases", *map(str, cases),
                   "--num-ctx", "32768", "--max-tokens", "8192", "--timeout", "300",
                   "--seed", str(args.seed)]
        if threshold is not None:
            command.extend(["--threshold", repr(threshold)])
        subprocess.run(command, check=True)
        return read_trials(root / split)

    validation = run("validation", [1, 5])
    selection = select_threshold(validation)
    # Persist selection before issuing any held-out model requests.
    write_json(root / "threshold.json", selection)
    threshold = selection["chosen"]["threshold"]
    heldout = run("heldout", [1, 5, 6], threshold)
    write_json(root / "analysis.json", {"threshold": threshold,
               "validation": selection, "heldout": summarize(heldout),
               "heldout_confidence": confidence_diagnostics(heldout)})
    lines = ["# Medium-profile validation", "", f"Frozen threshold: `{threshold!r}`.", "",
             "## Held-out measured results", "",
             "| Method | Accuracy | Mean seconds | Median | p95 | S2 trials |",
             "|---|---:|---:|---:|---:|---:|"]
    names = {"1": "S2 (thinking off)", "5": "S1 direct", "6": "Confidence cascade"}
    for case, metrics in summarize(heldout).items():
        lines.append(f"| {names[case]} | {metrics['accuracy']:.1%} | "
                     f"{metrics['mean_latency_seconds']:.3f} | {metrics['median_latency_seconds']:.3f} | "
                     f"{metrics['p95_latency_seconds']:.3f} | {metrics['s2_trial_percentage']:.1f}% |")
    for name, rows in (("Validation", validation), ("Held-out", heldout)):
        diag = confidence_diagnostics(rows)
        lines.extend(["", f"## {name} S1 confidence", "", "```json", json.dumps(diag, indent=2), "```"])
    lines.extend(["", "Threshold chosen only on validation; held-out cascade latency is measured live.",
                  "Samples use disjoint loads and grouped class counterparts, but share synthetic fault templates.",
                  "This measures within-generator generalization, not robustness to unseen real network faults.",
                  "Baselines and cascade are separate shuffled calls; model and cache variability can affect comparisons."])
    (root / "REPORT.md").write_text("\n".join(lines) + "\n")
    print(f"Validation complete: {root / 'REPORT.md'}", flush=True)


if __name__ == "__main__":
    main()
