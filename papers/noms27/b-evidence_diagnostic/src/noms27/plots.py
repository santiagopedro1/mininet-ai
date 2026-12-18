"""Plot archived trials without contacting either model server.

Run with: uv run --extra plots python -m noms27.plots
"""

import argparse
import json
from pathlib import Path


DEFAULT_RESULTS = Path("results/medium-validation-all-cases-4repeats")
CASE_LABELS = {
    1: "S2 direct",
    2: "S1 detect\nS1 diagnose",
    3: "S1 detect\nS2 diagnose",
    4: "Staged cascade",
    5: "S1 direct",
    6: "Direct cascade",
}
COMPONENTS = (
    ("s1", "detect", "S1 detection", "#A9D18E"),
    ("s2", "detect", "S2 detection", "#9DC3E6"),
    ("s1", "diagnose", "S1 diagnosis", "#548235"),
    ("s2", "diagnose", "S2 diagnosis", "#2E75B6"),
)


def load_trials(path: Path) -> list[dict]:
    rows = []
    with path.open() as source:
        for line in source:
            if line.strip():
                rows.append(json.loads(line))
    if not rows:
        raise ValueError(f"No trials in {path}")
    return rows


def aggregate(rows: list[dict]) -> list[dict]:
    """Keep denominators explicit; never infer detection from classification.

    Diagnosis is the last invoked diagnosis call per trial (after any fallback),
    evaluated on all such trials, including healthy examples and failed calls.
    Latency and token components are averaged over ALL trials, not just calls.
    """
    result = []
    for case in sorted({row["case"] for row in rows}):
        group = [row for row in rows if row["case"] == case]
        n = len(group)
        metrics = {
            "case": case, "trials": n,
            "errors": sum(row.get("error") is not None for row in group),
            "accuracy": sum(row.get("prediction") == row["truth"]
                            and row.get("error") is None for row in group) / n,
            "mean_latency_seconds": sum(row["latency_seconds"] for row in group) / n,
            "s2_calls": 0, "s2_trials": 0,
            "detection_correct": 0, "detection_trials": 0,
            "detection_healthy_trials": 0, "detection_faulty_trials": 0,
            "detection_false_positives": 0, "detection_false_negatives": 0,
            "detection_failures": 0,
            "diagnosis_correct": 0, "diagnosis_trials": 0,
            "components": {},
        }
        for role, stage, _, _ in COMPONENTS:
            calls = [call for row in group for call in row["calls"]
                     if (call["role"], call["stage"]) == (role, stage)]
            component = {"calls": len(calls)}
            for key in ("latency_seconds", "input", "output"):
                values = [(call.get("latency_seconds") if key == "latency_seconds"
                           else (call.get("tokens") or {}).get(key)) for call in calls]
                known = [value for value in values if value is not None]
                # A missing component has zero cost; missing measurements do not.
                component[key] = sum(known) / n if len(known) == len(values) else None
                component[f"{key}_reported_calls"] = len(known)
            metrics["components"][f"{role}_{stage}"] = component
        for row in group:
            s2_count = sum(call["role"] == "s2" for call in row["calls"])
            metrics["s2_calls"] += s2_count
            metrics["s2_trials"] += s2_count > 0
            detection = [call for call in row["calls"] if call["stage"] == "detect"]
            diagnosis = [call for call in row["calls"] if call["stage"] == "diagnose"]
            if detection:
                metrics["detection_trials"] += 1
                call = detection[-1]
                parsed = call.get("parsed") or {}
                faulty = row["truth"] != "no_error"
                metrics["detection_faulty_trials" if faulty else "detection_healthy_trials"] += 1
                predicted = parsed.get("has_problem")
                if call.get("error") or not isinstance(predicted, bool):
                    metrics["detection_failures"] += 1
                else:
                    metrics["detection_correct"] += predicted == faulty
                    metrics["detection_false_positives"] += predicted and not faulty
                    metrics["detection_false_negatives"] += not predicted and faulty
            if diagnosis:
                metrics["diagnosis_trials"] += 1
                call = diagnosis[-1]
                parsed = call.get("parsed") or {}
                metrics["diagnosis_correct"] += (
                    not call.get("error") and parsed.get("label") == row["truth"]
                )
        for stage in ("detection", "diagnosis"):
            denominator = metrics[f"{stage}_trials"]
            metrics[f"{stage}_accuracy"] = (
                metrics[f"{stage}_correct"] / denominator if denominator else None
            )
        for kind, population in (("positive", "healthy"), ("negative", "faulty")):
            denominator = metrics[f"detection_{population}_trials"]
            metrics[f"detection_false_{kind}_rate"] = (
                metrics[f"detection_false_{kind}s"] / denominator if denominator else None
            )
        components = metrics["components"].values()
        measured = [component["latency_seconds"] for component in components]
        metrics["mean_overhead_seconds"] = (
            metrics["mean_latency_seconds"] - sum(measured)
            if all(value is not None for value in measured) else None
        )
        result.append(metrics)
    return result


