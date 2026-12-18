"""Paper-aligned plot generator for NOMS 2027 Use Case D.

Reads ``batch-summary.json`` (or a results directory containing it) and emits
the three figures used in ``sections/04-UseCases.tex`` (``figures/eval/``):

- ``telemetry_legend.{pdf,png}``
- ``capture_rate.{pdf,png}`` (measured capture rate + ideal ``min(1, T/I)`` dashed curves)
- ``detection_latency.{pdf,png}`` (per-flap dodged scatter plot of detection latency)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .model import format_duration_ms, ideal_capture_rate

# Matches papers/noms27/figures/eval/telemetry_legend.pdf
DURATION_COLORS: dict[int, str] = {
    100: "#95BFE6",
    200: "#9FD08A",
    400: "#F5A3A3",
}
FALLBACK_PALETTE: tuple[str, ...] = ("#95BFE6", "#9FD08A", "#F5A3A3", "#C5B0D5")


def _mpl() -> tuple[Any, Any, Any]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import FuncFormatter

    return plt, Line2D, FuncFormatter


def _color_for_duration(duration_ms: int, idx: int) -> str:
    return DURATION_COLORS.get(
        duration_ms, FALLBACK_PALETTE[idx % len(FALLBACK_PALETTE)]
    )


def _load_batch_summary(source: Path) -> dict[str, Any]:
    target = source / "batch-summary.json" if source.is_dir() else source
    if not target.exists():
        raise FileNotFoundError(f"batch summary not found: {target}")
    data = json.loads(target.read_text())
    if not isinstance(data, dict) or "cells" not in data:
        raise ValueError(f"invalid batch-summary.json structure in {target}")
    return data


def _save_figure(
    fig: Any, out_dir: Path, stem: str, formats: list[str]
) -> list[Path]:
    plt, _line, _fmt = _mpl()
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for ext in formats:
        dest = out_dir / f"{stem}.{ext}"
        fig.savefig(dest, bbox_inches="tight", dpi=300)
        written.append(dest)
    plt.close(fig)
    return written


def _discover_axes(cells: dict[str, dict[str, Any]]) -> tuple[list[int], list[int]]:
    durations = sorted(
        {
            int(cell["durationMs"])
            for cell in cells.values()
            if isinstance(cell, dict) and cell.get("durationMs")
        }
    )
    intervals = sorted(
        {
            int(cell["intervalMs"])
            for cell in cells.values()
            if isinstance(cell, dict) and cell.get("intervalMs")
        }
    )
    return durations, intervals


def plot_legend(
    durations_ms: list[int],
    out_dir: Path,
    formats: list[str],
) -> list[Path]:
    if not durations_ms:
        return []
    plt, Line2D, _fmt = _mpl()
    fig, ax = plt.subplots(figsize=(8.4, 0.55))
    ax.axis("off")
    handles = [
        Line2D(
            [0],
            [0],
            color=_color_for_duration(dur, idx),
            linewidth=4.0,
            marker="o",
            markersize=8,
            markerfacecolor=_color_for_duration(dur, idx),
            markeredgecolor="black",
            markeredgewidth=1.0,
            label=f"{format_duration_ms(dur)} Flap",
        )
        for idx, dur in enumerate(durations_ms)
    ]
    ax.legend(
        handles=handles,
        loc="center",
        ncol=len(handles),
        frameon=True,
        edgecolor="black",
        fontsize=14,
        columnspacing=2.2,
    )
    return _save_figure(fig, out_dir, "telemetry_legend", formats)


def plot_capture_rate(
    cells: dict[str, dict[str, Any]],
    *,
    durations_ms: list[int],
    intervals_ms: list[int],
    out_dir: Path,
    formats: list[str],
) -> list[Path]:
    if not durations_ms or not intervals_ms:
        return []
    plt, _line, FuncFormatter = _mpl()
    fig, ax = plt.subplots(figsize=(5.6, 3.0))
    xs = list(range(len(intervals_ms)))

    for idx, dur in enumerate(durations_ms):
        color = _color_for_duration(dur, idx)
        ideal_ys = [ideal_capture_rate(dur, itv) * 100.0 for itv in intervals_ms]
        ax.plot(
            xs,
            ideal_ys,
            linestyle="--",
            linewidth=2.2,
            color=color,
            alpha=0.55,
            zorder=2,
        )

        measured_xs: list[int] = []
        measured_ys: list[float] = []
        for x, itv in zip(xs, intervals_ms, strict=True):
            cell = cells.get(f"t{dur}:i{itv}")
            if isinstance(cell, dict) and cell.get("captureRate") is not None:
                measured_xs.append(x)
                measured_ys.append(float(cell["captureRate"]) * 100.0)
        if measured_xs:
            ax.plot(
                measured_xs,
                measured_ys,
                linestyle="-",
                linewidth=3.0,
                color=color,
                marker="o",
                markersize=6.5,
                markerfacecolor=color,
                markeredgecolor="black",
                markeredgewidth=0.9,
                zorder=3,
            )

    ax.set_xticks(xs)
    ax.set_xticklabels(
        [format_duration_ms(itv) for itv in intervals_ms], fontsize=13
    )
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{round(v)}%"))
    ax.tick_params(axis="y", labelsize=13)
    ax.set_ylim(0, 105)
    ax.set_xlabel("Sampling Interval", fontsize=15)
    ax.set_ylabel("Capture Rate", fontsize=15)
    ax.grid(True, linestyle="--", alpha=0.55)
    ax.set_axisbelow(True)
    return _save_figure(fig, out_dir, "capture_rate", formats)


def plot_detection_latency(
    cells: dict[str, dict[str, Any]],
    *,
    durations_ms: list[int],
    intervals_ms: list[int],
    out_dir: Path,
    formats: list[str],
) -> list[Path]:
    if not durations_ms or not intervals_ms:
        return []
    plt, _line, _fmt = _mpl()
    fig, ax = plt.subplots(figsize=(5.6, 3.0))
    xs = list(range(len(intervals_ms)))
    count = len(durations_ms)
    spread = 0.22
    offsets = (
        [0.0]
        if count == 1
        else [
            -spread + (2.0 * spread * idx / (count - 1))
            for idx in range(count)
        ]
    )

    max_lat = 0.0
    for idx, (dur, offset) in enumerate(
        zip(durations_ms, offsets, strict=True)
    ):
        color = _color_for_duration(dur, idx)
        pts_x: list[float] = []
        pts_y: list[float] = []
        for x, itv in zip(xs, intervals_ms, strict=True):
            cell = cells.get(f"t{dur}:i{itv}")
            if not isinstance(cell, dict):
                continue
            latencies = cell.get("detectionLatenciesSeconds")
            if not isinstance(latencies, list):
                continue
            for val in latencies:
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    pts_x.append(x + offset)
                    pts_y.append(float(val))
                    max_lat = max(max_lat, float(val))
        if pts_x:
            ax.scatter(
                pts_x,
                pts_y,
                s=46,
                facecolors="none",
                edgecolors=color,
                linewidths=1.5,
                alpha=0.9,
                zorder=3,
            )

    ax.set_xticks(xs)
    ax.set_xticklabels(
        [format_duration_ms(itv) for itv in intervals_ms], fontsize=13
    )
    ax.tick_params(axis="y", labelsize=13)
    ax.set_xlim(-0.5, len(intervals_ms) - 0.5)
    ax.set_ylim(-0.02, max(0.46, max_lat * 1.12))
    ax.set_xlabel("Sampling Interval", fontsize=15)
    ax.set_ylabel("Detect Time(s)", fontsize=15)
    ax.grid(True, linestyle="--", alpha=0.55)
    ax.set_axisbelow(True)
    return _save_figure(fig, out_dir, "detection_latency", formats)


def generate_all_plots(
    source: Path,
    out_dir: Path,
    *,
    formats: list[str] | None = None,
) -> list[Path]:
    resolved_formats = formats or ["pdf", "png"]
    summary = _load_batch_summary(source)
    cells = summary.get("cells", {})
    if not isinstance(cells, dict):
        return []
    durations_ms, intervals_ms = _discover_axes(cells)
    written: list[Path] = []
    written.extend(plot_legend(durations_ms, out_dir, resolved_formats))
    written.extend(
        plot_capture_rate(
            cells,
            durations_ms=durations_ms,
            intervals_ms=intervals_ms,
            out_dir=out_dir,
            formats=resolved_formats,
        )
    )
    written.extend(
        plot_detection_latency(
            cells,
            durations_ms=durations_ms,
            intervals_ms=intervals_ms,
            out_dir=out_dir,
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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    base_dir = args.input if args.input.is_dir() else args.input.parent
    out_dir = args.output or (base_dir / "plots")
    written = generate_all_plots(args.input, out_dir, formats=list(args.formats))
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
