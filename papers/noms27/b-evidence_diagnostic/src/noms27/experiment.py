"""Case routing and aggregation, independent of the transport."""

import math
import statistics
import time

from noms27.data import LABELS


def run_case(case: int, snapshot: dict, s1, s2, threshold: float | None = None) -> dict:
    if case not in (1, 2, 3, 4, 5, 6):
        raise ValueError("case must be 1, 2, 3, 4, 5 or 6")
    if case in (4, 6) and (threshold is None or not 0 <= threshold <= 1):
        raise ValueError(f"Case {case} requires a threshold in [0, 1]")
    calls = []
    row = {"case": case, "calls": calls, "prediction": None, "error": None}
    start = time.perf_counter()
    try:
        if case == 1:
            answer = s2.call("diagnose", snapshot, None, calls)
        elif case in (5, 6):
            answer = s1.call("diagnose", snapshot, None, calls)
            if case == 6 and answer["confidence"] < threshold:
                row["s1_diagnosis"] = answer
                # Same independent S2 prompt used when calibrating paired baselines.
                answer = s2.call("diagnose", snapshot, None, calls)
        else:
            detection = s1.call("detect", snapshot, None, calls)
            row["detection"] = detection
            if not detection["has_problem"]:
                answer = {"label": "no_error", "confidence": detection["confidence"],
                          "evidence": detection["evidence"]}
                if case == 4 and detection["confidence"] < threshold:
                    answer = s2.call("diagnose", snapshot, {"detection": detection}, calls)
            else:
                model = s2 if case == 3 else s1
                answer = model.call("diagnose", snapshot, {"detection": detection}, calls)
                if case == 4 and answer["confidence"] < threshold:
                    row["s1_diagnosis"] = answer
                    answer = s2.call("diagnose", snapshot,
                                     {"detection": detection, "s1_diagnosis": answer}, calls)
        row["prediction"] = answer["label"]
        row["answer"] = answer
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"
    row["latency_seconds"] = time.perf_counter() - start
    used_tokens = [call["tokens"] for call in row["calls"] if call.get("tokens")]
    if used_tokens:
        row["input_tokens"] = sum(tokens["input"] for tokens in used_tokens)
        row["output_tokens"] = sum(tokens["output"] for tokens in used_tokens)
    row["s2_calls"] = sum(call["role"] == "s2" for call in row["calls"])
    return row


def summarize(rows: list[dict]) -> dict:
    summary = {}
    for case in sorted({row["case"] for row in rows}):
        group = [row for row in rows if row["case"] == case]
        completed = [row for row in group if row["error"] is None]
        times = sorted(row["latency_seconds"] for row in group)

        def token_stats(key: str) -> dict:
            values = sorted(row[key] for row in group if row.get(key) is not None)
            if not values:
                return {"total": 0, "mean": None, "median": None, "p95": None}
            return {"total": sum(values),
                    "mean": statistics.mean(values),
                    "median": statistics.median(values),
                    "p95": values[max(0, math.ceil(.95 * len(values)) - 1)]}

        confusion = {label: {pred: 0 for pred in (*LABELS, "error")} for label in LABELS}
        for row in group:
            confusion[row["truth"]][row["prediction"] or "error"] += 1
        correct = sum(row["prediction"] == row["truth"] for row in group)
        summary[str(case)] = {
            "trials": len(group), "completed": len(completed), "errors": len(group) - len(completed),
            "accuracy": correct / len(group),
            "accuracy_completed": correct / len(completed) if completed else None,
            "mean_latency_seconds": statistics.mean(times),
            "median_latency_seconds": statistics.median(times),
            "p95_latency_seconds": times[max(0, math.ceil(.95 * len(times)) - 1)],
            "s2_calls": sum(row["s2_calls"] for row in group),
            "s2_trial_percentage": 100 * sum(row["s2_calls"] > 0 for row in group) / len(group),
            "input_tokens": token_stats("input_tokens"),
            "output_tokens": token_stats("output_tokens"),
            "per_label_accuracy": {
                label: (sum(row["prediction"] == label for row in group if row["truth"] == label)
                        / sum(row["truth"] == label for row in group))
                if any(row["truth"] == label for row in group) else None for label in LABELS},
            "confusion_matrix": confusion,
        }
    return summary
