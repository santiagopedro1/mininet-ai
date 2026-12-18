"""NOMS 2027 Use Case A: Agentic Fault Mitigation on Mininet-AI."""

from __future__ import annotations

import argparse
from pathlib import Path

from .model import ARCHITECTURES
from .spec import (
    DEFAULT_OLLAMA_HOST,
    DEFAULT_OLLAMA_MODEL,
    experiment_document,
    ollama_model_config,
    write_experiment,
)
from .topology import build_mesh


def _emit_spec(args: argparse.Namespace) -> int:
    mesh = build_mesh(args.switches, link_bandwidth_mbps=args.bandwidth_mbps)
    model = ollama_model_config(
        host=args.ollama_host,
        name=args.model,
    )
    doc = experiment_document(
        mesh,
        args.architecture,
        driver=args.driver,
        model=model,
        portable_entrypoints=args.portable_entrypoints,
    )
    write_experiment(args.output, doc)
    print(args.output)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="noms27-usecasea",
        description="NOMS 2027 Use Case A (Fault Mitigation) experiment suite.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    spec_parser = sub.add_parser(
        "spec",
        help="Emit a mininet-ai/v1alpha5 experiment.yaml for N switches.",
    )
    spec_parser.add_argument(
        "--architecture",
        choices=ARCHITECTURES,
        default="distributed",
    )
    spec_parser.add_argument("--switches", type=int, default=5)
    spec_parser.add_argument("--driver", default="mininet-ovs")
    spec_parser.add_argument("--ollama-host", default=DEFAULT_OLLAMA_HOST)
    spec_parser.add_argument("--model", default=DEFAULT_OLLAMA_MODEL)
    spec_parser.add_argument("--bandwidth-mbps", type=float, default=100.0)
    spec_parser.add_argument(
        "--portable-entrypoints",
        action="store_true",
        help="Use only built-in mininet-ai entrypoints in generated YAML.",
    )
    spec_parser.add_argument(
        "--output",
        type=Path,
        default=Path("experiment.yaml"),
    )

    sub.add_parser(
        "run",
        help="Run a single live Mininet/OVS trial (forwards args to runner).",
        add_help=False,
    )
    sub.add_parser(
        "batch",
        help="Run single/concurrent batch sweeps (forwards args to batch).",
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
