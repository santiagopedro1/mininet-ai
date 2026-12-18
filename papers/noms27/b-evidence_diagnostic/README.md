# Network diagnosis experiment

Compare **S1: h2o-lightning-4b / llama.cpp** against **S2: qwen3.5:latest / Ollama**.
Python 3.14+, managed with `uv`; no runtime dependencies beyond the standard library.
An optional Agno S2 backend adds Agno, Ollama SDK, and their dependencies.

## Plot archived results

```bash
# Defaults to medium-validation-all-cases-4repeats, heldout split:
uv run --extra plots python -m noms27.plots
# Another run/split or output directory:
uv run --extra plots python -m noms27.plots results/medium-validation-all-cases-4repeats \
  --split heldout --output results/figures --formats png svg pdf
# Only a subset of cases (labels then drop the case number):
uv run --extra plots python -m noms27.plots --cases 1 3 5 6
```

Accepts a run root, split directory, or `trials.jsonl`. Writes `latency`, `accuracy`,
`detection_errors`, and `tokens` figures (vector PDF/SVG by default), plus `metrics.json` with denominators and
measurement coverage. Default output is `<split>/plots/`. No model calls are made.

- **Latency:** mean measured end-to-end time, stacked by model and detection/diagnosis
  stage, with residual overhead. Annotations show S2 request counts and the fraction
  of trials using S2.
- **Accuracy:** overall four-class accuracy, binary detection accuracy when a
  detection stage exists, and final diagnosis-call accuracy **conditional on being
  invoked** (last call after fallback, including healthy examples). Stage bars show
  their denominators; missed faults that skip diagnosis still reduce overall accuracy.
  API/parse failures count as incorrect. Direct classifiers have no detection bar.
- **Tokens:** one stacked bar per case splitting mean total tokens into S1 input,
  S2 input, and output, averaged over all trials. In-bar labels give each model's input
  mean; the top label gives the total and output mean. Missing usage is not treated as
  zero; S1 decision heads can report zero generated tokens.
- **Detection errors:** false-positive and false-negative counts before any S2
  correction, annotated with FP / healthy trials and FN / faulty trials. Cases
  without detection are N/A. Failed/invalid detections are reported separately
  rather than assigned a binary prediction; rate denominators include them.

Repeated trials measure runtime/response variation, not independent new scenarios.
Case 4 in this archived run uses the Case 6 threshold and remains exploratory.

## Dataset

`data/logs/` contains deterministic synthetic snapshots: five healthy, five missing
forwarding rules (blackholes), five egress capacity bottlenecks, and five operationally
down egress interfaces by default. These are simulated telemetry, **not Mininet captures**.

Each snapshot includes every switch/interface, ingress/egress rates, offered egress
load, capacity, admin/operational state, actual forwarding rules (including readable
`s1eth1->s1eth2: ... Mbps` strings), topology, and intended traffic paths. Missing
rules have no actual rule entry. Downstream observations reflect lost traffic, so
each faulty snapshot has exactly one root fault, not several independent faults.
Rates are steady-state 10-second averages; Mbps means megabits per second.

Variants change offered load and fault location across a switch chain of
configurable length (`--switches`, 3 by default). By default each switch hosts at
least one fault per fault class: a `--switches` value above 5 also raises the
variant count to cycle every fault location through every load level, giving
`4 × max(5, N)` snapshots for `N` switches. `--variants V` overrides this and
creates `4 × V` snapshots (V per class, including no_error); with `V < N` the
fault location only reaches the first `V` switches.
Labels and expected locations live separately in `data/manifest.json`; only the
snapshot and previous-stage model output are sent to models. Filenames/IDs and
ground truth are not included in model context. IDs are not shuffled in the dataset,
but execution order is shuffled with a reproducible seed.

## Run

Ensure both servers are running and models are loaded. Defaults:

- llama.cpp decision API base URL: `http://10.10.10.152:9931/v1`
- Ollama native base URL: `http://10.10.10.152:11434`

```bash
uv sync
uv run noms27 run --cases 1 2 3 --repeats 3
# Inspect trials.jsonl for S1 diagnosis confidence, then choose a threshold:
uv run noms27 run --cases 4 --threshold 0.75 --repeats 3
# Or compare all cases with a chosen threshold:
uv run noms27 run --cases 1 2 3 4 --threshold 0.75
```