def render(metrics: list[dict], output: Path, formats: list[str],
           numbered: bool = True) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter, MaxNLocator, PercentFormatter

    output.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({
        "font.family": "sans-serif",
        "font.sans-serif": ["Liberation Sans", "Arial", "DejaVu Sans"],
        "font.size": 14, "axes.labelsize": 18, "axes.titlesize": 18,
        "xtick.labelsize": 15, "ytick.labelsize": 16, "legend.fontsize": 13,
        "axes.linewidth": .9, "grid.color": "#BFBFBF",
        "grid.linestyle": "--", "grid.linewidth": .7,
        "svg.fonttype": "none", "pdf.fonttype": 42, "ps.fonttype": 42,
    })

    def figure_size() -> tuple[float, float]:
        width = max(7.5, 1.25 * len(metrics) + 2.5)
        return width, .6 * width

    x = list(range(len(metrics)))
    labels = [f"Case {m['case']}\n{CASE_LABELS.get(m['case'], '')}" if numbered
              else CASE_LABELS.get(m["case"], f"Case {m['case']}") for m in metrics]

    def decorate(ax, ylabel):
        ax.set_xticks(x, labels)
        ax.set_ylabel(ylabel)
        ax.grid(axis="y", alpha=.8)
        ax.set_axisbelow(True)
        ax.tick_params(width=.9, length=4)
        for spine in ax.spines.values():
            spine.set_linewidth(.9)

    def add_legend(ax, **kwargs):
        ax.legend(frameon=True, fancybox=False, framealpha=1.,
                  edgecolor="black", **kwargs)

    def save(fig, name):
        fig.tight_layout(pad=1.)
        for extension in formats:
            fig.savefig(output / f"{name}.{extension}", dpi=200)
        plt.close(fig)

    fig, ax = plt.subplots(figsize=figure_size())
    bottom = [0.] * len(metrics)
    complete = [m["mean_overhead_seconds"] is not None for m in metrics]
    for role, stage, label, color in COMPONENTS:
        values = [m["components"][f"{role}_{stage}"]["latency_seconds"]
                  if ok else 0 for m, ok in zip(metrics, complete)]
        if any(values):
            ax.bar(x, values, bottom=bottom, label=label, color=color,
                   edgecolor="black", linewidth=.5)
            bottom = [a + b for a, b in zip(bottom, values)]
    overhead = [max(0., m["mean_overhead_seconds"]) if ok else m["mean_latency_seconds"]
                for m, ok in zip(metrics, complete)]
    ax.bar(x, overhead, bottom=bottom, color="#D9D9D9",
           label="Overhead / unsplit time", edgecolor="black", linewidth=.5)
    for i, m in enumerate(metrics):
        ax.annotate(f"{m['mean_latency_seconds']:.2f} s\nS2: {m['s2_calls']} calls\n"
                    f"{m['s2_trials'] / m['trials']:.0%} of trials",
                    (i, m["mean_latency_seconds"]), xytext=(0, 5),
                    textcoords="offset points", ha="center", fontsize=10)
    ax.set_ylim(0, max(m["mean_latency_seconds"] for m in metrics) * 1.35 or 1)
    decorate(ax, "Mean End-to-End Latency (s)")
    add_legend(ax, loc="upper right", fontsize=10)
    save(fig, "latency")

    fig, ax = plt.subplots(figsize=figure_size())
    width = .25
    for offset, key, label, color in (
        (-width, "accuracy", "Total", "#548235"),
        (0, "detection_accuracy", "Detection", "#9DC3E6"),
        (width, "diagnosis_accuracy", "Diagnosis", "#C36E6B"),
    ):
        for i, m in enumerate(metrics):
            value = m[key]
            if value is None:
                ax.text(i + offset, .02, "N/A", ha="center", fontsize=9, rotation=90)
                continue
            ax.bar(i + offset, value, width, color=color, edgecolor="black",
                   linewidth=.4, label=label if i == 0 else None)
            denominator = m["trials"] if key == "accuracy" else m[key.replace("accuracy", "trials")]
            ax.text(i + offset, value + .012, f"{value:.1%}\nn={denominator}",
                    ha="center", va="bottom", fontsize=9, rotation=90)
    # Explicit handles also cover metrics absent from the first case.
    from matplotlib.patches import Patch
    add_legend(ax, handles=[Patch(facecolor=c, edgecolor="black", linewidth=.4, label=l)
                            for c, l in (("#548235", "Total"), ("#9DC3E6", "Detection"),
                                         ("#C36E6B", "Diagnosis"))],
               loc="lower center", bbox_to_anchor=(.5, 1.01), ncol=3, fontsize=10)
    ax.set_ylim(0, 1.25)
    ax.set_yticks([0, .2, .4, .6, .8, 1.])
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    decorate(ax, "Accuracy")
    save(fig, "accuracy")

    fig, ax = plt.subplots(figsize=figure_size())
    width = .32
    for offset, kind, population, label, color in (
        (-width / 2, "positive", "healthy", "False positives", "#C36E6B"),
        (width / 2, "negative", "faulty", "False negatives", "#7B9DC4"),
    ):
        for i, m in enumerate(metrics):
            if not m["detection_trials"]:
                continue
            count = m[f"detection_false_{kind}s"]
            denominator = m[f"detection_{population}_trials"]
            rate = m[f"detection_false_{kind}_rate"]
            rate_label = f"{rate:.1%} of {denominator}" if rate is not None else "rate N/A (n=0)"
            ax.bar(i + offset, count, width, color=color, label=label if i == 0 else None,
                   edgecolor="black", linewidth=.4)
            ax.annotate(f"{count}\n{rate_label}", (i + offset, count),
                        xytext=(0, 5), textcoords="offset points", ha="center",
                        va="bottom", fontsize=9, rotation=90)
    for i, m in enumerate(metrics):
        if not m["detection_trials"]:
            ax.text(i, .02, "N/A: no detection step", transform=ax.get_xaxis_transform(),
                    ha="center", fontsize=9, rotation=90)
        elif m["detection_failures"]:
            ax.text(i, .95, f"Failed detections: {m['detection_failures']}",
                    transform=ax.get_xaxis_transform(), ha="center", fontsize=9)
    add_legend(ax, handles=[Patch(facecolor=c, edgecolor="black", linewidth=.4, label=l)
                            for c, l in (("#C36E6B", "False positives"),
                                         ("#7B9DC4", "False negatives"))],
               loc="lower center", bbox_to_anchor=(.5, 1.01), ncol=2, fontsize=10)
    maximum = max(max(m["detection_false_positives"], m["detection_false_negatives"])
                  for m in metrics)
    ax.set_ylim(0, max(maximum * 1.45, 5))
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    decorate(ax, "Detection Errors (Trials)")
    ax.set_xlim(-.6, len(metrics) - .4)
    save(fig, "detection_errors")

    fig, ax = plt.subplots(figsize=figure_size())
    s1_inputs, s2_inputs, output_totals = [], [], []
    incomplete = set()
    for i, m in enumerate(metrics):
        for role, totals in (("s1", s1_inputs), ("s2", s2_inputs)):
            values = [m["components"][f"{role}_{stage}"]["input"]
                      for stage in ("detect", "diagnose")]
            if any(value is None for value in values):
                incomplete.add(i)
            totals.append(sum(value or 0 for value in values))
        values = [m["components"][f"{role}_{stage}"]["output"]
                  for role, stage, _, _ in COMPONENTS]
        if any(value is None for value in values):
            incomplete.add(i)
        output_totals.append(sum(value or 0 for value in values))
    input_totals = [a + b for a, b in zip(s1_inputs, s2_inputs)]
    totals = [a + b for a, b in zip(input_totals, output_totals)]
    ax.bar(x, s1_inputs, .6, color="#A9D18E", label="S1 input tokens",
           edgecolor="black", linewidth=.5)
    ax.bar(x, s2_inputs, .6, bottom=s1_inputs, color="#9DC3E6",
           label="S2 input tokens", edgecolor="black", linewidth=.5)
    ax.bar(x, output_totals, .6, bottom=input_totals, color="#7F7F7F",
           label="Output tokens", edgecolor="black", linewidth=.5)
    for i, (s1, s2) in enumerate(zip(s1_inputs, s2_inputs)):
        if i in incomplete:
            continue
        for value, bottom, prefix in ((s1, 0, "S1"), (s2, s1, "S2")):
            if value:
                ax.text(i, bottom + value / 2, f"{prefix} {value:,.0f}",
                        ha="center", va="center", color="black", fontsize=11)
    for i, total in enumerate(totals):
        label = ("N/A (incomplete)" if i in incomplete else
                 f"{total:,.0f} total\n{output_totals[i]:,.0f} out")
        ax.annotate(label, (i, total), xytext=(0, 7), textcoords="offset points",
                    ha="center", va="bottom", fontsize=10,
                    bbox=dict(boxstyle="round,pad=.25", facecolor="white",
                              edgecolor="#595959", linewidth=.8))
    ax.set_ylim(0, max(totals) * 1.3 or 1)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
    ax.yaxis.set_major_formatter(
        FuncFormatter(lambda value, _: f"{value / 1000:g}K" if value >= 1000 else f"{value:g}"))
    decorate(ax, "Mean Token Usage")
    ax.set_xlabel("Policy")
    add_legend(ax, loc="upper left", fontsize=11)
    save(fig, "tokens")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", nargs="?", type=Path, default=DEFAULT_RESULTS,
                        help="Run root, split directory, or trials.jsonl")
    parser.add_argument("--split", choices=("heldout", "validation"), default="heldout")
    parser.add_argument("--output", type=Path, help="Default: plots/ inside the selected split")
    parser.add_argument("--cases", nargs="+", type=int,
                        help="Only plot these case numbers; labels then omit the case number")
    parser.add_argument("--formats", nargs="+", choices=("png", "svg", "pdf"), default=["pdf", "svg"])
    args = parser.parse_args(argv)
    source = args.results
    if source.is_dir():
        source = (source if (source / "trials.jsonl").exists() else source / args.split) / "trials.jsonl"
    metrics = aggregate(load_trials(source))
    if args.cases:
        selected = set(args.cases)
        unknown = selected - {m["case"] for m in metrics}
        if unknown:
            parser.error(f"no trials for cases: {sorted(unknown)}")
        metrics = [m for m in metrics if m["case"] in selected]
    output = args.output or source.parent / "plots"
    try:
        render(metrics, output, args.formats, numbered=not args.cases)
    except ModuleNotFoundError as error:
        if error.name != "matplotlib":
            raise
        parser.error("matplotlib is required: run uv sync --extra plots")
    (output / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
    print(f"Saved latency, accuracy, detection_errors, tokens and metrics.json to {output}")


if __name__ == "__main__":
    main()
