"""Tests for batch sweep scheduling, aggregation, and paper plot generation."""

from __future__ import annotations

import json
from pathlib import Path

from noms27_usecasea import main as cli_main
from noms27_usecasea.batch import aggregate_summaries, build_schedule
from noms27_usecasea.plots import generate_all_plots


def test_schedule_supports_single_concurrent_and_interleaved_orders() -> None:
    seq = build_schedule(
        sweep="both",
        architectures=["distributed", "hierarchical"],
        sizes=[5, 25],
        concurrent_size=100,
        fault_counts=[2, 4],
        trials=3,
        interleave=False,
    )
    inter = build_schedule(
        sweep="both",
        architectures=["distributed", "hierarchical"],
        sizes=[5, 25],
        concurrent_size=100,
        fault_counts=[2, 4],
        trials=3,
        interleave=True,
    )
    assert len(seq) == (2 * 2 * 3) + (2 * 2 * 3)
    assert set(seq) == set(inter)


def test_aggregation_and_paper_plots_write_all_six_figures(
    tmp_path: Path,
) -> None:
    summaries = []
    for arch, base_mt, in_tok, out_tok in (
        ("distributed", 12.0, 1400, 460),
        ("hierarchical", 13.5, 1180, 490),
    ):
        for size in (5, 25, 50, 100, 200):
            for trial in (1, 2):
                summaries.append(
                    {
                        "sweep": "single",
                        "architecture": arch,
                        "switches": size,
                        "faults": 1,
                        "trial": trial,
                        "passed": True,
                        "mitigationTimeSeconds": base_mt + 0.2 * trial,
                        "tokens": {
                            "available": True,
                            "inputTokens": in_tok + size,
                            "outputTokens": out_tok + 5 * trial,
                            "totalTokens": in_tok + size + out_tok + 5 * trial,
                        },
                    }
                )
        for faults in (2, 4, 6):
            for trial in (1, 2):
                slope = 6.5 if arch == "distributed" else 8.4
                out_mult = faults if arch == "distributed" else int(1.4 * faults)
                summaries.append(
                    {
                        "sweep": "concurrent",
                        "architecture": arch,
                        "switches": 100,
                        "faults": faults,
                        "trial": trial,
                        "passed": True,
                        "mitigationTimeSeconds": 5.0 + slope * faults + 0.3 * trial,
                        "tokens": {
                            "available": True,
                            "inputTokens": in_tok * faults,
                            "outputTokens": out_tok * out_mult,
                            "totalTokens": in_tok * faults + out_tok * out_mult,
                        },
                    }
                )

    cells = aggregate_summaries(summaries)
    assert cells["single"]["distributed:n200"]["passed"] == 2
    assert cells["concurrent"]["hierarchical:f6"]["passed"] == 2

    batch_path = tmp_path / "batch-summary.json"
    batch_path.write_text(json.dumps({"trials": len(summaries), "cells": cells}))

    out_dir = tmp_path / "plots"
    written = generate_all_plots(
        batch_path,
        out_dir,
        formats=["pdf", "png"],
        concurrent_points=[2, 4, 6],
    )
    expected_stems = {
        "mitigation_time_legend",
        "tokens_legend",
        "single_mitigation_time",
        "single_tokens",
        "multi_mitigation_time",
        "multi_tokens",
    }
    assert {p.stem for p in written} == expected_stems
    assert len(written) == 12
    for path in written:
        assert path.exists() and path.stat().st_size > 500


def test_cli_spec_subcommand_writes_requested_file(tmp_path: Path) -> None:
    out = tmp_path / "hier-n25.yaml"
    rc = cli_main(
        [
            "spec",
            "--architecture",
            "hierarchical",
            "--switches",
            "25",
            "--output",
            str(out),
        ]
    )
    assert rc == 0
    assert out.exists()