`0.75` is only an example; Case 4 has **no default threshold**. Overrides include
`--s1-url`, `--s1-model`, `--s2-url`, `--s2-model`, `--timeout` (per HTTP call,
180 seconds by default), `--max-tokens` (4096), `--seed`, `--data`, and `--output`.
The output directory must not already exist. URLs must include `/v1` for llama.cpp,
but not `/api` for Ollama. S1 uses **`POST /v1/systemone`**, not chat completions:
H2O-Lightning is a decision-only model. Detection uses a `noul` question and
diagnosis uses a four-option `choice` question. `--s1-model` identifies the model
in experiment records; the loaded llama.cpp model answers the request (no model
selection field is sent). `--max-tokens` applies only to Ollama generation, and
`--think` only to Ollama: it disables reasoning by default to keep latency low
and generation budgets predictable; enable it explicitly if you want S2 to
reason before answering.

### Agno S2 alternative

Keep the native S2 client (default), or select Agno chat against the same Ollama server:

```bash
uv sync --extra agno
uv run --extra agno noms27 run --s2-backend agno --cases 1 3
```

Agno uses Pydantic `output_schema` models and native structured outputs, not
free-form chat followed by manual JSON extraction. Detection returns `has_problem`
and evidence; diagnosis returns a four-class `label` and evidence, without confidence.
Both schemas forbid extra fields and limit evidence to three strings of 240 characters.
Each call starts a fresh agent without conversation history or retries. Existing
S2 URL/model, timeout, token budget, context window and thinking flags still apply.
Trial records capture the actual Ollama SDK request, raw response and token usage;
truncation and invalid structured outputs remain failures. The selected backend is
saved in `config.json`. This option applies to `noms27 run`; the separate confidence
validation command continues to use the native client.

### Generate data

Generate a fresh dataset into a new directory (refuses to overwrite existing logs).
`--switches` sets the chain length; every switch then hosts at least one fault.
`--variants V` pins the number of logs per class (total `4 × V`), e.g. 5 per class:

```bash
uv run noms27 generate --output data-new                    # 3 switches, 20 snapshots
uv run noms27 generate --output data-8 --switches 8         # 8 switches, 32 snapshots
uv run noms27 generate --output data-8x5 --switches 8 --variants 5   # 8 switches, 20 snapshots
uv run noms27 run --data data-new --cases 1 2 3
```

### Challenging faults

The original `simple` profile remains the default for baseline comparisons. To
exercise causal reasoning rather than single-field fault recognition, generate
the `challenging` profile:

```bash
uv run noms27 generate --output data-challenging --difficulty challenging
uv run noms27 run --data data-challenging --cases 1 2 3
# More locations and variants (80 snapshots):
uv run noms27 generate --output data-challenging-20 --difficulty challenging --switches 8 --variants 20
```

It retains the same four classes, balanced counts (20 snapshots by default),
separate ground truth, and exactly one root fault per faulty snapshot. Each log
contains three competing end-to-end flows and three consecutive 10-second windows:

- **Invalid rules:** a missing flow-specific match, a high-priority drop shadowing
  a valid rule, or forwarding to a collector instead of the intended sink. Other
  flows can continue normally.
- **Capacity:** shared-queue contention, aggregate physical-port contention, or
  an individual queue service limit. Loss occurs during the middle load burst;
  a queue can drop traffic while the physical port has spare capacity.
- **Interface down:** a transient intended-path failure in one window, with
  downstream silence and recovery in the other windows. The last window alone
  can look healthy.
- **Healthy distractors in every class:** unused admin-down ports, unused
  low-capacity queues, and low-priority drop rules that never win.

Schema v2 separates static `switches`/rule inventories from `telemetry_windows`.
Each window reports per-flow source/sink rates, selected rules, traffic/drop
counters, per-interface measurements, and shared-queue measurements. The
`readable` forwarding observations retain interface-to-interface Mbps strings.
Both agents receive the same schema semantics, including highest-priority rule
selection and window-local states. Subtype names (`mechanism`) appear only in
the manifest, never in model context. Existing scoring still measures the four
root-cause classes, not localization or subtype identification.

Variants deterministically cycle fault location, load, and three subtypes per
fault class. A small dataset does not cover every location/subtype/load
combination; increase `--variants` for broader coverage. These are still
synthetic steady-state windows, not packet-level or Mininet captures. More
reasoning is required by construction, but actual S1/S2 difficulty must be
measured. Larger inputs also affect latency and context requirements; compare
profiles separately and inspect reported input tokens.

### Medium-difficulty pilot

`--difficulty medium` uses two competing flows and two windows on a small chain.
Every class has the same telemetry layout, harmless unused down ports and losing
drop rules. Faults isolate priority shadowing, shared-queue contention, or a
first-window interface failure followed by recovery. Healthy samples provide the
counterpart with no injected fault. Duplicate `readable` strings are omitted.
This is an intermediate reasoning benchmark, not a guarantee of an S1/S2 gap.

```bash
uv run noms27 generate --output data-medium --difficulty medium --switches 3 --variants 5
# Case 5 is direct four-class S1 classification, with only one request.
uv run noms27 run --data data-medium --cases 1 5 --num-ctx 32768 --max-tokens 8192
uv run noms27 run --data data-medium --cases 1 --think --num-ctx 32768 --max-tokens 8192
```

