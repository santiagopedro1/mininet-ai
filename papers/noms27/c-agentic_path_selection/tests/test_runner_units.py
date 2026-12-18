"""Offline units for the live runner/batch entrypoints.

Nothing here touches Mininet, OVS, or real Mininet nodes; the runner's traffic
plumbing is guarded against fake nodes that mirror Mininet's API contract.
"""

import json
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest

from mininet_ai.runtime.contracts import ContinuousInvocationRecord
from mininet_ai.sdk import AgentInvocationResult, AgentResponse, InvocationStatus
from mininet_ai.substrates.runtime import ActionResult, ActionStatus

from noms27_usecasec.agents.path_capability import PathInstaller
from noms27_usecasec.batch import (
    acquire_root_lock,
    aggregate,
    parse_points,
    trial_order,
    trial_timeout_seconds,
)
from noms27_usecasec.model import TrafficState
from noms27_usecasec.paths import candidate_paths
from noms27_usecasec.runner import (
    BaselineTrial,
    TelemetryCache,
    TelemetrySnapshot,
    TrialProgress,
    arm_stagger,
    arrival_targets,
    candidate_peak,
    claim_ownership,
    invocation_metrics,
    jain,
    parse_args,
    prepare_reused_ledger,
    reconcile_runtime_report,
    telemetry_informed,
    trial_passed,
    validate_schedule,
)
from noms27_usecasec.telemetry import LinkLoadMeter
from noms27_usecasec.topology import build_fat_tree

SAMPLE_CLIENT_OUTPUT = """------------------------------------------------------------
Client connecting to 10.64.0.5, UDP port 5201
Sending 1470 byte datagrams, IPG target: 940.80 us (kalman adjust)
UDP buffer size  208 KBytes (default)
------------------------------------------------------------
[  3] local 10.64.0.1 port 48000 connected with 10.64.0.5 port 5201
[  3]  0.0-30.0 sec  42.2 MBytes  11.8 Mbits/sec  1.002/    0 (0%)
[  3] Sent 30000 datagrams
[  3] 0.0-30.0 sec  29400 datagrams received, 100 with wrong sequence number
"""


class FakeNode:
    """Stands in for a Mininet Host with the real API contract.

    ``popen`` returns a bare ``subprocess.Popen`` and ``pexec`` returns
    ``(out, err, exitcode)``: mixing those two up is what killed the first
    live smoke trial at k=4.
    """

    def __init__(self, name: str, output: str = "", hang: bool = False) -> None:
        self.name = name
        self.output = output
        self.hang = hang
        self.commands: list[list[str]] = []

    def popen(self, *args, **kwargs):
        self.commands.append(list(args[0]))
        if self.hang:
            script = "import sys, time; sys.stdout.flush(); time.sleep(30)"
        else:
            script = f"import sys; sys.stdout.write({self.output!r})"
        # Mininet's Node.popen defaults its own pipes; the runner leans on that
        # for the client report, so the fake has to apply it too.
        defaults = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        defaults.update(kwargs)
        return subprocess.Popen([sys.executable, "-c", script], **defaults)

    def pexec(self, *args, **kwargs):
        self.commands.append(list(args[0]))
        return "", "", 0


class FakeNetwork:
    def __init__(self, nodes: dict[str, FakeNode] | None = None) -> None:
        self.nodes = dict(nodes or {})

    def get(self, name: str) -> FakeNode:
        return self.nodes.setdefault(name, FakeNode(name, SAMPLE_CLIENT_OUTPUT))


def make_trial(tmp_path, arm: str = "agentic", flows: int = 4, k: int = 4):
    args = parse_args(
        [
            "--arm", arm,
            "--k", str(k),
            "--flows", str(flows),
            "--seed", "1",
            "--evidence", str(tmp_path / "evidence"),
        ]
    )
    trial = BaselineTrial(args)
    trial.end_tick = monotonic() + 5
    trial.network = FakeNetwork()
    return trial


def test_trial_progress_writes_a_readable_phase_file(tmp_path):
    progress = TrialProgress(tmp_path / "progress.json")

    progress.update("admission", force=True, flows=10, admitted=3)
    payload = json.loads((tmp_path / "progress.json").read_text())
    assert payload["phase"] == "admission"
    assert payload["flows"] == 10
    assert payload["admitted"] == 3
    assert payload["updatedAt"]

    progress.update("measurement", force=True, remainingSeconds=12.5)
    payload = json.loads((tmp_path / "progress.json").read_text())
    assert payload["phase"] == "measurement"
    assert payload["remainingSeconds"] == 12.5
    assert "admitted" not in payload  # detail resets on a phase change

    progress.finish(passed=True, stop_reason="measured")
    payload = json.loads((tmp_path / "progress.json").read_text())
    assert payload["phase"] == "done"
    assert payload["passed"] is True


def test_jain_bounds_and_perfect_case():
    assert jain([]) == 0.0
    assert jain([5, 5, 5, 5]) == pytest.approx(1.0)
    assert 0 < jain([10, 1, 1, 1]) < 0.5


