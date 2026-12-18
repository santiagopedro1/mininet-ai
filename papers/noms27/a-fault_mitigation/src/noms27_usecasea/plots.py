"""Paper-aligned plot generator for NOMS 2027 Use Case A (Fault Mitigation).

Reads ``batch-summary.json`` (or a results root containing it) and emits the six
figures used in ``sections/04-UseCases.tex`` (``figures/mitigation_eval/``):

- ``single_mitigation_time.{pdf,png}``
- ``multi_mitigation_time.{pdf,png}``
- ``single_tokens.{pdf,png}``
- ``multi_tokens.{pdf,png}``
- ``mitigation_time_legend.{pdf,png}``
- ``tokens_legend.{pdf,png}``
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

DIST_IN_COLOR = "#A8D09B"
DIST_OUT_COLOR = "#608B4E"
HIER_IN_COLOR = "#B4D3E8"
HIER_OUT_COLOR = "#6890B5"

BAR_WIDTH = 0.36


def _mpl() -> tuple[Any, Any, Any]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch
    from matplotlib.ticker import FuncFormatter

    return plt, Patch, FuncFormatter


def _load_batch_summary(source: Path) -> dict[str, Any]:
    target = source / "batch-summary.json" if source.is_dir() else source
    if not target.exists():
        raise FileNotFoundError(f"batch summary not found: {target}")
    data = json.loads(target.read_text())
    if not isinstance(data, dict) or "cells" not in data:
        raise ValueError(f"invalid batch-summary.json structure in {target}")
    return data


def _format_tokens(value: float, *, compact: bool = False) -> str:
    if compact and value >= 1000:
        return f"{value / 1000:.1f}K"
    return f"{round(value):,}"


def _k_formatter(value: float, _pos: int) -> str:
    if value == 0:
        return "0"
    k = value / 1000.0
    return f"{k:g}K" if abs(value) >= 1000 else f"{round(value)}"


def _save_figure(fig: Any, out_dir: Path, stem: str, formats: list[str]) -> list[Path]:
    plt, _patch, _fmt = _mpl()
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for ext in formats:
        dest = out_dir / f"{stem}.{ext}"
        fig.savefig(dest, bbox_inches="tight", dpi=300)
        written.append(dest)
    plt.close(fig)
    return written


def plot_legends(out_dir: Path, formats: list[str]) -> list[Path]:
    plt, Patch, _fmt = _mpl()
    written: list[Path] = []

    fig_mt, ax_mt = plt.subplots(figsize=(6.4, 0.55))
    ax_mt.axis("off")
    handles_mt = [
        Patch(facecolor=DIST_IN_COLOR, edgecolor="black", label="Distributed"),
        Patch(facecolor=HIER_IN_COLOR, edgecolor="black", label="Hierarchical"),
    ]
    ax_mt.legend(
        handles=handles_mt,
        loc="center",
        ncol=2,
        frameon=True,
        edgecolor="black",
        fontsize=14,
        columnspacing=2.5,
    )
    written.extend(
        _save_figure(fig_mt, out_dir, "mitigation_time_legend", formats)
    )

    fig_tk, ax_tk = plt.subplots(figsize=(8.6, 0.55))
    ax_tk.axis("off")
    handles_tk = [
        Patch(facecolor=DIST_IN_COLOR, edgecolor="black", label="Dist. (In)"),
        Patch(facecolor=DIST_OUT_COLOR, edgecolor="black", label="Dist. (Out)"),
        Patch(facecolor=HIER_IN_COLOR, edgecolor="black", label="Hier. (In)"),
        Patch(facecolor=HIER_OUT_COLOR, edgecolor="black", label="Hier. (Out)"),
    ]
    ax_tk.legend(
        handles=handles_tk,
        loc="center",
        ncol=4,
        frameon=True,
        edgecolor="black",
        fontsize=13,
        columnspacing=1.6,
    )
    written.extend(_save_figure(fig_tk, out_dir, "tokens_legend", formats))
    return written


def _extract_points(
    cells: dict[str, dict[str, Any]],
    *,
    field: str,
    filter_points: list[int] | None = None,
) -> list[int]:
    discovered = sorted(
        {
            int(cell[field])
            for cell in cells.values()
            if isinstance(cell, dict) and cell.get(field)
        }
    )
    if filter_points is not None:
        filtered = [pt for pt in filter_points if pt in discovered]
        if filtered:
            return filtered
    return discovered


def plot_mitigation_time(
    cells: dict[str, dict[str, Any]],
    *,
    points: list[int],
    key_prefix: str,
    xlabel: str,
    out_dir: Path,
    stem: str,
    formats: list[str],
) -> list[Path]:
    if not points:
        return []
    plt, _patch, _fmt = _mpl()
    fig, ax = plt.subplots(figsize=(5.4, 3.8))
    xs = list(range(len(points)))

    for offset, arch, color in (
        (-BAR_WIDTH / 2, "distributed", DIST_IN_COLOR),
        (BAR_WIDTH / 2, "hierarchical", HIER_IN_COLOR),
    ):
        means = []
        stds = []
        for pt in points:
            cell = cells.get(f"{arch}:{key_prefix}{pt}", {})
            means.append(float(cell.get("mitigationTimeMean") or 0.0))
            stds.append(float(cell.get("mitigationTimeStd") or 0.0))
        positions = [x + offset for x in xs]
        bars = ax.bar(
            positions,
            means,
            width=BAR_WIDTH,
            yerr=stds,
            capsize=4,
            color=color,
            edgecolor="black",
            linewidth=0.8,
            error_kw={"elinewidth": 1.1},
        )
        for bar, mean in zip(bars, means, strict=True):
            if mean <= 0:
                continue
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                bar.get_height() * 0.45,
                f"{mean:.1f}",
                ha="center",
                va="center",
                rotation=90,
                fontsize=14,
                color="black",
            )

    ax.set_xticks(xs)
    ax.set_xticklabels([str(pt) for pt in points], fontsize=14)
    ax.tick_params(axis="y", labelsize=13)
    ax.set_xlabel(xlabel, fontsize=16)
    ax.set_ylabel("Mitigation Time (s)", fontsize=16)
    ax.yaxis.grid(True, linestyle="--", alpha=0.6)
    ax.set_axisbelow(True)
    ymax = ax.get_ylim()[1]
    ax.set_ylim(0, max(ymax * 1.15, 1.0))
    return _save_figure(fig, out_dir, stem, formats)


def plot_tokens(
    cells: dict[str, dict[str, Any]],
    *,
    points: list[int],
    key_prefix: str,
    xlabel: str,
    ylabel: str,
    compact_labels: bool,
    out_dir: Path,
    stem: str,
    formats: list[str],
) -> list[Path]:
    if not points:
        return []
    plt, _patch, FuncFormatter = _mpl()
    fig, ax = plt.subplots(figsize=(5.4, 3.8))
    xs = list(range(len(points)))

    for offset, arch, in_color, out_color in (
        (-BAR_WIDTH / 2, "distributed", DIST_IN_COLOR, DIST_OUT_COLOR),
        (BAR_WIDTH / 2, "hierarchical", HIER_IN_COLOR, HIER_OUT_COLOR),
    ):
        in_means: list[float] = []
        out_means: list[float] = []
        tot_stds: list[float] = []
        for pt in points:
            cell = cells.get(f"{arch}:{key_prefix}{pt}", {})
            in_means.append(float(cell.get("inputTokensMean") or 0.0))
            out_means.append(float(cell.get("outputTokensMean") or 0.0))
            tot_stds.append(float(cell.get("totalTokensStd") or 0.0))
        positions = [x + offset for x in xs]
        in_bars = ax.bar(
            positions,
            in_means,
            width=BAR_WIDTH,
            color=in_color,
            edgecolor="black",
            linewidth=0.8,
        )
        ax.bar(
            positions,
            out_means,
            width=BAR_WIDTH,
            bottom=in_means,
            yerr=tot_stds if any(s > 0 for s in tot_stds) else None,
            capsize=3,
            color=out_color,
            edgecolor="black",
            linewidth=0.8,
            error_kw={"elinewidth": 1.0},
        )
        for bar, in_val, out_val in zip(
            in_bars, in_means, out_means, strict=True
        ):
            cx = bar.get_x() + bar.get_width() / 2
            if in_val > 0:
                ax.text(
                    cx,
                    in_val * 0.48,
                    _format_tokens(in_val, compact=compact_labels),
                    ha="center",
                    va="center",
                    rotation=90,
                    fontsize=12,
                    color="black",
                )
            if out_val > 0:
                ax.text(
                    cx,
                    in_val + out_val * 0.5,
                    _format_tokens(out_val, compact=compact_labels),
                    ha="center",
                    va="center",
                    rotation=90,
                    fontsize=11,
                    color="white",
                )

    ax.set_xticks(xs)
    ax.set_xticklabels([str(pt) for pt in points], fontsize=14)
    ax.yaxis.set_major_formatter(FuncFormatter(_k_formatter))
    ax.tick_params(axis="y", labelsize=13)
    ax.set_xlabel(xlabel, fontsize=16)
    ax.set_ylabel(ylabel, fontsize=16)
    ax.yaxis.grid(True, linestyle="--", alpha=0.6)
    ax.set_axisbelow(True)
    ymax = ax.get_ylim()[1]
    ax.set_ylim(0, max(ymax * 1.15, 100.0))
    return _save_figure(fig, out_dir, stem, formats)


def generate_all_plots(
    source: Path,
    out_dir: Path,
    *,
    formats: list[str] | None = None,
    concurrent_points: list[int] | None = None,
) -> list[Path]:
    resolved_formats = formats or ["pdf", "png"]
    summary = _load_batch_summary(source)
    cells = summary.get("cells", {})
    single_cells = (
        cells.get("single", {}) if isinstance(cells.get("single"), dict) else {}
    )
    concurrent_cells = (
        cells.get("concurrent", {})
        if isinstance(cells.get("concurrent"), dict)
        else {}
    )

    written: list[Path] = []
    written.extend(plot_legends(out_dir, resolved_formats))

    single_points = _extract_points(single_cells, field="switches")
    if single_points:
        written.extend(
            plot_mitigation_time(
                single_cells,
                points=single_points,
                key_prefix="n",
                xlabel="Network Size",
                out_dir=out_dir,
                stem="single_mitigation_time",
                formats=resolved_formats,
            )
        )
        written.extend(
            plot_tokens(
                single_cells,
                points=single_points,
                key_prefix="n",
                xlabel="Network Size",
                ylabel="Token Usage",
                compact_labels=False,
                out_dir=out_dir,
                stem="single_tokens",
                formats=resolved_formats,
            )
        )

    conc_points = _extract_points(
        concurrent_cells,
        field="faults",
        filter_points=concurrent_points,
    )
    if conc_points:
        written.extend(
            plot_mitigation_time(
                concurrent_cells,
                points=conc_points,
                key_prefix="f",
                xlabel="Simultaneous Faults (#)",
                out_dir=out_dir,
                stem="multi_mitigation_time",
                formats=resolved_formats,
            )
        )
        written.extend(
            plot_tokens(
                concurrent_cells,
                points=conc_points,
                key_prefix="f",
                xlabel="Simultaneous Faults (#)",
                ylabel="Token count",
                compact_labels=True,
                out_dir=out_dir,
                stem="multi_tokens",
                formats=resolved_formats,
            )
        )
    return written


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input",
        type=Path,
        help="results directory or batch-summary.json path",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="output directory for figures (default: <input>/plots)",
    )
    parser.add_argument(
        "--formats",
        nargs="+",
        default=["pdf", "png"],
        choices=("pdf", "png", "svg"),
    )
    parser.add_argument(
        "--concurrent-points",
        default="",
        help="optional comma-separated fault counts to plot (e.g. '2,4,6')",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    base_dir = args.input if args.input.is_dir() else args.input.parent
    out_dir = args.output or (base_dir / "plots")
    filter_pts = (
        [int(x.strip()) for x in args.concurrent_points.split(",") if x.strip()]
        if args.concurrent_points
        else None
    )
    written = generate_all_plots(
        args.input,
        out_dir,
        formats=list(args.formats),
        concurrent_points=filter_pts,
    )
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
