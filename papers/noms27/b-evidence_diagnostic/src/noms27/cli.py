import argparse
import csv
import json
import random
from datetime import datetime, timezone
from pathlib import Path

from noms27.data import LABELS, compact_snapshot, dataset_variants, generate
from noms27.experiment import run_case, summarize
from noms27.models import SystemOneClient, SystemTwoClient


def main() -> None:
    parser = argparse.ArgumentParser(description="Two-model network diagnosis experiment")
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate", help="Create synthetic snapshots and separate labels")
    gen.add_argument("--output", type=Path, default=Path("data"))
    gen.add_argument("--switches", type=int, default=3,
                     help="Number of switches (default 3)")
    gen.add_argument("--variants", type=int,
                     help="Snapshots per fault class including no_error "
                           "(default: max(5, switches))")
    gen.add_argument("--difficulty", choices=("simple", "medium", "challenging", "mixed"), default="simple",
                     help="challenging adds multi-flow, multi-window causal diagnosis; "
                          "mixed alternates simple and challenging per variant")
    gen.add_argument("--topology", choices=("chain", "random"), default="chain",
                     help="random creates a connected graph; requires --difficulty challenging")
    gen.add_argument("--seed", type=int, default=27, help="Random topology and route seed (default 27)")
    gen.add_argument("--link-probability", type=float, default=.12,
                     help="Probability of each extra non-tree link (default 0.12)")
    run = commands.add_parser("run", help="Run cases sequentially against live model servers")
    run.add_argument("--data", type=Path, default=Path("data"))
    run.add_argument("--output", type=Path)
    run.add_argument("--cases", nargs="+", type=int, choices=(1, 2, 3, 4, 5, 6), default=[1, 2, 3])
    run.add_argument("--threshold", type=float, help="Required for Cases 4/6; escalate when confidence < threshold")
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--seed", type=int, default=27)
    run.add_argument("--s1-url", default="http://10.10.10.152:9931/v1")
    run.add_argument("--s1-model", default="h2o-lightning-4b")
    run.add_argument("--s2-url", default="http://10.10.10.152:11434")
    run.add_argument("--s2-model", default="qwen3.5:latest")
    run.add_argument("--s2-backend", choices=("ollama", "agno"), default="ollama",
                     help="Use native Ollama or Agno chat with typed structured outputs")
    run.add_argument("--timeout", type=float, default=180)
    run.add_argument("--max-tokens", type=int, default=4096)
    run.add_argument("--num-ctx", type=int, help="Explicit Ollama context window in tokens")
    run.add_argument("--compact", action="store_true", help="Remove redundant readable fields for both models")
    run.add_argument("--think", action="store_true",
                     help="Allow S2 reasoning before its answer (default: disabled)")
    args = parser.parse_args()
    if args.command == "generate":
        if args.switches < 1:
            parser.error("--switches must be at least 1")
        if args.variants is not None and args.variants < 1:
            parser.error("--variants must be at least 1")
        if args.topology == "random" and args.difficulty != "challenging":
            parser.error("--topology random requires --difficulty challenging")
        if not 0 <= args.link_probability <= 1:
            parser.error("--link-probability must be between 0 and 1")
        generate(args.output, args.switches, args.variants, args.difficulty,
                 args.topology, args.seed, args.link_probability)
        count = (args.variants or dataset_variants(args.switches)) * len(LABELS)
        print(f"Created {count} logs and manifest in {args.output}")
        return
    if any(case in args.cases for case in (4, 6)) and (args.threshold is None or not 0 <= args.threshold <= 1):
        parser.error("Cases 4/6 require --threshold in [0, 1]")
    if args.repeats < 1 or args.timeout <= 0 or args.max_tokens < 1:
        parser.error("repeats, timeout and max-tokens must be positive")
    if args.num_ctx is not None and args.num_ctx <= args.max_tokens:
        parser.error("num-ctx must exceed max-tokens to leave room for the prompt")
    s2_client = SystemTwoClient
    if args.s2_backend == "agno":
        try:
            from noms27.agno_models import AgnoSystemTwoClient
        except ImportError:
            parser.error("Agno S2 requires optional dependencies: uv sync --extra agno")
        s2_client = AgnoSystemTwoClient
    manifest = json.loads((args.data / "manifest.json").read_text())
    samples = [(item, json.loads((args.data / item["file"]).read_text())) for item in manifest]
    if args.compact:
        samples = [(item, compact_snapshot(snapshot)) for item, snapshot in samples]
    if not samples:
        parser.error("Dataset is empty")
    output = args.output or Path("results") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    output.mkdir(parents=True, exist_ok=False)
    (output / "config.json").write_text(json.dumps(vars(args), default=str, indent=2) + "\n")
    # Archive precisely the dataset used, without sending its labels to either model.
    (output / "dataset.json").write_text(json.dumps(samples, indent=2) + "\n")
    s1 = SystemOneClient(args.s1_url, args.s1_model, args.timeout)
    s2 = s2_client(args.s2_url, args.s2_model, args.timeout, args.max_tokens,
                         think=args.think, num_ctx=args.num_ctx)
    jobs = [(repeat, case, item, snapshot) for repeat in range(1, args.repeats + 1)
            for case in dict.fromkeys(args.cases) for item, snapshot in samples]
    random.Random(args.seed).shuffle(jobs)
    rows = []
    with (output / "trials.jsonl").open("w") as handle:
        for index, (repeat, case, item, snapshot) in enumerate(jobs, 1):
            row = run_case(case, snapshot, s1, s2, args.threshold)
            row.update(sample_id=item["id"], truth=item["label"], repeat=repeat)
            row.update(difficulty=item.get("difficulty", "unknown"), mechanism=item.get("mechanism"))
            rows.append(row)
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            emoji = "✅" if row["prediction"] == item["label"] else "❌"
            print(f"[{index}/{len(jobs)}] {emoji} case={case} {item['id']} "
                  f"truth={item['label']} prediction={row['prediction']} "
                  f"seconds={row['latency_seconds']:.3f}" +
                  (f" ERROR: {row['error']}" if row["error"] else ""), flush=True)
    summary = summarize(rows)
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    breakdown = {profile: summarize([row for row in rows if row["difficulty"] == profile])
                 for profile in sorted({row["difficulty"] for row in rows})}
    (output / "summary_by_difficulty.json").write_text(json.dumps(breakdown, indent=2) + "\n")
    fields = ["sample_id", "repeat", "case", "truth", "prediction", "latency_seconds", "s2_calls",
              "input_tokens", "output_tokens", "error"]
    with (output / "trials.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps(summary, indent=2))
    print(f"Results saved to {output}")