`--num-ctx` explicitly sets Ollama's context window; by default the server setting
is used. It must exceed `--max-tokens`, and the remaining space must fit the input.
It does not itself detect truncation. Inspect actual input counts and server
settings. `--compact` removes redundant `readable` fields from any dataset for
both models; the archived dataset records the exact transformed input.

Use this small pilot to inspect errors and confidence, not as a held-out result.
Freeze prompts, representation and threshold before evaluating independently
generated scenarios. Chain generation is deterministic: changing `--seed` alone
does not create new chain scenarios, and increasing `--variants` repeats the
existing prefix. Repeated calls measure runtime variation, not new fault coverage.

### Confidence validation and held-out cascade

```bash
uv run python -m noms27.validation --output results/medium-validation-new --scenarios 12 --seed 2718
```

This sequential live experiment creates 48 validation and 48 held-out snapshots
(12 scenario groups per split, each with four class counterparts). Both splits use
3–5-switch chains and disjoint sampled loads excluding the original pilot loads.
They share the medium fault templates: this tests new parameters, not unseen
mechanisms. The four class counterparts within a scenario are correlated.

The protocol is saved before model calls. Validation runs direct S1 (Case 5) and
S2 with thinking off (Case 1), then sweeps S1 confidence thresholds. Selection
maximizes validation accuracy, breaking ties by fewer S2 calls then lower threshold.
The chosen threshold is saved before any held-out request. API failures in the
validation baselines stop calibration rather than being treated as confidence errors.

Held-out evaluation runs both baselines and a **live Case 6 cascade**: direct S1
classification, followed by independent S2 classification when confidence is
strictly below the frozen threshold, including an uncertain `no_error` answer.
S2 receives the original snapshot with no S1 context, matching the calibration
baseline prompt. API failures are recorded as errors, not escalated.

Outputs include `protocol.json`, both datasets, full trial archives, `threshold.json`
(validation sweep and confidence statistics), `analysis.json`, and `REPORT.md`.
Confidence diagnostics include correct/incorrect confidence ranges and medians,
the individual mistakes, and error-ranking AUC (1 means every mistake has lower
confidence than every correct answer; 0.5 means chance ranking). This measures
ranking, not probability calibration. Validation cascade latency is an estimate
from paired baseline call sums; held-out cascade latency is measured directly.
Do not retune the threshold against the held-out results.

### Mixed difficulty (simple/challenging)

A single dataset can contain both profiles with `--difficulty mixed`. Samples
alternate deterministically: one `simple` sample, then one `challenging`
sample, over the whole run so the dataset is always exactly 50/50. The
manifest lists the profile of each sample in a `difficulty` field, letting you
compare S1/S2 accuracy between profiles from one `run`:

```bash
uv run noms27 generate --output data-mixed --difficulty mixed
uv run noms27 run --data data-mixed --cases 1 2 3
```

This mode currently requires the `chain` topology; `--topology random` needs
pure `--difficulty challenging`.

### Random 20-switch topology

```bash
uv run noms27 generate --output data-random20 \
  --difficulty challenging --topology random --switches 20 \
  --seed 27 --link-probability 0.12
uv run noms27 run --data data-random20 --cases 1 2 3
```

This creates **80 snapshots** (20 per class) on the same seeded, connected
20-switch interconnection graph. A random spanning tree guarantees connectivity;
each remaining possible link is added with `--link-probability`. `0` gives a tree;
`1` gives a complete graph. Change `--seed` to generate a different graph.

Each variant configures a loop-free route through its selected fault location.
All three flows share that route to retain queue/port contention. Source/sink
attachments and configured routes can change between variants; the inter-switch
graph stays fixed. Routes need not be shortest paths, and failures do not trigger
automatic rerouting. All switches and physical link endpoints are present in the
telemetry, including zero-traffic switches and unused links. Physical links use
`port<->port` notation; forwarding intent remains directed `ingress->egress`.
This mode currently requires `--difficulty challenging`.

Add `--variants 5` for only **20 snapshots total**, but that limits fault-location
coverage to five of the 20 switches. The default covers every switch per fault
class. Use a new output directory: existing logs are never overwritten.

## Cases and confidence

| Case | Routing |
|---|---|
| 1 | S2 detects and classifies in **one** call. |
| 2 | S1 detects; if positive, a **second S1 call** diagnoses. |
| 3 | S1 detects; if positive, S2 diagnoses using the snapshot and detection. |
| 4 | Same as 2; S2 handles uncertain negative detections or diagnoses below the threshold. |
| 5 | S1 classifies directly in **one** four-option call. |
| 6 | Direct S1 classification; independent S2 fallback if confidence is below the threshold. |