def test_parse_points():
    assert parse_points("1,10,25,50,75,100") == [1, 10, 25, 50, 75, 100]
    for bad in ("", "0", "-3,5", "nope"):
        with pytest.raises(ValueError):
            parse_points(bad)


def timeout_args(**overrides):
    values = {
        "stagger": 6.0,
        "sample_interval": 1.0,
        "warmup": 5.0,
        "duration": 45.0,
        "grace": 60.0,
        "agent_budget": 20.0,
        "trial_timeout": 0.0,
    }
    values.update(overrides)
    return values


def test_trial_timeout_is_opt_in():
    assert trial_timeout_seconds(timeout_args()) is None
    assert trial_timeout_seconds(
        timeout_args(trial_timeout=123.0)
    ) == pytest.approx(123.0)


def test_root_lock_rejects_a_second_sweep(tmp_path):
    first = acquire_root_lock(tmp_path)
    assert first is not None
    try:
        assert acquire_root_lock(tmp_path) is None
    finally:
        first.close()

    second = acquire_root_lock(tmp_path)
    assert second is not None
    second.close()


def test_run_trial_times_out_and_writes_a_failure_summary(tmp_path, monkeypatch):
    from noms27_usecasec import batch as batch_module

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.pid = 424242
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired("cmd", timeout)
            return self.returncode

    monkeypatch.setattr(batch_module.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(batch_module.os, "killpg", lambda pid, sig: None)
    monkeypatch.setattr(
        batch_module, "teardown_orphaned_runtime", lambda: "cleaned"
    )

    args = timeout_args(trial_timeout=0.01)
    args.update(
        {
            "k": 4,
            "rate_mbps": 12.0,
            "seed_base": 1000,
            "agent_timeout": 120.0,
            "ollama_host": "http://localhost:11434",
            "model": "nemotron-3:30b",
        }
    )

    summary = batch_module.run_trial(tmp_path, "ecmp", 1, 1, args)

    assert summary["arm"] == "ecmp"
    assert summary["flows"] == 1
    assert summary["passed"] is False
    assert summary["stopReason"] == "trial-timeout"
    assert summary["timeoutCleanup"] == "cleaned"
    assert summary["timeoutSeconds"] == pytest.approx(0.01)
    persisted = json.loads(
        (tmp_path / "ecmp" / "n001" / "trial-01" / "summary.json").read_text()
    )
    assert persisted["stopReason"] == "trial-timeout"


def test_parse_args_capacity_guard():
    with pytest.raises(SystemExit):
        parse_args(
            ["--arm", "ecmp", "--k", "4", "--flows", "9",
             "--seed", "1", "--evidence", "/tmp/x"]
        )  # k=4 hosts 16 -> at most 8 endpoint-disjoint flows


def test_parse_args_accepts_pilot_shape():
    args = parse_args(
        ["--arm", "agentic", "--k", "8", "--flows", "25",
         "--seed", "1", "--evidence", "/tmp/x"]
    )
    assert args.arm == "agentic"
    assert args.flows == 25


def test_aggregate_cells_from_fake_summaries():
    summaries = [
        {
            "arm": "ecmp",
            "flows": 10,
            "passed": True,
            "medianDecisionSeconds": 0.01,
            "measurements": {
                "aggregateDeliveredPps": 9000.0,
                "meanPerFlowPps": 900.0,
            },
        },
        {
            "arm": "ecmp",
            "flows": 10,
            "passed": False,
            "medianDecisionSeconds": None,
            "measurements": {},
        },
    ]
    cells = aggregate(summaries)
    cell = cells["ecmp:10"]
    assert cell["trials"] == 2
    assert cell["passed"] == 1
    assert cell["aggregateMean"] == 9000.0
    assert cell["aggregateStd"] is None


def test_run_trial_persists_a_fallback_summary_when_the_child_dies(
    tmp_path, monkeypatch
):
    from noms27_usecasec import batch

    trial_args = {
        "seed_base": 1000,
        "k": 4,
        "rate_mbps": 12.0,
        "stagger": 6.0,
        "sample_interval": 1.0,
        "warmup": 5.0,
        "duration": 45.0,
        "agent_timeout": 120.0,
        "agent_budget": 20.0,
        "ollama_host": "http://localhost:11434",
        "model": "nemotron-3:30b",
    }

    class FakeProc:
        returncode = 1
        pid = 4242

        def wait(self, timeout=None):
            return 1

    monkeypatch.setattr(batch.subprocess, "Popen", lambda *a, **kw: FakeProc())

    summary = batch.run_trial(tmp_path, "agentic", 1, 1, trial_args)

    assert summary["arm"] == "agentic"
    assert summary["flows"] == 1
    assert summary["passed"] is False
    assert summary["stopReason"] == "exit-1"
    persisted = json.loads(
        (tmp_path / "agentic" / "n001" / "trial-01" / "summary.json").read_text()
    )
    assert persisted["arm"] == "agentic"
    assert persisted["stopReason"] == "exit-1"


def test_aggregate_survives_a_summary_without_cell_identity():
    cells = aggregate([{"passed": False, "measurements": {}}])

    assert "unknown:?" in cells
    assert cells["unknown:?"]["trials"] == 1
    assert cells["unknown:?"]["passed"] == 0


def test_start_flow_stores_popen_objects_not_tuples(tmp_path):
    trial = make_trial(tmp_path)
    flow = trial.flows[0]

    trial.start_flow(flow)

    client, stored_flow, started = trial.clients[flow.flow_id]
    assert isinstance(client, subprocess.Popen)
    assert stored_flow is flow
    assert started <= monotonic()
    assert isinstance(trial.servers[flow.receiver], subprocess.Popen)
    server_cmd = trial.network.nodes[flow.receiver].commands[0]
    assert server_cmd[:2] == ["iperf", "-s"]
    assert trial.network.nodes[flow.sender].commands[0][:2] == ["iperf", "-c"]


def test_collect_parses_reports_and_keeps_raw_evidence(tmp_path):
    trial = make_trial(tmp_path)
    for flow in trial.flows[:2]:
        trial.start_flow(flow)

    measurements = trial.collect()

    assert measurements["parsableFlows"] == 2
    assert measurements["perFlow"]["f1"]["deliveredPackets"] == 29400
    assert measurements["perFlow"]["f1"]["offeredPackets"] == 30000
    assert measurements["aggregateDeliveredPps"] > 0
    raw = tmp_path / "evidence" / "iperf" / "f1.client.out"
    assert raw.read_text() == SAMPLE_CLIENT_OUTPUT
    assert (tmp_path / "evidence" / "iperf" / "f1.server.out").exists()


def test_measurement_phase_restarts_every_flow_in_one_window(tmp_path):
    trial = make_trial(tmp_path, flows=2)
    trial.args.sample_interval = 0.1
    trial.args.duration = 3.0
    trial.network = FakeNetwork()

    trial._start_measurement_phase()

    assert trial._iperf_phase == "measure"
    assert set(trial.clients) == {"f1", "f2"}
    assert trial.end_tick == pytest.approx(trial.measurement_started + 3.0)
    assert (tmp_path / "evidence" / "iperf" / "measure" / "f1.server.out").exists()
    client_command = trial.network.nodes[trial.flows[0].sender].commands[-1]
    assert client_command[client_command.index("-t") + 1] == "3"
    assert client_command[client_command.index("-i") + 1] == "1"

    measurements = trial.collect()

    assert measurements["mode"] == "common-window"
    assert measurements["windowSeconds"] == 3.0
    assert measurements["parsableFlows"] == 2


def test_collect_agent_usage_sums_nested_runtime_metrics(tmp_path):
    trial = make_trial(tmp_path, arm="agentic")

    class Item:
        def __init__(self, data):
            self.category = SimpleNamespace(value="invocation")
            self.type = "agent.invocation.completed"
            self.data = data

    def completed(input_tokens, output_tokens, total_tokens):
        return Item(
            {
                "data": {
                    "runtime": {
                        "metrics": {
                            "inputTokens": input_tokens,
                            "outputTokens": output_tokens,
                            "totalTokens": total_tokens,
                        }
                    }
                }
            }
        )

    class FakeLedger:
        def records(self, run_id):
            assert run_id == "run-1"
            return [
                completed(10, 2, 12),
                completed(5, 1, 6),
                Item({"data": {"response": {}}}),  # lifecycle copy, no metrics
            ]

    trial._runtime = SimpleNamespace(run=SimpleNamespace(id="run-1"))
    trial._ledger = FakeLedger()

    trial._collect_agent_usage()

    assert trial._agent_usage == {
        "inputTokens": 15,
        "outputTokens": 3,
        "totalTokens": 18,
    }


def test_ledger_totals_win_when_they_carry_agentic_usage(tmp_path):
    trial = make_trial(tmp_path, arm="agentic")
    trial._agent_usage = {
        "inputTokens": 9288,
        "outputTokens": 1151,
        "totalTokens": 10439,
    }

    assert trial._agent_tokens() == trial._agent_usage


def test_collect_recreates_a_missing_iperf_directory(tmp_path):
    trial = make_trial(tmp_path)
    trial.start_flow(trial.flows[0])
    shutil.rmtree(tmp_path / "evidence" / "iperf")

    measurements = trial.collect()

    assert measurements["parsableFlows"] == 1
    assert "error" not in measurements


def test_collect_does_not_block_on_clients_that_overrun(tmp_path):
    trial = make_trial(tmp_path)
    trial.args.grace = 0.5
    flow = trial.flows[0]
    trial.network.nodes[flow.sender] = FakeNode(flow.sender, hang=True)
    trial.start_flow(flow)

    started = monotonic()
    measurements = trial.collect()

    assert monotonic() - started < 4.0
    assert measurements["parsableFlows"] == 0
    assert measurements["perFlow"][flow.flow_id]["parsed"] is False


# Captured from results/smoke-002/iperf: iperf 2.2.1 reports delivered counts
# only in the server's Lost/Total column, so scoring needs both sides.
CLIENT_2_2_1 = """------------------------------------------------------------
Client connecting to 10.64.0.9, UDP port 5201
Sending 1470 byte datagrams, IPG target: 0.00 us (kalman adjust)
[  1] 0.0000-50.0000 sec  75.0 MBytes  12.6 Mbits/sec
[  1] Sent 53502 datagrams
[  5] WARNING: did not receive ack of last datagram after 10 tries.
"""

SERVER_2_2_1 = """------------------------------------------------------------
Server listening on UDP port 5201
[ ID] Interval       Transfer     Bandwidth        Jitter   Lost/Total Datagrams
[  1] 0.0000-50.0009 sec  75.0 MBytes  12.6 Mbits/sec   0.006 ms 0/53501 (0%)
"""


def test_collect_scores_a_realistic_iperf_2_2_1_pair(tmp_path):
    trial = make_trial(tmp_path)
    trial.end_tick = monotonic() + 10
    nodes: dict[str, FakeNode] = {}
    for flow in trial.flows:
        nodes[flow.sender] = FakeNode(flow.sender, CLIENT_2_2_1)
        nodes[flow.receiver] = FakeNode(flow.receiver, SERVER_2_2_1)
    trial.network = FakeNetwork(nodes)
    for flow in trial.flows:
        trial.start_flow(flow)

    measurements = trial.collect()

    assert measurements["parsableFlows"] == len(trial.flows)
    report = measurements["perFlow"]["f1"]
    assert report["offeredPackets"] == 53502, "client's own transmitted count"
    assert report["deliveredPackets"] == 53501, "server's received count"
    assert report["deliveredSource"] == "server"
    assert report["offeredSource"] == "client"
    assert 0 <= report["lossFraction"] < 0.001
    assert measurements["jainFairness"] == pytest.approx(1.0)
    assert measurements["aggregateDeliveredPps"] > 0
    assert (tmp_path / "evidence" / "iperf" / "f1.server.out").read_text()
    assert trial_passed(
        "measured",
        {"verified": True},
        measurements,
        4,
        "agentic",
        telemetry_blind=False,
        decisions=[{"telemetrySamplesAtDecision": n} for n in (1, 2, 3, 4)],
    )


def sampled(*counts: int) -> list[dict]:
    return [{"telemetrySamplesAtDecision": count} for count in counts]


def test_trial_passed_gate_requires_live_telemetry_from_agentic_arm():
    numbers = {"parsableFlows": 4}
    clean = {"verified": True}
    assert trial_passed(
        "measured", clean, numbers, 4, "agentic", decisions=sampled(1, 2, 3, 4)
    )
    # A blind meter makes telemetry-driven selection meaningless.
    assert not trial_passed(
        "measured",
        clean,
        numbers,
        4,
        "agentic",
        telemetry_blind=True,
        decisions=sampled(1, 2, 3, 4),
    )
    # Arms that never consult telemetry are not blocked by telemetry problems.
    assert trial_passed("measured", clean, numbers, 4, "shortest-path")
    assert trial_passed(
        "measured", clean, numbers, 4, "ecmp", telemetry_blind=True
    )
    assert not trial_passed("run-error", clean, numbers, 4, "ecmp")
    assert not trial_passed("stop-error", clean, numbers, 4, "ecmp")
    assert not trial_passed("admission-timeout", clean, numbers, 4, "ecmp")
    assert not trial_passed("measured", {"verified": False}, numbers, 4, "ecmp")
    assert not trial_passed(
        "measured", clean, {"parsableFlows": 3}, 4, "shortest-path"
    )


def test_trial_passed_rejects_smoke_003_decision_pattern():
    """Healthy meter, perfect numbers, and not one sampled view: not a result."""
    numbers = {"parsableFlows": 4}
    clean = {"verified": True}
    assert not trial_passed(
        "measured", clean, numbers, 4, "agentic", decisions=sampled(0, 0, 0, 0)
    )
    # Every flow decided before a second sample existed, so no flow ever saw
    # the load an earlier flow created - one sample diffs against itself.
    assert not trial_passed(
        "measured", clean, numbers, 4, "agentic", decisions=sampled(1, 1, 1, 1)
    )
    assert trial_passed(
        "measured", clean, numbers, 4, "agentic", decisions=sampled(1, 2, 2, 3)
    )


def test_telemetry_informed_needs_a_published_view_and_a_real_delta():
    assert telemetry_informed(sampled(1, 2, 3))
    assert not telemetry_informed([])
    assert not telemetry_informed(sampled(0, 2, 3))
    assert not telemetry_informed(sampled(1, 1))
    assert not telemetry_informed([{}])  # missing provenance is not provenance
    # A one-flow point can never see a second sample before its only decision.
    assert telemetry_informed(sampled(1))
    assert not telemetry_informed(sampled(0))


def test_single_flow_agentic_can_pass_the_telemetry_gate():
    """The 1-flow sweep point is not a broken admission burst.

    It has no earlier flow to observe, so one published view is the only
    possible input; the old ``max(counts) >= 2`` gate failed it by design.
    """
    assert trial_passed(
        "measured",
        {"verified": True},
        {"parsableFlows": 1},
        1,
        "agentic",
        telemetry_blind=False,
        decisions=sampled(1),
    )


def test_validate_schedule_keeps_admissions_and_sampling_coherent():
    validate_schedule(1.0, 1.0)
    validate_schedule(2.5, 1.0)
    with pytest.raises(ValueError, match="must be >="):
        validate_schedule(0.25, 1.0)  # smoke-003's broken schedule
    with pytest.raises(ValueError, match="positive"):
        validate_schedule(1.0, 0.0)


def test_arrival_targets_use_a_fixed_clock():
    targets = arrival_targets(100.0, 5.0, 4)
    assert targets == [100.0, 105.0, 110.0, 115.0]
    assert arrival_targets(0.0, 2.0, 0) == []
    # The point of the helper: targets do not depend on any completion time.
    assert targets[2] - targets[1] == pytest.approx(5.0)


def test_invocation_metrics_find_the_audit_payload_nesting():
    nested = {
        "data": {
            "runtime": {
                "metrics": {"inputTokens": 10, "outputTokens": 2,
                            "totalTokens": 12}
            }
        }
    }
    assert invocation_metrics(nested)["totalTokens"] == 12
    # A flattened shape must keep working too; silently returning None is the
    # failure mode that reported tokens=null in the first two smoke runs.
    flat = {"runtime": {"metrics": {"inputTokens": 3, "totalTokens": 3}}}
    assert invocation_metrics(flat)["inputTokens"] == 3
    assert invocation_metrics({"response": {}}) is None
    assert invocation_metrics(None) is None


def test_parse_args_rejects_admissions_faster_than_sampling():
    with pytest.raises(SystemExit):
        parse_args(
            ["--arm", "agentic", "--k", "4", "--flows", "4", "--seed", "1",
             "--evidence", "/tmp/x", "--stagger", "0.25", "--sample-interval", "2"]
        )


def test_arm_stagger_uses_the_agentic_value_only_for_agentic_arms(tmp_path):
    assert arm_stagger("shortest-path", 6.0, 2.0) == 6.0
    assert arm_stagger("ecmp", 6.0, 2.0) == 6.0
    assert arm_stagger("agentic", 6.0, 2.0) == 2.0
    assert arm_stagger("agentic", 6.0, None) == 6.0

    classic = BaselineTrial(
        parse_args(
            ["--arm", "ecmp", "--k", "4", "--flows", "2", "--seed", "1",
             "--evidence", str(tmp_path / "classic"),
             "--stagger", "6", "--agent-stagger", "2"]
        )
    )
    agentic = BaselineTrial(
        parse_args(
            ["--arm", "agentic", "--k", "4", "--flows", "2", "--seed", "1",
             "--evidence", str(tmp_path / "agentic"),
             "--stagger", "6", "--agent-stagger", "2"]
        )
    )
    assert classic.stagger == 6.0
    assert agentic.stagger == 2.0


def test_parse_args_rejects_an_agent_stagger_faster_than_sampling():
    with pytest.raises(SystemExit):
        parse_args(
            ["--arm", "agentic", "--k", "4", "--flows", "4", "--seed", "1",
             "--evidence", "/tmp/x", "--agent-stagger", "0.25",
             "--sample-interval", "2"]
        )


def test_interleaved_schedule_keeps_the_same_trials_and_adjacent_arms():
    arms = ["shortest-path", "ecmp", "agentic"]
    points = [1, 10]
    plain = trial_order(arms, points, 2)
    interleaved = trial_order(
        arms, points, 2, interleave=True, seed_base=1000
    )

    assert set(plain) == set(interleaved)
    assert len(plain) == len(interleaved) == len(arms) * len(points) * 2
    assert plain[:3] == [
        ("shortest-path", 1, 1),
        ("shortest-path", 1, 2),
        ("shortest-path", 10, 1),
    ], "the default order stays arm-outermost"
    for start in range(0, len(interleaved), len(arms)):
        block = interleaved[start : start + len(arms)]
        assert {arm for arm, _point, _trial in block} == set(arms)
        assert len({(point, trial) for _arm, point, trial in block}) == 1
    assert interleaved == trial_order(
        arms, points, 2, interleave=True, seed_base=1000
    )


def test_interleaved_main_skips_passed_trials_and_runs_the_same_set(
    tmp_path, monkeypatch
):
    from noms27_usecasec import batch

    calls: list[tuple[str, int, int]] = []

    def fake_run(root, arm, point, trial, args):
        calls.append((arm, point, trial))
        return {
            "arm": arm,
            "flows": point,
            "trial": trial,
            "passed": True,
            "measurements": {},
        }

    monkeypatch.setattr(batch, "run_trial", fake_run)
    root = tmp_path / "root"
    passed = root / "ecmp" / "n010" / "trial-01" / "summary.json"
    passed.parent.mkdir(parents=True)
    passed.write_text(
        json.dumps(
            {"arm": "ecmp", "flows": 10, "trial": 1, "passed": True,
             "measurements": {}}
        )
    )

    code = batch.main(
        ["--arms", "ecmp,agentic", "--points", "1,10", "--trials", "2",
         "--k", "8", "--root", str(root), "--skip-existing",
         "--interleave-arms"]
    )

    expected = {
        (arm, point, trial)
        for arm in ("ecmp", "agentic")
        for point in (1, 10)
        for trial in (1, 2)
    }
    assert code == 0
    assert set(calls) == expected - {("ecmp", 10, 1)}
    assert len(calls) == len(expected) - 1


def test_run_trial_forwards_the_new_workload_flags(tmp_path, monkeypatch):
    from noms27_usecasec import batch

    commands: list[list[str]] = []

    class FakeProc:
        returncode = 0
        pid = 4242

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(
        batch.subprocess,
        "Popen",
        lambda command, **kwargs: commands.append(command) or FakeProc(),
    )
    args = {
        "seed_base": 1000,
        "k": 4,
        "rate_mbps": 12.0,
        "stagger": 6.0,
        "agent_stagger": 2.0,
        "skew": "3:0.7",
        "sample_interval": 1.0,
        "warmup": 5.0,
        "duration": 45.0,
        "grace": 60.0,
        "trial_timeout": 0.0,
        "agent_timeout": 120.0,
        "agent_budget": 20.0,
        "ollama_host": "http://localhost:11434",
        "model": "nemotron-3:30b",
    }

    batch.run_trial(tmp_path, "agentic", 1, 1, args)

    command = commands[0]
    assert command[command.index("--agent-stagger") + 1] == "2.0"
    assert command[command.index("--skew") + 1] == "3:0.7"
    assert command[command.index("--model") + 1] == "nemotron-3:30b"


def idle_meter(tree):
    """A meter over an idle but fully readable fabric."""

    ticks = iter(range(1000, 100_000))

    def clock() -> float:
        return float(next(ticks))

    def run_command(*argv: str) -> str:
        bridge = argv[-1]
        return (
            f"port 1 ({bridge}-eth1)\n"
            " is  rx pkts=0, bytes=0\n"
            "      tx pkts=0, bytes=0\n"
        )

    return LinkLoadMeter(tree, run_command, clock=clock)


def test_telemetry_cache_publishes_a_view_before_any_admission(tmp_path):
    """smoke-003's real defect: start() sampled but never published."""
    tree = build_fat_tree(4)
    meter = idle_meter(tree)
    cache = TelemetryCache(
        meter,
        tree.capacity_mbps,
        interval_seconds=600.0,  # the background loop cannot tick during this
        window_seconds=10.0,
        evidence=tmp_path,
    )
    assert cache.snapshot.samples == 0, "nothing is published before start()"

    cache.start()

    snapshot = cache.snapshot
    assert snapshot.samples == 1, "start() published synchronously"
    assert snapshot.tick == 1000.0
    assert snapshot.age_seconds(1000.0) == 0.0
    assert cache.state is snapshot.state
    assert cache.health.blind is False
    cache.stop()


def test_cache_barrier_releases_only_on_a_view_newer_than_the_admission(
    tmp_path,
):
    tree = build_fat_tree(4)
    cache = TelemetryCache(
        idle_meter(tree),
        tree.capacity_mbps,
        interval_seconds=0.05,
        window_seconds=10.0,
        evidence=tmp_path,
    )
    cache.start()
    admitted_at = monotonic()

    started = monotonic()
    snapshot, waited = cache.wait_for_view_newer_than(admitted_at, timeout=5.0)

    assert snapshot.samples >= 2, "waited for a second sample, i.e. a real delta"
    assert waited >= 0.0, "the barrier is allowed to block"
    assert monotonic() - started < 2.0, "and it released promptly"
    cache.stop()


def test_cache_barrier_degrades_to_latest_view_on_timeout(tmp_path):
    tree = build_fat_tree(4)
    cache = TelemetryCache(
        idle_meter(tree),
        tree.capacity_mbps,
        interval_seconds=600.0,
        window_seconds=10.0,
        evidence=tmp_path,
    )
    cache.start()

    snapshot, waited = cache.wait_for_view_newer_than(
        monotonic() + 100.0, timeout=0.2
    )

    assert snapshot.samples == 1, "no newer view exists; hand back the latest"
    assert waited >= 0.2, "and record that it had to give up waiting"
    cache.stop()


def test_parse_args_defaults_follow_the_paper():
    args = parse_args(
        ["--arm", "agentic", "--flows", "4", "--seed", "1",
         "--evidence", "/tmp/x"]
    )
    assert args.k == 10
    assert args.model == "nemotron-3:30b"
    assert args.ollama_host == "http://localhost:11434"
    assert args.sample_interval == 1.0  # sampled every 1 s
    assert args.window == 10.0  # 10 s window
    assert args.stagger >= args.sample_interval


def test_candidate_peak_records_the_signal_on_rejected_paths():
    tree = build_fat_tree(4)
    candidates = candidate_paths(tree, "h15", "h9")
    loaded = TrafficState(
        {candidates[0].forward_links[0]: 12.0}, tree.capacity_mbps
    )

    assert candidate_peak(loaded, candidates) == pytest.approx(0.12)
    assert candidate_peak(TrafficState({}), []) == 0.0


def cleanup_record(**overrides):
    record = {
        "status": "unknown",
        "remaining_resources": [],
        "unknown_resources": ["h1", "e1--a1"],
        "evidence": [],
        "evidence_gaps": [
            "legacy Mininet cleanup does not verify all owned network artifacts"
        ],
    }
    record.update(overrides)
    return record


def runtime_report(**overrides):
    issue = {
        "phase": "cleanup",
        "code": "experiment.cleanup.unverified",
        "message": "cleanup is not verified",
    }
    report = {
        "state": "failed",
        "issues": [issue],
        "previous_issues": [],
        "cleanup": cleanup_record(),
        "run": {"cleanup": cleanup_record()},
        "teardown": {
            "cleanup": cleanup_record(),
            "run": {"cleanup": cleanup_record()},
        },
    }
    report.update(overrides)
    return report


LOCAL_CLEAN = {
    "verified": True,
    "remainingInterfaces": [],
    "bridgesPresent": [],
    "evidence": ["ip -j link: clean", "ovs-vsctl list-br: clean"],
}


def test_reconcile_folds_the_legacy_cleanup_gap_into_local_evidence():
    original = runtime_report()

    report = reconcile_runtime_report(original, LOCAL_CLEAN)

    assert report["state"] == "stopped"
    assert report["issues"] == []
    assert report["cleanup"]["status"] == "verified"
    assert report["cleanup"]["unknown_resources"] == []
    assert report["cleanup"]["evidence"] == LOCAL_CLEAN["evidence"]
    assert report["run"]["cleanup"]["status"] == "verified"
    assert report["teardown"]["cleanup"]["status"] == "verified"
    assert report["teardown"]["run"]["cleanup"]["status"] == "verified"
    assert report["adjudicated_issues"][0]["code"] == (
        "experiment.cleanup.unverified"
    )
    assert "runtime-report.json" in report["reconciliation"]
    assert original["state"] == "failed", "the framework report is not mutated"


def test_reconcile_keeps_a_real_cleanup_failure():
    report = reconcile_runtime_report(
        runtime_report(), {"verified": False, "remainingInterfaces": ["h1-eth0"]}
    )

    assert report["state"] == "failed"
    assert report["issues"][0]["phase"] == "cleanup"
    assert report["cleanup"]["status"] == "unknown"
    assert "adjudicated_issues" not in report


def test_reconcile_keeps_unrelated_runtime_issues():
    report = runtime_report()
    report["issues"].append(
        {"phase": "agents", "code": "agents.failed", "message": "boom"}
    )

    reconciled = reconcile_runtime_report(report, LOCAL_CLEAN)

    assert reconciled["state"] == "failed"
    assert len(reconciled["issues"]) == 2
    assert "adjudicated_issues" not in reconciled


def test_reconcile_passes_none_through():
    assert reconcile_runtime_report(None, LOCAL_CLEAN) is None


def test_claim_ownership_hands_evidence_to_the_sudo_invoker(
    tmp_path, monkeypatch
):
    evidence = tmp_path / "evidence"
    (evidence / "iperf").mkdir(parents=True)
    plan = evidence / "plan.json"
    plan.write_text("{}")
    calls: list[tuple[Path, int, int]] = []

    monkeypatch.setenv("SUDO_UID", "4242")
    monkeypatch.setenv("SUDO_GID", "4343")
    monkeypatch.setattr(
        "noms27_usecasec.runner.os.chown",
        lambda path, uid, gid: calls.append((Path(path), uid, gid)),
    )

    assert claim_ownership(evidence)
    assert {path for path, _uid, _gid in calls} == {
        evidence,
        evidence / "iperf",
        plan,
    }
    assert {(uid, gid) for _path, uid, gid in calls} == {(4242, 4343)}


def test_claim_ownership_is_a_noop_without_sudo_ids(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    calls = []
    monkeypatch.delenv("SUDO_UID", raising=False)
    monkeypatch.delenv("SUDO_GID", raising=False)
    monkeypatch.setattr(
        "noms27_usecasec.runner.os.chown",
        lambda *args: calls.append(args),
    )

    assert not claim_ownership(evidence)
    assert calls == []


def test_claim_ownership_warns_instead_of_failing_a_measurement(
    tmp_path, monkeypatch, capsys
):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    monkeypatch.setenv("SUDO_UID", "4242")
    monkeypatch.setenv("SUDO_GID", "4343")

    def refuse(*_args):
        raise PermissionError("shared folder is read-only")

    monkeypatch.setattr("noms27_usecasec.runner.os.chown", refuse)

    assert not claim_ownership(evidence)
    assert "could not chown" in capsys.readouterr().err


def test_prepare_reused_ledger_restores_owner_only_mode(tmp_path):
    ledger = tmp_path / "ledger.sqlite3"
    ledger.write_text("sqlite")
    ledger.chmod(0o644)

    prepare_reused_ledger(ledger)

    assert stat.S_IMODE(ledger.stat().st_mode) == 0o600


def test_prepare_reused_ledger_takes_back_a_foreign_owner(
    tmp_path, monkeypatch
):
    ledger = tmp_path / "ledger.sqlite3"
    ledger.write_text("sqlite")
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(
        "noms27_usecasec.runner.os.geteuid", lambda: 1234
    )
    monkeypatch.setattr(
        "noms27_usecasec.runner.os.getegid", lambda: 1234
    )
    monkeypatch.setattr(
        "noms27_usecasec.runner.os.chown",
        lambda path, uid, gid: calls.append((str(path), uid, gid)),
    )

    prepare_reused_ledger(ledger)

    assert calls == [(str(ledger), 1234, 1234)]


def test_prepare_reused_ledger_is_a_noop_when_absent(tmp_path):
    prepare_reused_ledger(tmp_path / "missing.sqlite3")


def test_agent_decision_path_installs_and_records_quality(tmp_path):
    trial = make_trial(tmp_path, arm="agentic")
    trial.evidence.mkdir(parents=True, exist_ok=True)
    flow = trial.flows[0]
    candidates = trial.candidates[flow.flow_id]
    commands: list[tuple[str, ...]] = []
    trial._installer = PathInstaller(
        tree=trial.tree,
        flows=trial._flow_by_id,
        candidates=trial.candidates_by_id,
        command=lambda *argv: commands.append(argv) or "",
    )
    snapshot = TelemetrySnapshot(
        state=TrafficState({}, capacity_mbps=100.0), tick=monotonic(), samples=3
    )

    class FakeCache:
        def __init__(self):
            self.snapshot = snapshot

        def wait_for_view_newer_than(self, when, timeout):
            return snapshot, 0.0

    class FakeRuntime:
        def submit_intent(self, agent_id, intent, *, source):
            chosen = candidates[1]
            output = trial._installer.install(flow.flow_id, chosen.path_id)
            now = datetime.now(UTC)
            action = ActionResult(
                run_id="run-1",
                request_id="f1-path",
                status=ActionStatus.SUCCEEDED,
                completed_at=now,
                changed=True,
                output=output,
            )
            response = AgentResponse(
                message="selected",
                proposals=[
                    {
                        "id": "f1-path",
                        "capability": "openflow.path.install",
                        "target": "network",
                        "arguments": {
                            "flowId": flow.flow_id,
                            "pathId": chosen.path_id,
                        },
                    }
                ],
            )
            result = AgentInvocationResult(
                invocationId="inv-1",
                runId="run-1",
                agentId=agent_id,
                status=InvocationStatus.SUCCEEDED,
                startedAt=now,
                completedAt=now,
                response=response,
                actionResults=(action,),
            )
            trial._on_agent_invocation(
                ContinuousInvocationRecord(
                    eventId="event-1",
                    agentId=agent_id,
                    trigger="manual",
                    result=result,
                )
            )

    trial._runtime = FakeRuntime()

    path_id = trial.decide_with_agent(flow, FakeCache())

    assert path_id == candidates[1].path_id
    assert trial.assignment[flow.flow_id] is candidates[1]
    assert commands  # the capability installed through the shared builder
    record = trial.decisions[-1]
    assert record["agentStatus"] == "succeeded"
    assert record["agentInvocationId"] == "inv-1"
    assert record["pathId"] == candidates[1].path_id
    assert record["chosenPredictedPeak"] == pytest.approx(0.12)
    assert record["optimalityGap"] == pytest.approx(0.0)


def test_aggregate_includes_agent_latency_and_tokens():
    summaries = [
        {
            "arm": "agentic",
            "flows": 10,
            "passed": True,
            "medianDecisionSeconds": 4.0,
            "measurements": {
                "aggregateDeliveredPps": 9000.0,
                "meanPerFlowPps": 900.0,
            },
            "agent": {
                "medianAgentTotalSeconds": 3.5,
                "tokens": {"totalTokens": 1200},
                "admissionOverBudget": False,
            },
        },
        {
            "arm": "agentic",
            "flows": 10,
            "passed": True,
            "medianDecisionSeconds": 5.0,
            "measurements": {
                "aggregateDeliveredPps": 8000.0,
                "meanPerFlowPps": 800.0,
            },
            "agent": {
                "medianAgentTotalSeconds": 4.5,
                "tokens": {"totalTokens": 1800},
                "admissionOverBudget": True,
            },
        },
    ]
    cell = aggregate(summaries)["agentic:10"]
    assert cell["agentSecondsMean"] == pytest.approx(4.0)
    assert cell["agentSecondsStd"] == pytest.approx(0.70710678, rel=1e-6)
    assert cell["agentTokensMean"] == 1500
    assert cell["admissionOverBudget"] == 1
