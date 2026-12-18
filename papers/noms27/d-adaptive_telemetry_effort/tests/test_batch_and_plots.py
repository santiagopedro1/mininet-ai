"""Tests for 3x5 batch scheduling, aggregation, CLI spec emission, and plots."""

from __future__ import annotations

import json
import random
from pathlib import Path

from noms27_usecased import main as cli_main
from noms27_usecased.batch import aggregate_summaries, build_schedule
from noms27_usecased.model import (
    PAPER_FLAP_DURATIONS_MS,
    PAPER_SAMPLING_INTERVALS_MS,
    ideal_capture_rate,
    theoretical_latency_bound_seconds,
)
from noms27_usecased.plots import generate_all_plots


def test_schedule_covers_all_15_paper_configurations_with_interleave() -> None:
    seq = build_schedule(
        durations_ms=list(PAPER_FLAP_DURATIONS_MS),
        intervals_ms=list(PAPER_SAMPLING_INTERVALS_MS),
        repeats=1,
        interleave=False,
    )
    inter = build_schedule(
        durations_ms=list(PAPER_FLAP_DURATIONS_MS),
        intervals_ms=list(PAPER_SAMPLING_INTERVALS_MS),
        repeats=1,
        interleave=True,
    )
    assert len(seq) == 15
    assert set(seq) == set(inter)


def test_aggregation_and_paper_plots_write_all_three_figures(
    tmp_path: Path,
) -> None:
    rng = random.Random(27)
    summaries = []
    for dur in PAPER_FLAP_DURATIONS_MS:
        for itv in PAPER_SAMPLING_INTERVALS_MS:
            ideal = ideal_capture_rate(dur, itv)
            bound = theoretical_latency_bound_seconds(dur, itv)
            captured = max(1, round(100 * ideal))
            latencies = [rng.uniform(0.01, bound) for _ in range(captured)]
            summaries.append(
                {
                    "durationMs": dur,
                    "intervalMs": itv,
                    "flaps": 100,
                    "passed": True,
                    "metrics": {
                        "injectedFlaps": 100,
                        "capturedFlaps": captured,
                        "detectionLatenciesSeconds": latencies,
                    },
                }
            )

    cells = aggregate_summaries(summaries)
    assert len(cells) == 15
    assert cells["t100:i250"]["captureRate"] == 0.4
    assert cells["t400:i250"]["captureRate"] == 1.0

    batch_path = tmp_path / "batch-summary.json"
    batch_path.write_text(json.dumps({"runs": len(summaries), "cells": cells}))

    out_dir = tmp_path / "plots"
    written = generate_all_plots(batch_path, out_dir, formats=["pdf", "png"])
    assert {p.stem for p in written} == {
        "telemetry_legend",
        "capture_rate",
        "detection_latency",
    }
    assert len(written) == 6
    for path in written:
        assert path.exists() and path.stat().st_size > 500


def test_cli_spec_subcommand_writes_requested_file(tmp_path: Path) -> None:
    out = tmp_path / "telemetry-500ms.yaml"
    rc = cli_main(["spec", "--interval-ms", "500", "--output", str(out)])
    assert rc == 0
    assert out.exists()
