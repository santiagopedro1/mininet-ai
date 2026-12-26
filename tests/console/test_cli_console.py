"""End-to-end CLI tests for `run --detach`, `console`, and `stop`."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from typer.testing import CliRunner

from mininet_ai.cli import app
from mininet_ai.runtime.control import IntentClient

REPO_ROOT = Path(__file__).resolve().parents[2]
GETTING_STARTED = REPO_ROOT / "examples" / "getting-started" / "experiment.yaml"


class CliConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = CliRunner()

    def test_console_reports_error_when_no_active_runs(self) -> None:
        with TemporaryDirectory() as temporary:
            control_dir = Path(temporary) / "control"
            control_dir.mkdir(mode=0o700)
            result = self.runner.invoke(
                app, ["console", "--control-dir", str(control_dir)]
            )
            self.assertEqual(result.exit_code, 1)
            self.assertIn("No active Mininet-AI runs found", result.output)

    def test_run_rejects_conflicting_interactive_flags(self) -> None:
        result = self.runner.invoke(
            app, ["run", str(GETTING_STARTED), "--dry-run", "-i"]
        )
        self.assertNotEqual(result.exit_code, 0)
        result = self.runner.invoke(
            app, ["run", str(GETTING_STARTED), "-i", "--format", "json"]
        )
        self.assertNotEqual(result.exit_code, 0)
        result = self.runner.invoke(
            app, ["run", str(GETTING_STARTED), "-i", "--stop-after-intents"]
        )
        self.assertNotEqual(result.exit_code, 0)

    def test_run_detach_inspect_submit_and_stop_end_to_end(self) -> None:
        with TemporaryDirectory() as temporary:
            control_dir = Path(temporary) / "ctrl"
            results_dir = Path(temporary) / "results"
            start = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mininet_ai",
                    "run",
                    str(GETTING_STARTED),
                    "--detach",
                    "--format",
                    "json",
                    "--control-dir",
                    str(control_dir),
                    "--results-dir",
                    str(results_dir),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(start.returncode, 0, start.stderr + start.stdout)
            payload = json.loads(start.stdout)
            run_id = payload["runId"]
            run_results_dir = Path(payload["resultsDir"])

            try:
                client = IntentClient(control_dir)
                active = client.list_active_runs()
                self.assertEqual(len(active), 1)
                self.assertEqual(active[0].run.id, run_id)

                event = client.submit(run_id, active[0].agents[0].id, "report topology")
                self.assertTrue(event.event_id)
            finally:
                stopped = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "mininet_ai",
                        "stop",
                        run_id,
                        "--substrate",
                        "fake",
                        "--control-dir",
                        str(control_dir),
                        "--format",
                        "json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            self.assertEqual(stopped.returncode, 0, stopped.stderr + stopped.stdout)
            stop_payload = json.loads(stopped.stdout)
            self.assertEqual(stop_payload["state"], "stopped")
            self.assertTrue((run_results_dir / "summary.md").exists())
            self.assertTrue((run_results_dir / "evidence" / "ledger.json").exists())

    def test_live_commands_auto_resolve_unique_detached_run_without_run_id(
        self,
    ) -> None:
        with TemporaryDirectory() as temporary:
            control_dir = Path(temporary) / "ctrl"
            results_dir = Path(temporary) / "results"
            start = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mininet_ai",
                    "run",
                    str(GETTING_STARTED),
                    "--detach",
                    "--format",
                    "json",
                    "--control-dir",
                    str(control_dir),
                    "--results-dir",
                    str(results_dir),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(start.returncode, 0, start.stderr + start.stdout)
            payload = json.loads(start.stdout)
            run_id = payload["runId"]
            run_results_dir = Path(payload["resultsDir"])

            try:
                status_res = self.runner.invoke(
                    app,
                    ["status", "--control-dir", str(control_dir), "--format", "json"],
                )
                self.assertEqual(status_res.exit_code, 0, status_res.output)
                status_json = json.loads(status_res.stdout)
                self.assertEqual(status_json["run"]["id"], run_id)
                self.assertEqual(status_json["run"]["substrate"], "fake")
                self.assertEqual(status_json["run"]["state"], "running")

                topo_res = self.runner.invoke(
                    app,
                    ["topology", "--control-dir", str(control_dir), "--format", "json"],
                )
                self.assertEqual(topo_res.exit_code, 0, topo_res.output)
                topo_json = json.loads(topo_res.stdout)
                self.assertEqual(topo_json["run"]["id"], run_id)
                self.assertTrue(len(topo_json["resources"]) > 0)

                agents_res = self.runner.invoke(
                    app,
                    ["agents", "--control-dir", str(control_dir), "--format", "json"],
                )
                self.assertEqual(agents_res.exit_code, 0, agents_res.output)
                agents_json = json.loads(agents_res.stdout)
                self.assertEqual(agents_json["runId"], run_id)
                target_agent = agents_json["manualAgents"][0]

                invoke_res = self.runner.invoke(
                    app,
                    [
                        "invoke",
                        target_agent,
                        "--intent",
                        "report topology",
                        "--control-dir",
                        str(control_dir),
                        "--format",
                        "json",
                    ],
                )
                self.assertEqual(invoke_res.exit_code, 0, invoke_res.output)
                invoke_json = json.loads(invoke_res.stdout)
                self.assertEqual(invoke_json["subject"], target_agent)
            finally:
                stopped = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "mininet_ai",
                        "stop",
                        "--control-dir",
                        str(control_dir),
                        "--format",
                        "json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            self.assertEqual(stopped.returncode, 0, stopped.stderr + stopped.stdout)
            stop_payload = json.loads(stopped.stdout)
            self.assertEqual(stop_payload["runId"], run_id)
            self.assertEqual(stop_payload["state"], "stopped")
            self.assertTrue((run_results_dir / "summary.md").exists())
