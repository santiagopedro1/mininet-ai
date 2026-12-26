from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from typer.testing import CliRunner

from mininet_ai.agents import register_builtin_providers
from mininet_ai.audit import AuditRecorder, MemoryAuditSink
from mininet_ai.cli import app
from mininet_ai.compiler import compile_experiment
from mininet_ai.experiment import ExperimentRuntime
from mininet_ai.plugins import ProviderRegistries
from mininet_ai.runtime.control import IntentServer
from mininet_ai.substrates import FakeSubstrateRuntime, RunState
from tests.agents.test_runtime import configured_plan
from tests.compiler.helpers import compiler_multilayer_snapshot, experiment_from


def fake_plan():
    return compile_experiment(experiment_from(compiler_multilayer_snapshot()))


class StoppableFakeRuntime(FakeSubstrateRuntime):
    def __init__(self) -> None:
        super().__init__(run_id_factory=lambda: "cli-stop-run")
        self.stop_requests: list[tuple[str, float]] = []

    def request_stop(self, run_id: str, *, timeout_seconds: float = 30):
        self.stop_requests.append((run_id, timeout_seconds))
        return self.teardown(run_id)


class AutoStopLatch:
    """Test latch that only releases when runtime failure requests a stop."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *error: object) -> None:
        pass

    def request_stop(self) -> None:
        self._event.set()

    def wait(self) -> None:
        if not self._event.wait(1):
            raise TimeoutError("run did not stop after its invocation failed")


class RuntimeCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = CliRunner()
        self.plan = fake_plan()

    def test_run_dry_run_prints_plan_without_constructing_runtime(self) -> None:
        with (
            patch("mininet_ai.cli._compile_or_exit", return_value=self.plan),
            patch("mininet_ai.cli.create_substrate_runtime") as create,
        ):
            result = self.runner.invoke(
                app,
                ["run", "experiment.yaml", "--dry-run", "--format", "json"],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output)["kind"], "DeploymentPlan")
        create.assert_not_called()

    def test_run_owns_runtime_until_signal_latch_then_tears_down(self) -> None:
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-run")
        with (
            TemporaryDirectory() as temporary,
            patch("mininet_ai.cli._compile_or_exit", return_value=self.plan),
            patch(
                "mininet_ai.cli.reserve_run",
                return_value=("cli-run", runtime),
            ),
            patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
        ):
            result = self.runner.invoke(
                app,
                ["run", "experiment.yaml", *self.run_databases(temporary)],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Running cli-run", result.output)
        self.assertIn("Running cli-run", result.stderr)
        self.assertNotIn("Running cli-run", result.stdout)
        self.assertIn("Stopped cli-run", result.output)
        self.assertEqual(runtime.inspect("cli-run").run.state, RunState.STOPPED)

    def test_run_accepts_initial_intent_and_prints_final_json_report(self) -> None:
        plan = configured_plan({"message": "handled"})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-json-run")
        with (
            TemporaryDirectory() as temporary,
            patch("mininet_ai.cli._compile_or_exit", return_value=plan),
            patch(
                "mininet_ai.cli.reserve_run",
                return_value=("cli-json-run", runtime),
            ),
            patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
        ):
            result = self.runner.invoke(
                app,
                [
                    "run",
                    "experiment.yaml",
                    "--intent",
                    "switch-router@s1=inspect forwarding",
                    "--format",
                    "json",
                    *self.run_databases(temporary),
                ],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        report = json.loads(result.stdout)
        self.assertEqual(report["state"], "stopped")
        self.assertEqual(report["continuous"]["completed"], 1)
        self.assertEqual(report["continuous"]["failed"], 0)
        self.assertEqual(
            runtime.inspect("cli-json-run").run.state,
            RunState.STOPPED,
        )

    def test_run_verbose_streams_progress_and_writes_text_log(self) -> None:
        plan = configured_plan({"message": "handled [bold]literally[/bold]\nnext line"})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-verbose-run")
        with TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "run.log"
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                patch(
                    "mininet_ai.cli.reserve_run",
                    return_value=("cli-verbose-run", runtime),
                ),
                patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--verbose",
                        "--intent",
                        "switch-router@s1=inspect forwarding",
                        *self.run_databases(temporary),
                    ],
                )

            log = log_path.read_text(encoding="utf-8")
            log_mode = log_path.stat().st_mode & 0o777

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Starting fake substrate and runtime services", result.output)
        self.assertIn("Queued intent", result.output)
        self.assertIn("agent.invocation.started", result.output)
        self.assertIn("Run cli-verbose-run stopped", result.output)
        self.assertIn("Prepared experiment", log)
        self.assertIn("agent.invocation.completed", log)
        self.assertIn('message="handled [bold]literally[/bold]\\nnext line"', log)
        self.assertIn("[bold]literally[/bold]", result.stderr)
        self.assertIn('intent="inspect forwarding"', log)
        self.assertIn('model="deterministic"', log)
        self.assertIn("proposals=0", log)
        self.assertIn("totalTokens=0", log)
        self.assertIn("Run cli-verbose-run stopped", log)
        self.assertEqual(log_mode, 0o600)
        self.assertEqual(result.stderr.count("Control endpoint:"), 1)

    def test_default_progress_omits_reasoning_without_losing_saved_diagnostics(
        self,
    ) -> None:
        plan = configured_plan({"message": "handled [bold]literally[/bold]\nnext line"})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "readable-run")
        with TemporaryDirectory() as temporary:
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                patch(
                    "mininet_ai.cli.reserve_run", return_value=("readable-run", runtime)
                ),
                patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--format",
                        "json",
                        "--intent",
                        "switch-router@s1=inspect forwarding",
                        *self.run_databases(temporary),
                    ],
                )
            log = (Path(temporary) / "run.log").read_text()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.stdout)["state"], "stopped")
        self.assertRegex(result.stderr, r"\d{2}:\d{2}:\d{2} INFO \[Run\]")
        self.assertNotIn("handled", result.stderr)
        self.assertNotIn("next line", result.stderr)
        self.assertIn('message="handled [bold]literally[/bold]\\nnext line"', log)
        self.assertNotIn("agent.invocation.started", result.stderr)
        self.assertNotIn("model.request.started", result.stderr)
        self.assertIn('INFO run_id="readable-run" [Agent:switch-router@s1]', log)
        self.assertRegex(log, r"\d{4}-\d{2}-\d{2}T\S+\+00:00 INFO")
        self.assertNotIn("\x1b", log)

    def test_agno_warning_during_cli_invocation_is_safe_and_attributed(self) -> None:
        from agno.utils.log import log_warning

        from mininet_ai.agents.agno.models import DeterministicAgnoModel

        original = DeterministicAgnoModel.invoke

        def warn_and_invoke(model, *args, **kwargs):
            log_warning("SECRET provider body")
            return original(model, *args, **kwargs)

        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "warning-run")
        with TemporaryDirectory() as temporary:
            with (
                patch(
                    "mininet_ai.cli._compile_or_exit",
                    return_value=configured_plan({"message": "handled"}),
                ),
                patch(
                    "mininet_ai.cli.reserve_run", return_value=("warning-run", runtime)
                ),
                patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
                patch.object(DeterministicAgnoModel, "invoke", warn_and_invoke),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--format",
                        "json",
                        "--intent",
                        "switch-router@s1=inspect",
                        *self.run_databases(temporary),
                    ],
                )
            log = (Path(temporary) / "run.log").read_text()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.stdout)["state"], "stopped")
        self.assertIn(
            "WARN [Agent:switch-router@s1] Agno dependency warning", result.stderr
        )
        self.assertIn('WARNING run_id="warning-run" [Agent:switch-router@s1]', log)
        self.assertNotIn("SECRET", result.stdout + result.stderr + log)
        self.assertEqual(log.count("Agno dependency warning"), 1)

    def test_terminal_colors_respect_no_color_and_escape_message_controls(self) -> None:
        from rich.console import Console

        for no_color in (False, True):
            with self.subTest(no_color=no_color), TemporaryDirectory() as temporary:
                runtime = FakeSubstrateRuntime(run_id_factory=lambda: "color-run")
                with (
                    patch(
                        "mininet_ai.cli._compile_or_exit",
                        return_value=configured_plan(
                            {"message": "literal\x1b[31m\rtext"}
                        ),
                    ),
                    patch(
                        "mininet_ai.cli.reserve_run",
                        return_value=("color-run", runtime),
                    ),
                    patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
                    patch(
                        "mininet_ai.cli.error_console",
                        Console(
                            stderr=True, force_terminal=True, color_system="standard"
                        ),
                    ),
                    patch.dict(
                        "os.environ", {"NO_COLOR": "1"} if no_color else {}, clear=True
                    ),
                ):
                    result = self.runner.invoke(
                        app,
                        [
                            "run",
                            "experiment.yaml",
                            "--verbose",
                            "--format",
                            "json",
                            "--intent",
                            "switch-router@s1=inspect",
                            *self.run_databases(temporary),
                        ],
                        color=True,
                    )
                log = (Path(temporary) / "run.log").read_text()
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn(r"literal\u001b[31m\rtext", result.stderr)
                self.assertNotIn("\x1b", log)
                self.assertEqual("\x1b[36m[Run]" in result.stderr, not no_color)
                self.assertEqual(
                    "\x1b[35m[Agent:switch-router@s1]" in result.stderr, not no_color
                )
                self.assertEqual(json.loads(result.stdout)["state"], "stopped")

    def test_run_logs_capability_execution_details_without_polluting_json(self) -> None:
        plan = configured_plan(
            {
                "proposals": [
                    {
                        "id": "install-flow",
                        "capability": "openflow.flow.install",
                        "target": "s1",
                        "arguments": {"match": "ip", "actions": "normal"},
                        "reason": "restore forwarding",
                    }
                ],
            }
        )
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-action-run")
        with TemporaryDirectory() as temporary:
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                patch(
                    "mininet_ai.cli.reserve_run",
                    return_value=("cli-action-run", runtime),
                ),
                patch("mininet_ai.cli._SignalLatch", AutoStopLatch),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--stop-after-intents",
                        "--verbose",
                        "--format",
                        "json",
                        "--intent",
                        "switch-router@s1=restore forwarding",
                        *self.run_databases(temporary),
                    ],
                )
            log = (Path(temporary) / "run.log").read_text(encoding="utf-8")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.stdout)["continuous"]["completed"], 1)
        self.assertIn('capability="openflow.flow.install"', log)
        self.assertIn('target="s1"', log)
        self.assertIn('id="install-flow"', log)
        self.assertIn('reason="restore forwarding"', log)
        self.assertIn('request_id="install-flow"', log)
        self.assertIn('status="succeeded"', log)
        self.assertIn("changed=true", log)
        self.assertIn('status="succeeded"', result.stderr)
        self.assertNotIn("message=null", log)

    def test_run_logs_rejected_capability_as_error_with_issue_details(self) -> None:
        plan = configured_plan(
            {
                "proposals": [
                    {
                        "id": "out-of-scope",
                        "capability": "openflow.flow.install",
                        "target": "s2",
                        "arguments": {"match": "ip", "actions": "normal"},
                    }
                ]
            }
        )
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-rejected-run")
        with TemporaryDirectory() as temporary:
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                patch(
                    "mininet_ai.cli.reserve_run",
                    return_value=("cli-rejected-run", runtime),
                ),
                patch("mininet_ai.cli._SignalLatch", AutoStopLatch),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--stop-after-intents",
                        "--intent",
                        "switch-router@s1=install flow",
                        *self.run_databases(temporary),
                    ],
                )
            log = (Path(temporary) / "run.log").read_text(encoding="utf-8")

        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('status="rejected"', log)
        self.assertIn('code="capability.target.out-of-scope"', log)
        self.assertIn(
            ' ERROR run_id="cli-rejected-run" [Run] capability.execution.completed:',
            log,
        )
        self.assertIn('request_id="out-of-scope"', log)
        self.assertIn("capability.target.out-of-scope", result.stderr)
        self.assertIn('request_id="out-of-scope"', result.stderr)
        self.assertIn("invocation=", result.stderr)

    def test_run_reports_invocation_failure_live_and_stops_automatically(self) -> None:
        plan = configured_plan({"metadata": {}})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-failed-run")
        with TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "run.log"
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                patch(
                    "mininet_ai.cli.reserve_run",
                    return_value=("cli-failed-run", runtime),
                ),
                patch("mininet_ai.cli._SignalLatch", AutoStopLatch),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--verbose",
                        "--intent",
                        "switch-router@s1=inspect forwarding",
                        *self.run_databases(temporary),
                    ],
                )

            log = log_path.read_text(encoding="utf-8")

        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIsInstance(result.exception, TimeoutError)
        self.assertIn("agent.agno.deterministic-response-invalid", result.output)
        self.assertIn("agent.agno.deterministic-response-invalid", log)
        self.assertIn(
            ' ERROR run_id="cli-failed-run" [Agent:switch-router@s1] agent.invocation.failed:',
            log,
        )
        self.assertLess(
            log.index("agent.agno.deterministic-response-invalid"),
            log.index("Stop requested; draining work and tearing down"),
        )
        self.assertEqual(runtime.inspect("cli-failed-run").run.state, RunState.STOPPED)

    def test_run_can_stop_after_all_initial_intents_complete(self) -> None:
        plan = configured_plan({"message": "handled"})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-intents-run")
        with TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "run.log"
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                patch(
                    "mininet_ai.cli.reserve_run",
                    return_value=("cli-intents-run", runtime),
                ),
                patch("mininet_ai.cli._SignalLatch", AutoStopLatch),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "run",
                        "experiment.yaml",
                        "--stop-after-intents",
                        "--intent",
                        "switch-router@s1=first intent",
                        "--intent",
                        "switch-router@s1=second intent",
                        *self.run_databases(temporary),
                    ],
                )

            log = log_path.read_text(encoding="utf-8")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(
            "All 2 initial intents finished; requesting automatic stop",
            log,
        )
        self.assertLess(
            log.index("All 2 initial intents finished"),
            log.index("Stop requested; draining work and tearing down"),
        )
        self.assertIn("2 invocations", result.output)
        self.assertEqual(runtime.inspect("cli-intents-run").run.state, RunState.STOPPED)

    def test_run_tears_down_if_reporting_the_started_run_fails(self) -> None:
        from mininet_ai.cli import error_console

        original = error_console.print

        def print_or_fail(*args, **kwargs):
            if args and "Running cli-broken-output" in str(args[0]):
                raise BrokenPipeError
            return original(*args, **kwargs)

        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-broken-output")
        with (
            TemporaryDirectory() as temporary,
            patch("mininet_ai.cli._compile_or_exit", return_value=self.plan),
            patch(
                "mininet_ai.cli.reserve_run",
                return_value=("cli-broken-output", runtime),
            ),
            patch("mininet_ai.cli.error_console.print", side_effect=print_or_fail),
        ):
            result = self.runner.invoke(
                app,
                ["run", "experiment.yaml", *self.run_databases(temporary)],
            )

        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(
            runtime.inspect("cli-broken-output").run.state,
            RunState.STOPPED,
        )

    def test_cleanup_failure_is_a_default_error_and_restores_agno_logging(self) -> None:
        from agno.utils import log as agno_log

        class BrokenStop(FakeSubstrateRuntime):
            def teardown(self, run_id):
                raise RuntimeError("cleanup broken")

        previous = agno_log.logger
        runtime = BrokenStop(run_id_factory=lambda: "cleanup-run")
        with TemporaryDirectory() as temporary:
            with (
                patch("mininet_ai.cli._compile_or_exit", return_value=self.plan),
                patch(
                    "mininet_ai.cli.reserve_run", return_value=("cleanup-run", runtime)
                ),
                patch("mininet_ai.cli._SignalLatch.wait", return_value=None),
            ):
                result = self.runner.invoke(
                    app, ["run", "experiment.yaml", *self.run_databases(temporary)]
                )
            log = (Path(temporary) / "run.log").read_text()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("ERR  [Run] Cleanup failed", result.stderr)
        self.assertIn("cleanup broken", log)
        self.assertIs(agno_log.logger, previous)

    def test_network_results_are_attributed_but_authorization_rejections_are_run_errors(
        self,
    ) -> None:
        class NetworkFixture(FakeSubstrateRuntime):
            name = "mininet-ovs"

        for target in ("s1", "s2"):
            with self.subTest(target=target), TemporaryDirectory() as temporary:
                plan = configured_plan(
                    {
                        "proposals": [
                            {
                                "id": "flow",
                                "capability": "openflow.flow.install",
                                "target": target,
                                "arguments": {"match": "ip", "actions": "normal"},
                            }
                        ]
                    }
                )
                plan = plan.model_copy(update={"substrate": "mininet-ovs"})
                for capability in plan.snapshot["capabilityDefinitions"]:
                    if capability.get("provider") == "fake.openflow":
                        capability["provider"] = "substrate.action"
                runtime = NetworkFixture(run_id_factory=lambda: "network-run")
                with (
                    patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                    patch(
                        "mininet_ai.cli.reserve_run",
                        return_value=("network-run", runtime),
                    ),
                    patch("mininet_ai.cli._SignalLatch", AutoStopLatch),
                ):
                    result = self.runner.invoke(
                        app,
                        [
                            "run",
                            "experiment.yaml",
                            "--format",
                            "json",
                            "--stop-after-intents",
                            "--intent",
                            "switch-router@s1=restore",
                            *self.run_databases(temporary),
                        ],
                    )
                self.assertEqual(
                    result.exit_code, 0 if target == "s1" else 1, result.output
                )
                if target == "s1":
                    self.assertIn(
                        "INFO [Mininet] openflow.flow.install: succeeded agent=switch-router@s1",
                        result.stderr,
                    )
                else:
                    self.assertIn(
                        "ERR  [Run] openflow.flow.install: rejected", result.stderr
                    )
                self.assertEqual(
                    json.loads(result.stdout)["continuous"]["completed"], 1
                )

    def test_host_process_stop_is_verbose_only_runtime_activity(self) -> None:
        from datetime import UTC, datetime

        from mininet_ai.substrates import ActionResult, ActionStatus

        class ProcessFixture(FakeSubstrateRuntime):
            name = "mininet-ovs"

            def execute(self, run_id, request):
                return ActionResult(
                    run_id=run_id,
                    request_id=request.id,
                    status=ActionStatus.SUCCEEDED,
                    completed_at=datetime.now(UTC),
                    changed=True,
                )

        plan = compile_experiment(Path("examples/iperf-throughput/experiment.yaml"))
        snapshot = plan.snapshot
        snapshot["capabilityDefinitions"][0]["metadata"]["name"] = "host.process.stop"
        snapshot["capabilityDefinitions"][0]["input-schema"] = {"type": "object"}
        for declaration in snapshot["agents"]:
            declaration["capabilities"] = ["host.process.stop"]
        for blueprint in snapshot["blueprints"]:
            blueprint["implementation"] = {"type": "declarative"}
            blueprint["reasoning"]["timeout"] = None
            blueprint["model"] = {
                "provider": "mock",
                "name": "deterministic",
                "parameters": {
                    "response": {
                        "message": "Stopping traffic",
                        "proposals": [
                            {
                                "id": "stop-traffic",
                                "capability": "host.process.stop",
                                "target": "server",
                                "arguments": {},
                            }
                        ],
                    }
                },
            }
        plan = compile_experiment(experiment_from(snapshot))
        for verbose in (False, True):
            with self.subTest(verbose=verbose), TemporaryDirectory() as temporary:
                runtime = ProcessFixture(run_id_factory=lambda: "process-run")
                with (
                    patch("mininet_ai.cli._compile_or_exit", return_value=plan),
                    patch(
                        "mininet_ai.cli.reserve_run",
                        return_value=("process-run", runtime),
                    ),
                    patch("mininet_ai.cli._SignalLatch", AutoStopLatch),
                ):
                    result = self.runner.invoke(
                        app,
                        [
                            "run",
                            "experiment.yaml",
                            "--format",
                            "json",
                            "--stop-after-intents",
                            "--intent",
                            "iperf-server@server=stop traffic",
                            *(["--verbose"] if verbose else []),
                            *self.run_databases(temporary),
                        ],
                    )
                log = (Path(temporary) / "run.log").read_text()
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn("[Run] capability.execution.completed:", log)
                self.assertNotIn("[Mininet]", result.stderr)
                self.assertEqual(
                    "capability.execution.completed:" in result.stderr, verbose
                )

    @staticmethod
    def run_databases(directory: str) -> list[str]:
        from tests.storage_fixtures import storage_args

        root = Path(directory)
        return [
            "--results-dir",
            str(root / "output"),
            *storage_args(
                root,
                ledger_db=root / "ledger.sqlite3",
                agno_db=root / "agno.sqlite3",
                shared_state_db=root / "state.sqlite3",
                log_file=root / "run.log",
            ),
            "--control-dir",
            str(root / "control"),
        ]

    def test_status_supports_text_and_machine_readable_output(self) -> None:
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-status")
        run = runtime.deploy(self.plan)
        with patch(
            "mininet_ai.cli.create_substrate_runtime",
            return_value=runtime,
        ):
            text_result = self.runner.invoke(
                app,
                ["status", run.id, "--substrate", "fake"],
            )
            json_result = self.runner.invoke(
                app,
                [
                    "status",
                    run.id,
                    "--substrate",
                    "fake",
                    "--format",
                    "json",
                ],
            )

        self.assertEqual(text_result.exit_code, 0, text_result.output)
        self.assertIn("State: running", text_result.output)
        self.assertEqual(json.loads(json_result.output)["run"]["id"], run.id)

    def test_topology_prints_normalized_resources(self) -> None:
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-topology")
        run = runtime.deploy(self.plan)
        with patch(
            "mininet_ai.cli.create_substrate_runtime",
            return_value=runtime,
        ):
            result = self.runner.invoke(
                app,
                ["topology", run.id, "--substrate", "fake"],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Resource", result.output)
        self.assertIn("network", result.output)
        self.assertIn("switch", result.output)

    def test_stop_uses_external_stop_interface_when_available(self) -> None:
        runtime = StoppableFakeRuntime()
        run = runtime.deploy(self.plan)
        with patch(
            "mininet_ai.cli.create_substrate_runtime",
            return_value=runtime,
        ):
            result = self.runner.invoke(
                app,
                [
                    "stop",
                    run.id,
                    "--substrate",
                    "fake",
                    "--timeout",
                    "4.5",
                ],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(runtime.stop_requests, [(run.id, 4.5)])
        self.assertEqual(runtime.inspect(run.id).run.state, RunState.STOPPED)

    def test_runtime_errors_are_reported_with_code_and_nonzero_exit(self) -> None:
        runtime = FakeSubstrateRuntime()
        with patch(
            "mininet_ai.cli.create_substrate_runtime",
            return_value=runtime,
        ):
            result = self.runner.invoke(
                app,
                ["status", "missing", "--substrate", "fake"],
            )

        self.assertEqual(result.exit_code, 1)
        self.assertIn("runtime.run.unknown", result.output)

    def test_invoke_queues_in_owner_and_owner_executes_authorized_action(self) -> None:
        plan = configured_plan(
            {
                "message": "install a safe rule",
                "proposals": [
                    {
                        "id": "proposal-1",
                        "capability": "openflow.flow.install",
                        "target": "s1",
                        "arguments": {"match": "ip", "actions": "normal"},
                    }
                ],
            }
        )
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-agent-run")
        registries = ProviderRegistries()
        register_builtin_providers(registries, runtime)
        sink = MemoryAuditSink()
        owner = ExperimentRuntime(plan, runtime, registries, audit=AuditRecorder(sink))
        run = owner.start()
        with TemporaryDirectory() as temporary:
            control_dir = Path(temporary) / "control"
            with (
                patch(
                    "mininet_ai.cli._compile_or_exit",
                    side_effect=AssertionError("must not compile YAML"),
                ) as compile,
                IntentServer(owner, control_dir),
                patch("mininet_ai.cli.create_substrate_runtime") as create,
                patch("mininet_ai.cli.discover_plugins") as discover,
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "invoke",
                        run.id,
                        "switch-router@s1",
                        "--intent",
                        "repair forwarding",
                        "--control-dir",
                        str(control_dir),
                        "--audit-log",
                        str(Path(temporary) / "unused-audit.jsonl"),
                        "--discover-plugins",
                        "--format",
                        "json",
                    ],
                )

            self.assertEqual(result.exit_code, 0, result.output)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["type"], "intent.manual")
            self.assertEqual(payload["payload"]["intent"], "repair forwarding")
            create.assert_not_called()
            compile.assert_not_called()
            discover.assert_not_called()
            self.assertIn("Deprecated invoke configuration options", result.stderr)
            self.assertFalse((Path(temporary) / "unused-audit.jsonl").exists())
            self.assertFalse((Path(temporary) / "unused-agno.sqlite3").exists())
            self.assertFalse((Path(temporary) / "unused-state.sqlite3").exists())
            report = owner.stop()
            self.assertEqual(report.continuous.completed, 1)
            invocation = report.continuous.invocations[0]
            self.assertEqual(
                invocation.result.action_results[0].status.value, "succeeded"
            )
            self.assertIn(
                "capability.execution.completed",
                [event.type.value for event in sink.events],
            )

    def test_invoke_without_owner_returns_nonzero_without_creating_runtime(
        self,
    ) -> None:
        plan = configured_plan({"metadata": {}})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-failed-agent")
        run = runtime.deploy(plan)
        with (
            TemporaryDirectory() as temporary,
            patch(
                "mininet_ai.cli._compile_or_exit",
                side_effect=AssertionError("must not compile YAML"),
            ) as compile,
            patch("mininet_ai.cli.create_substrate_runtime") as create,
        ):
            result = self.runner.invoke(
                app,
                [
                    "invoke",
                    run.id,
                    "switch-router@s1",
                    "--intent",
                    "inspect",
                    "--control-dir",
                    str(Path(temporary) / "control"),
                    "--format",
                    "json",
                ],
            )

        self.assertEqual(result.exit_code, 1)
        self.assertIn("runtime.control.unavailable", result.output)
        self.assertIn("could not contact run", result.output)
        self.assertNotIn("could not submit intent", result.output)
        create.assert_not_called()
        compile.assert_not_called()

    def test_invoke_rejects_unknown_agent_in_owner(self) -> None:
        plan = configured_plan({"message": "done"})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-plugins")
        registries = ProviderRegistries()
        register_builtin_providers(registries, runtime)
        owner = ExperimentRuntime(plan, runtime, registries)
        run = owner.start()
        with TemporaryDirectory() as temporary:
            control_dir = Path(temporary) / "control"
            with (
                IntentServer(owner, control_dir),
            ):
                result = self.runner.invoke(
                    app,
                    [
                        "invoke",
                        run.id,
                        "missing-agent",
                        "--intent",
                        "inspect",
                        "--control-dir",
                        str(control_dir),
                    ],
                )

        report = owner.stop()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("experiment.intent.invalid-agent", result.output)
        self.assertEqual(report.continuous.completed, 0)

    def test_agents_discovers_live_instances_in_text_and_json(self) -> None:
        plan = configured_plan({"message": "done"})
        runtime = FakeSubstrateRuntime(run_id_factory=lambda: "cli-agents")
        registries = ProviderRegistries()
        register_builtin_providers(registries, runtime)
        owner = ExperimentRuntime(plan, runtime, registries)
        run = owner.start()
        self.addCleanup(owner.stop)
        with TemporaryDirectory() as temporary:
            control = Path(temporary) / "control"
            with (
                IntentServer(owner, control),
                patch(
                    "mininet_ai.cli._compile_or_exit",
                    side_effect=AssertionError("must not compile YAML"),
                ),
                patch("mininet_ai.cli.create_substrate_runtime") as create,
            ):
                args = ["agents", run.id, "--control-dir", str(control)]
                text_result = self.runner.invoke(app, args)
                json_result = self.runner.invoke(app, [*args, "--format", "json"])
                self.assertEqual(text_result.exit_code, 0, text_result.output)
                self.assertIn("switch-router@s1", text_result.stdout)
                self.assertIn("Manual intents", text_result.stdout)
                self.assertEqual(json_result.exit_code, 0, json_result.output)
                payload = json.loads(json_result.stdout)
                self.assertEqual(payload["runId"], run.id)
                self.assertEqual(payload["planDigest"], plan.digest)
                self.assertEqual(payload["agents"], list(owner.agent_ids))
                self.assertEqual(payload["manualAgents"], list(owner.manual_agent_ids))
                create.assert_not_called()
        self.assertEqual(owner.stop().continuous.completed, 0)

    def test_agents_without_owner_returns_nonzero(self) -> None:
        with TemporaryDirectory() as temporary:
            result = self.runner.invoke(
                app,
                [
                    "agents",
                    "missing-run",
                    "--control-dir",
                    str(Path(temporary) / "control"),
                ],
            )
        self.assertEqual(result.exit_code, 1)
        self.assertIn("runtime.control.unavailable", result.output)
        self.assertIn("could not contact run", result.output)
        self.assertNotIn("could not submit intent", result.output)

    def test_agents_and_invoke_auto_resolve_or_reject_ambiguous_runs(self) -> None:
        plan = configured_plan({"message": "done"})
        rt1 = FakeSubstrateRuntime(run_id_factory=lambda: "auto-run-1")
        reg1 = ProviderRegistries()
        register_builtin_providers(reg1, rt1)
        owner1 = ExperimentRuntime(plan, rt1, reg1)
        owner1.start()
        self.addCleanup(owner1.stop)

        with TemporaryDirectory() as temporary:
            control = Path(temporary) / "control"
            control.mkdir(mode=0o700)

            # 0 active runs
            no_agents = self.runner.invoke(
                app, ["agents", "--control-dir", str(control)]
            )
            self.assertEqual(no_agents.exit_code, 1)
            self.assertIn("No active Mininet-AI runs found", no_agents.output)

            no_agents_json = self.runner.invoke(
                app, ["agents", "--control-dir", str(control), "--format", "json"]
            )
            self.assertEqual(no_agents_json.exit_code, 1)
            self.assertEqual(
                json.loads(no_agents_json.stdout)["issue"]["code"],
                "runtime.control.no-active-run",
            )

            with (
                IntentServer(owner1, control),
                patch("mininet_ai.cli.create_substrate_runtime") as create,
            ):
                # 1 active run: agents without run_id
                agents_ok = self.runner.invoke(
                    app, ["agents", "--control-dir", str(control), "--format", "json"]
                )
                self.assertEqual(agents_ok.exit_code, 0, agents_ok.output)
                self.assertEqual(json.loads(agents_ok.stdout)["runId"], "auto-run-1")

                # 1 active run: invoke without run_id (only agent_id)
                invoke_ok = self.runner.invoke(
                    app,
                    [
                        "invoke",
                        "switch-router@s1",
                        "--intent",
                        "inspect",
                        "--control-dir",
                        str(control),
                        "--format",
                        "json",
                    ],
                )
                self.assertEqual(invoke_ok.exit_code, 0, invoke_ok.output)
                self.assertEqual(
                    json.loads(invoke_ok.stdout)["subject"], "switch-router@s1"
                )

                # invoke with 0 positional arguments is rejected (agent_id required)
                invoke_no_agent = self.runner.invoke(
                    app,
                    [
                        "invoke",
                        "--intent",
                        "inspect",
                        "--control-dir",
                        str(control),
                    ],
                )
                self.assertNotEqual(invoke_no_agent.exit_code, 0)

                # invoke passing only run_id without agent_id gives clear error
                invoke_only_run = self.runner.invoke(
                    app,
                    [
                        "invoke",
                        "auto-run-1",
                        "--intent",
                        "inspect",
                        "--control-dir",
                        str(control),
                    ],
                )
                self.assertNotEqual(invoke_only_run.exit_code, 0)
                self.assertIn("missing AGENT_ID", invoke_only_run.output)
                create.assert_not_called()

                # 2 active runs: ambiguous without run_id
                rt2 = FakeSubstrateRuntime(run_id_factory=lambda: "auto-run-2")
                reg2 = ProviderRegistries()
                register_builtin_providers(reg2, rt2)
                owner2 = ExperimentRuntime(plan, rt2, reg2)
                owner2.start()
                self.addCleanup(owner2.stop)
                with IntentServer(owner2, control):
                    ambig_text = self.runner.invoke(
                        app, ["agents", "--control-dir", str(control)]
                    )
                    self.assertEqual(ambig_text.exit_code, 1)
                    self.assertIn("Multiple active runs found", ambig_text.output)
                    self.assertIn("auto-run-1", ambig_text.output)
                    self.assertIn("auto-run-2", ambig_text.output)

                    ambig_json = self.runner.invoke(
                        app,
                        [
                            "invoke",
                            "switch-router@s1",
                            "--intent",
                            "inspect",
                            "--control-dir",
                            str(control),
                            "--format",
                            "json",
                        ],
                    )
                    self.assertEqual(ambig_json.exit_code, 1)
                    self.assertEqual(
                        json.loads(ambig_json.stdout)["issue"]["code"],
                        "runtime.control.ambiguous-run",
                    )

    def test_status_topology_and_stop_auto_resolve_orphaned_mininet_run(self) -> None:
        from mininet_ai.substrates.mininet_ovs.state import ProcessOwner, RunStateStore
        from tests.substrates.test_mininet_ovs_runtime import (
            mininet_plan,
            recording_runtime,
            temporary_store,
        )

        store = temporary_store(self)
        dead_owner = ProcessOwner(pid=999999, boot_id="dead-boot", start_ticks=1)
        deployed_owner = recording_runtime(self, state_store=store, owner=dead_owner)
        run = deployed_owner.deploy(mininet_plan())
        # Release lock to simulate crashed/exited owner process leaving mininet-ovs.json
        store.release()

        recovered: list[str] = []
        inspector_runtime = recording_runtime(
            self,
            state_store=RunStateStore(store.state_directory, store.lock_path),
            recovery=lambda plan, groups: recovered.append(plan.metadata.name),
        )

        with TemporaryDirectory() as temporary:
            empty_control = Path(temporary) / "control"
            empty_control.mkdir(mode=0o700)
            with patch(
                "mininet_ai.cli.create_substrate_runtime",
                return_value=inspector_runtime,
            ):
                status_res = self.runner.invoke(
                    app,
                    [
                        "status",
                        "--control-dir",
                        str(empty_control),
                        "--format",
                        "json",
                    ],
                )
                self.assertEqual(status_res.exit_code, 1, status_res.output)
                status_payload = json.loads(status_res.stdout)
                self.assertEqual(status_payload["run"]["id"], run.id)
                self.assertEqual(
                    status_payload["run"]["issue"]["code"], "runtime.run.orphaned"
                )

                topo_res = self.runner.invoke(
                    app,
                    [
                        "topology",
                        "--control-dir",
                        str(empty_control),
                        "--format",
                        "json",
                    ],
                )
                self.assertEqual(topo_res.exit_code, 0, topo_res.output)
                self.assertEqual(json.loads(topo_res.stdout)["run"]["id"], run.id)

                stop_res = self.runner.invoke(
                    app,
                    [
                        "stop",
                        "--control-dir",
                        str(empty_control),
                        "--format",
                        "json",
                    ],
                )
                # Legacy orphan recovery reports unknown cleanup (exit 1) while recovering resources
                self.assertEqual(stop_res.exit_code, 1, stop_res.output)
                stop_payload = json.loads(stop_res.stdout)
                self.assertEqual(stop_payload["run"]["id"], run.id)
                self.assertEqual(stop_payload["run"]["state"], "stopped")
                self.assertEqual(len(recovered), 1)


if __name__ == "__main__":
    unittest.main()