Cases 2–3 stop on an S1 negative decision, returning `no_error`, regardless of
detection confidence. Case 4 now escalates negative detections when detection
confidence is below the threshold, as well as uncertain positive diagnoses. It
does not escalate failed API calls. Equality with the threshold does not escalate.
An S2 fallback receives the original snapshot and available S1 outputs; its
diagnosis replaces S1's answer. Historical Case 4 runs used the old negative-stop
policy and should not be pooled with new runs. Detection
and diagnosis use separate requests without hidden conversation state.

S1 detection returns a probability `p` of a fault: `p >= 0.5` means positive, and
confidence in the selected decision is `max(p, 1-p)`. S1 diagnosis uses the API's
`confidence` directly (the normalized maximum, not the winning option's raw
probability); the complete `probabilities` map is preserved in raw responses.
S1 cannot generate written explanations, so its `evidence` is an empty list;
S2 receives the original telemetry plus S1 decisions/confidence, not invented evidence.
See the [official native llama.cpp API examples](https://huggingface.co/h2oai/h2o-lightning-4b-gguf#request).

Confidence is only an S1 output, using native decision-head confidence; S2 returns
only its decision and evidence. S1 confidence is not validated on this network dataset. Pick the threshold
on separate validation data for a defensible evaluation; choosing it from these
same 20 snapshots makes subsequent accuracy exploratory, not held-out performance.
The default small, simple synthetic dataset is a smoke test, not a robustness benchmark;
the challenging profile is also not a validated robustness benchmark.

## Results and metrics

Each run creates a timestamped directory under `results/` containing:

- `config.json`, `dataset.json`: settings and the exact input/ground-truth archive.
- `trials.jsonl`: all requests, raw responses (including backend timings/token usage
  if provided), parsed S1 confidence and evidence, per-stage input/output token counts,
  stage latency, errors and final decisions.
- `trials.csv`: compact per-trial results for analysis, including input/output token totals.
- `summary.json`: per-case accuracy, per-class accuracy, confusion matrix,
  mean/median/p95 latency, per-trial totals, means and p95 for input/output tokens
   (where backends report usage), failures, and total S2 calls (including failed attempts).
- `summary_by_difficulty.json`: the same metrics grouped by difficulty. Summaries
  also report the percentage of trials invoking S2, including failed attempts.

Token counts use each backend's reported usage: Ollama `prompt_eval_count` (all prompt
tokens) and `eval_count` (generated tokens); llama.cpp `/v1/systemone` `usage.input_tokens`
and `usage.output_tokens` (the decision head adds no generated text, so output_tokens is 0).
Backends that omit usage are counted as `None` per trial and excluded from per-trial
token statistics, but the case total simply sums what is available.

Accuracy is exact root-cause **class** match, including healthy classification;
fault localization is not scored. Failed trials count as incorrect in `accuracy`;
`accuracy_completed` excludes them. False negatives from detection remain incorrect
diagnoses. End-to-end latency is wall-clock time from routing start through the
final answer or failure, including all HTTP calls, parsing, and validation, but
excluding dataset loading/output writes. Aggregate latency includes failed trials.

Requests are sequential and trial order is seeded/shuffled. Ollama temperature is zero;
S1 uses the decision model's server-side calibration/temperature metadata,
but backend outputs need not be deterministic. S2 thinking is disabled by default
and only enabled with `--think` (affects latency and token usage); keep it fixed
across comparisons. No retries, warmup, or cache control is applied, but backend
outputs need not be deterministic. Cold loads, prefix caching, and contentious
shared hosts affect latency; control these externally and keep server settings
fixed across comparisons. Increase the token budget/timeout if reasoning consumes
the budget. Malformed/truncated responses are recorded as errors, never silently
repaired or counted as healthy.
Ollama output is constrained to a stage-specific JSON Schema with only the decision
and up to three short evidence strings, rather than unconstrained JSON
that can copy the telemetry. A `done_reason: length` response is explicitly recorded
as a token-limit failure, even if its content parses; raw responses and token usage
are preserved. Increase `--max-tokens` if this persists, especially with `--think`.
These constraints reduce output bloat but cannot guarantee successful generation.

## Tests

```bash
uv run python -m unittest discover -s tests -v
# Include optional Agno backend tests:
uv run --extra agno python -m unittest discover -s tests -v
```

Tests cover dataset balance/traffic conservation/single-fault invariants, all
routing paths and threshold boundaries, schema validation, both API formats (including
the decision-only server rejecting chat completions), and
failure accounting without calling live servers.
Challenging-profile tests also check rule priority, per-flow/link/queue conservation,
transient recovery, sub-capacity queue loss, distractors, and independently
recoverable root-cause classes and locations across multiple chain lengths.
