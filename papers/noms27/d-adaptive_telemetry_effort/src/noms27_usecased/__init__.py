"""NOMS 2027 Use Case D: Adaptive Telemetry Effort on Mininet-AI."""

from __future__ import annotations

import argparse
from pathlib import Path

from .spec import experiment_document, write_experiment


def _emit_spec(args: argparse.Namespace) -> int:
    doc = experiment_document(
        interval_ms=args.interval_ms,
        driver=args.driver,
        bandwidth_mbps=args.bandwidth_mbps,
    )
    write_experiment(args.output, doc)
    print(args.output)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="noms27-usecased",
        description="NOMS 2027 Use Case D (Adaptive Telemetry Effort) suite.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    spec_parser = sub.add_parser(
        "spec",
        help="Emit a mininet-ai/v1alpha5 experiment.yaml for sampling interval I.",
    )
    spec_parser.add_argument("--interval-ms", type=int, default=250)
    spec_parser.add_argument("--driver", default="mininet-ovs")
    spec_parser.add_argument("--bandwidth-mbps", type=float, default=100.0)
    spec_parser.add_argument(
        "--output",
        type=Path,
        default=Path("experiment.yaml"),
    )

    sub.add_parser(
        "run",
        help="Run one live Mininet/OVS interface-flap trial (forwards args).",
        add_help=False,
    )
    sub.add_parser(
        "batch",
        help="Run the 3x5 duration x interval sweep (forwards args).",
        add_help=False,
    )
    sub.add_parser(
        "plots",
        help="Generate paper figures from batch-summary.json (forwards args).",
        add_help=False,
    )

    known, rest = parser.parse_known_args(argv)
    if known.command == "spec":
        if rest:
            spec_parser.error(f"unrecognized arguments: {' '.join(rest)}")
        return _emit_spec(known)
    if known.command == "run":
        from .runner import main as run_main

        return run_main(rest)
    if known.command == "batch":
        from .batch import main as batch_main

        return batch_main(rest)
    if known.command == "plots":
        from .plots import main as plots_main

        return plots_main(rest)
    return 1
