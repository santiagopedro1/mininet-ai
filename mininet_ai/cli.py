"""Command-line interface for compiling and operating experiments."""

from __future__ import annotations

import json
import logging
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from shutil import rmtree
from time import monotonic
from types import FrameType
from typing import Annotated, Self, cast

import typer
from pydantic import JsonValue
from rich.console import Console
from rich.table import Table

from mininet_ai.agents import (
    AgnoAgentFactory,
    register_builtin_providers,
)
from mininet_ai.artifacts import default_artifact_root, reserve_artifacts
from mininet_ai.audit import (
    AuditEvent,
    AuditEventType,
    AuditRecorder,
)
from mininet_ai.compiler import (
    DeploymentPlan,
    compile_experiment,
    load_deployment_plan,
    save_deployment_plan,
)
from mininet_ai.console.models import ConsoleExitAction, EventFilterMode
from mininet_ai.coordination import CoordinationMessage, CoordinationOutcome
from mininet_ai.dependency_logging import RunDiagnostics, WarningIdentity
from mininet_ai.errors import MininetAIError, RuntimeOperationError, describe_failure
from mininet_ai.experiment import ExperimentRuntime, ExperimentRuntimeState
from mininet_ai.exports import export_managed, export_offline, resolve_latest_run
from mininet_ai.log_output import RunLogFormatter, print_event
from mininet_ai.outcomes import CleanupOutcome, MutationEffects, OperationOutcome
from mininet_ai.plugins import ProviderRegistries, discover_plugins
from mininet_ai.run_setup import reserve_run
from mininet_ai.runtime import (
    ContinuousInvocationRecord,
    LedgerAuditSink,
    PluginManifest,
    RuntimeEvent,
    SQLiteRunLedger,
    SQLiteSharedStateStore,
)
from mininet_ai.runtime.control import (
    DEFAULT_CONTROL_DIRECTORY,
    IntentClient,
    IntentControlError,
    IntentServer,
    RunInspection,
)
from mininet_ai.saved_runs import RunEvidence
from mininet_ai.specification import (
    AgentBlueprint,
    CapabilityDefinition,
    Experiment,
)
from mininet_ai.storage_config import StorageCommand, load_storage_config
from mininet_ai.substrates import (
    ExternallyStoppableRuntime,
    PersistedRunRuntime,
    RuntimeSnapshot,
    SubstrateRuntime,
    create_substrate_runtime,
)

app = typer.Typer(
    name="mininet-ai",
    help="Compile and operate declarative Mininet-AI experiments.",
    no_args_is_help=True,
)
console = Console()
error_console = Console(stderr=True)
_FAILED_AUDIT_EVENTS = {
    AuditEventType.AGENT_FAILED,
    AuditEventType.MODEL_FAILED,
    AuditEventType.CAPABILITY_FAILED,
    AuditEventType.SHARED_STATE_FAILED,
}
_DEFAULT_INITIAL_INTENTS: list[str] = []


class _RunLogError(MininetAIError):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "run.log.open-failed"


@dataclass
class _WarningRepeats:
    source: str
    message: str
    last_shown: float
    total: int = 1
    pending: int = 0


class _RunProgress:
    """Mirror run progress to an owner-only log and optionally stderr."""

    def __init__(
        self,
        path: Path,
        *,
        verbose: bool,
        run_id: str | None = None,
        substrate: str = "",
        network_capabilities: frozenset[str] = frozenset(),
    ) -> None:
        self.path = path
        self._verbose = verbose
        self._run_identity = json.dumps(run_id)
        self._substrate = substrate
        self._network_capabilities = network_capabilities
        self._lock = threading.RLock()
        self._capabilities: dict[tuple[str, str], str] = {}
        self._warnings: dict[tuple[str, WarningIdentity], _WarningRepeats] = {}
        descriptor: int | None = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags, 0o600)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
            ):
                raise _RunLogError(f"run log {path} must be an owner-only regular file")
            self._stream = os.fdopen(
                descriptor,
                "a",
                encoding="utf-8",
                buffering=1,
            )
            descriptor = None
        except _RunLogError:
            if descriptor is not None:
                os.close(descriptor)
            raise
        except OSError as error:
            if descriptor is not None:
                os.close(descriptor)
            raise _RunLogError(f"could not open run log {path}: {error}") from error

        self._logger = logging.getLogger(f"mininet-ai.run.{id(self)}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        handler = logging.StreamHandler(self._stream)
        handler.setFormatter(RunLogFormatter())
        self._logger.addHandler(handler)

    def emit(
        self,
        message: str,
        *,
        level: int = logging.INFO,
        source: str = "Run",
        visible: bool = False,
        summary: str | None = None,
        warning_key: WarningIdentity | None = None,
    ) -> None:
        with self._lock:
            self._logger.log(
                level,
                message,
                extra={"run_identity": self._run_identity, "source": source},
            )
            if not self._verbose and level == logging.WARNING:
                # Group by source, agent, code and stable message, never invocation.
                warning = warning_key or WarningIdentity(
                    agent="", code="", problem=message
                )
                key = (source, warning)
                now = monotonic()
                previous = self._warnings.get(key)
                if previous is not None:
                    previous.total += 1
                    previous.pending += 1
                    if now - previous.last_shown >= 30:
                        self._show_warning_repeats(previous)
                        previous.last_shown = now
                    return
                self._warnings[key] = _WarningRepeats(
                    source,
                    warning.problem
                    + (f" agent={warning.agent}" if warning.agent else ""),
                    now,
                )
            if self._verbose or visible or level >= logging.WARNING:
                print_event(
                    error_console,
                    logging.getLevelName(level),
                    source,
                    message if self._verbose or summary is None else summary,
                )

    def _show_warning_repeats(self, warning: _WarningRepeats) -> None:
        if warning.pending:
            print_event(
                error_console,
                "WARNING",
                warning.source,
                f"{warning.message} (repeated {warning.pending} times; "
                f"{warning.total} occurrences total)",
            )
            warning.pending = 0

    def info(self, message: str, *, visible: bool = False) -> None:
        self.emit(message, visible=visible)

    def error(self, message: str) -> None:
        self.emit(message, level=logging.ERROR)

    def audit(self, event: AuditEvent) -> None:
        with self._lock:
            self._audit(event)

    def _audit(self, event: AuditEvent) -> None:
        if event.data.get("phase") == "lifecycle-finalized":
            return
        message = (
            f"{event.type.value}: run={event.run_id} agent={event.agent_id} "
            f"invocation={event.invocation_id}"
        )
        details: dict[str, JsonValue] = {}

        def include(value: JsonValue, *keys: str) -> None:
            if isinstance(value, dict):
                for key in keys:
                    if key in value and value[key] is not None:
                        details[key] = value[key]

        if event.type == AuditEventType.AGENT_STARTED:
            include(event.data.get("context"), "intent")
        elif event.type == AuditEventType.AGENT_COMPLETED:
            response = event.data.get("response")
            include(response, "message")
            if isinstance(response, dict):
                for key in ("proposals", "delegations", "sharedStateUpdates"):
                    values = response.get(key)
                    if isinstance(values, list):
                        details[key] = len(values)
            runtime = event.data.get("runtime")
            include(runtime, "model", "modelProvider", "agnoRunId", "sessionId")
            if isinstance(runtime, dict):
                include(
                    runtime.get("metrics"),
                    "durationSeconds",
                    "inputTokens",
                    "outputTokens",
                    "totalTokens",
                )
        elif event.type == AuditEventType.CAPABILITY_STARTED:
            include(event.data.get("proposal"), "id", "capability", "target", "reason")
        elif event.type == AuditEventType.CAPABILITY_COMPLETED:
            result = event.data.get("result")
            include(result, "request_id", "status", "changed", "effectLatencySeconds")
            if isinstance(result, dict):
                include(result.get("issue"), "code", "message")
        for key in ("code", "message", "errorType"):
            include(event.data, key)
        message += "".join(
            f" {key}={json.dumps(value, ensure_ascii=True, separators=(',', ':'))}"
            for key, value in details.items()
        )
        failed = event.type in _FAILED_AUDIT_EVENTS or (
            event.type == AuditEventType.CAPABILITY_COMPLETED
            and details.get("status") not in (None, "succeeded")
        )
        source = f"Agent:{event.agent_id}"
        visible = False
        summary = str(
            details.get("message")
            or "Reasoning completed; see subsequent action results"
        )
        if event.type in {
            AuditEventType.CAPABILITY_STARTED,
            AuditEventType.CAPABILITY_COMPLETED,
            AuditEventType.CAPABILITY_FAILED,
        }:
            key = (event.agent_id, event.invocation_id)
            if event.type == AuditEventType.CAPABILITY_STARTED:
                self._capabilities[key] = str(details.get("capability", ""))
            capability = self._capabilities.get(key, "")
            network = capability in self._network_capabilities
            source = (
                "Mininet" if network and self._substrate == "mininet-ovs" else "Run"
            )
            if details.get("status") == "rejected" and str(
                details.get("code", "")
            ).startswith("capability."):
                source = "Run"
            if event.type != AuditEventType.CAPABILITY_STARTED:
                self._capabilities.pop(key, None)
            visible = (
                event.type == AuditEventType.CAPABILITY_COMPLETED
                and network
                and details.get("changed") is True
                and not failed
            )
            summary = f"{capability or 'Capability'}: {details.get('status', 'failed' if failed else 'started')} agent={event.agent_id}"
            if details.get("message"):
                summary += f" message={details['message']}"
        elif failed:
            summary = f"{event.type.value}: {details.get('message', 'failed')}"
        if failed:
            summary += f" invocation={event.invocation_id}"
            summary += "".join(
                f" {key}={json.dumps(details[key], ensure_ascii=True)}"
                for key in ("code", "request_id", "errorType")
                if key in details
            )
        self.emit(
            message,
            level=logging.ERROR if failed else logging.INFO,
            source=source,
            visible=visible,
            summary=summary,
        )

    def close(self) -> None:
        with self._lock:
            try:
                for warning in self._warnings.values():
                    self._show_warning_repeats(warning)
            finally:
                for handler in tuple(self._logger.handlers):
                    handler.flush()
                    handler.close()
                    self._logger.removeHandler(handler)
                self._stream.close()


class _ReportingAuditSink:
    """Persist audit events to the ledger, mirror progress, and fan out live."""

    def __init__(
        self,
        ledger: SQLiteRunLedger,
        progress: _RunProgress,
        *,
        on_failure: Callable[[], None],
        on_event: Callable[[AuditEvent], None] | None = None,
        stop_on_failure: bool = True,
    ) -> None:
        self._ledger = LedgerAuditSink(ledger)
        self._progress = progress
        self._on_failure = on_failure
        self._on_event = on_event
        self._stop_on_failure = stop_on_failure

    def write(self, event: AuditEvent) -> None:
        self._ledger.write(event)
        self._progress.audit(event)
        if self._on_event is not None:
            with suppress(Exception):
                self._on_event(event)
        if self._stop_on_failure and event.type in _FAILED_AUDIT_EVENTS:
            self._progress.info("Runtime failure detected; requesting automatic stop")
            self._on_failure()


class OutputFormat(StrEnum):
    TEXT = "text"
    JSON = "json"


class SchemaName(StrEnum):
    EXPERIMENT = "experiment"
    AGENT_BLUEPRINT = "agent-blueprint"
    CAPABILITY = "capability"
    DEPLOYMENT_PLAN = "deployment-plan"
    RUNTIME_EVENT = "runtime-event"
    COORDINATION_MESSAGE = "coordination-message"
    COORDINATION_OUTCOME = "coordination-outcome"


class _SignalLatch:
    """Translate foreground termination signals into orderly teardown."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._previous: dict[signal.Signals, signal.Handlers] = {}
        self.interruption_observed = False

    def __enter__(self) -> Self:
        for number in (signal.SIGINT, signal.SIGTERM):
            self._previous[number] = cast(signal.Handlers, signal.getsignal(number))
            signal.signal(number, self._request_stop)
        return self

    def __exit__(self, *error: object) -> None:
        for number, handler in self._previous.items():
            signal.signal(number, handler)

    def _request_stop(self, number: int, frame: FrameType | None) -> None:
        self.interruption_observed = True
        del number, frame
        self.request_stop()

    def request_stop(self) -> None:
        """Wake the foreground owner for signal- or runtime-requested stop."""

        self._event.set()

    def wait(self) -> None:
        self._event.wait()


class _InitialIntentTracker:
    """Request stop after every registered initial intent reaches a result."""

    def __init__(
        self,
        expected: int,
        progress: _RunProgress,
        request_stop: Callable[[], None],
    ) -> None:
        self._expected = expected
        self._progress = progress
        self._request_stop = request_stop
        self._lock = threading.Lock()
        self._tracked: set[str] = set()
        self._completed: set[str] = set()
        self._sealed = False
        self._stop_requested = False

    def track(self, event_id: str) -> None:
        with self._lock:
            self._tracked.add(event_id)
        self._stop_if_complete()

    def complete(self, record: ContinuousInvocationRecord) -> None:
        with self._lock:
            self._completed.add(record.event_id)
        self._stop_if_complete()

    def seal(self) -> None:
        with self._lock:
            self._sealed = True
        self._stop_if_complete()

    def _stop_if_complete(self) -> None:
        with self._lock:
            should_stop = (
                self._sealed
                and not self._stop_requested
                and len(self._tracked) == self._expected
                and self._tracked <= self._completed
            )
            if should_stop:
                self._stop_requested = True
        if should_stop:
            self._progress.info(
                f"All {self._expected} initial intents finished; "
                "requesting automatic stop"
            )
            self._request_stop()


def _compile_or_exit(path: Path) -> DeploymentPlan:
    try:
        return compile_experiment(path)
    except MininetAIError as error:
        error_console.print(f"[bold red]Error:[/bold red] {error}", soft_wrap=True)
        raise typer.Exit(code=1) from error


def _load_plan_or_compile_or_exit(path: Path) -> DeploymentPlan:
    try:
        if not path.exists():
            return _compile_or_exit(path)
        content = path.read_text(encoding="utf-8")
        if '"kind"' in content and '"DeploymentPlan"' in content:
            return load_deployment_plan(path)
        return compile_experiment(path)
    except (MininetAIError, OSError) as error:
        error_console.print(f"[bold red]Error:[/bold red] {error}", soft_wrap=True)
        raise typer.Exit(code=1) from error


def _runtime_or_exit(substrate: str) -> SubstrateRuntime:
    try:
        return create_substrate_runtime(substrate)
    except (LookupError, TypeError, ValueError) as error:
        error_console.print(f"[bold red]Error:[/bold red] {error}")
        raise typer.Exit(code=1) from error


def _operation_or_exit(operation, output_format=OutputFormat.TEXT):
    try:
        return operation()
    except MininetAIError as error:
        failure = describe_failure(error)
        if output_format == OutputFormat.JSON:
            console.print_json(
                json.dumps(
                    {
                        "operation": failure.operation,
                        "effects": failure.effects,
                        "cleanup": failure.cleanup.model_dump(mode="json"),
                        "issue": {
                            "code": failure.code,
                            "message": failure.message,
                        },
                        "run_id": failure.run_id,
                        "teardown_error": error.teardown_error.model_dump(mode="json")
                        if error.teardown_error is not None
                        else None,
                    }
                )
            )
            raise typer.Exit(code=1) from error
        error_code = getattr(error, "code", None)
        code = f" ({error_code})" if error_code else ""
        error_console.print(f"[bold red]Error{code}:[/bold red] {error}")
        error_console.print(
            f"Operation: {failure.operation}; effects: {failure.effects}"
        )
        cleanup = failure.cleanup
        error_console.print(
            f"Cleanup: {cleanup.status.value}; evidence gaps: {', '.join(cleanup.evidence_gaps) or 'none'}"
        )
        if cleanup.remaining_resources or cleanup.unknown_resources:
            error_console.print(
                f"Remaining resources: {', '.join(cleanup.remaining_resources) or 'none known'}; unknown resources: {', '.join(cleanup.unknown_resources) or 'none'}"
            )
        if error.teardown_error is not None:
            error_console.print(
                f"Teardown operation: {error.teardown_error.operation.value}; effects: {error.teardown_error.effects.value}; {error.teardown_error.code}: {error.teardown_error.message}"
            )
        raise typer.Exit(code=1) from error


def _print_json(model) -> None:
    console.print_json(model.model_dump_json(by_alias=True, exclude_none=True))


@app.command()
def validate(
    experiment: Annotated[
        Path,
        typer.Argument(
            exists=False, dir_okay=False, readable=True, help="Experiment YAML file."
        ),
    ],
) -> None:
    """Validate schema, references, selectors, and substrate compatibility."""

    plan = _compile_or_exit(experiment)
    console.print(
        f"[green]Valid[/green] {plan.metadata.name}: "
        f"{len(plan.resources)} resources, {len(plan.agents)} agent instances"
    )


def _print_text_plan(plan: DeploymentPlan) -> None:
    console.print(f"[bold]{plan.metadata.name}[/bold]")
    console.print(f"Substrate: {plan.substrate}")
    console.print(f"Digest: {plan.digest}")
    console.print(f"Resources: {len(plan.resources)}")
    console.print(f"Agent instances: {len(plan.agents)}\n")

    table = Table("Instance", "Attachment", "Runtime", "Observes", "Capabilities")
    for instance in plan.agents:
        attachment = instance.attachment
        layer = attachment.custom_layer or attachment.layer.value
        target = ", ".join(attachment.targets)
        table.add_row(
            instance.id,
            f"{layer}/{attachment.target_kind.value}/{target}",
            attachment.runtime,
            "\n".join(instance.observes) or "—",
            "\n".join(instance.capabilities) or "—",
        )
    console.print(table)

    if plan.coordination.edges:
        console.print(f"\nCoordination: {plan.coordination.mode.value}")
        for edge in plan.coordination.edges:
            console.print(f"  {edge.source} --{edge.relationship}--> {edge.target}")


@app.command()
def plan(
    experiment: Annotated[
        Path,
        typer.Argument(
            exists=False, dir_okay=False, readable=True, help="Experiment YAML file."
        ),
    ],
    output_format: Annotated[
        OutputFormat, typer.Option("--format", "-f", help="Output format.")
    ] = OutputFormat.TEXT,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Save the immutable DeploymentPlan JSON."),
    ] = None,
) -> None:
    """Compile an experiment into an inspectable deployment plan."""

    deployment_plan = _compile_or_exit(experiment)
    if output is not None:
        try:
            save_deployment_plan(deployment_plan, output)
        except OSError as error:
            error_console.print(
                f"[bold red]Error:[/bold red] cannot save plan: {error}"
            )
            raise typer.Exit(code=1) from error
    if output_format == OutputFormat.JSON:
        _print_json(deployment_plan)
    else:
        _print_text_plan(deployment_plan)


def _write_owner_ready(path: Path | None, payload: dict[str, object]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    except OSError:
        pass


def _print_console_exit_summary(action: ConsoleExitAction) -> None:
    if action.kind == "detach":
        console.print(
            f"\nDetached from run [bold]{action.run_id}[/bold] (experiment still running).\n"
            f"Re-attach: mininet-ai console\n"
            f"Stop run:  mininet-ai stop"
        )
    elif action.kind == "stop":
        detail = f" ({action.message})" if action.message else ""
        console.print(f"\nStopped run [bold]{action.run_id}[/bold]{detail}.")
    else:
        error_console.print(
            f"\n[bold red]Error:[/bold red] console exited for run {action.run_id}: "
            f"{action.message or 'unknown error'}"
        )
        raise typer.Exit(code=1)


def _spawn_detached_owner(
    *,
    experiment: Path,
    initial_intents: list[str],
    stop_after_intents: bool,
    discover: bool,
    verbose: bool,
    storage_config: Path | None,
    results_dir: Path | None,
    control_dir: Path | None,
    timeout_seconds: float = 60.0,
) -> tuple[subprocess.Popen[bytes], dict[str, object], Path]:
    ready_dir = Path(tempfile.mkdtemp(prefix="mininet-ai-owner-"))
    os.chmod(ready_dir, 0o700)
    ready_file = ready_dir / "ready.json"
    startup_log = ready_dir / "startup.log"

    cmd = [
        sys.executable,
        "-m",
        "mininet_ai",
        "run",
        str(experiment.absolute()),
        "--keep-alive-on-failure",
        "--_owner-ready-file",
        str(ready_file),
    ]
    for declaration in initial_intents:
        cmd.extend(["--intent", declaration])
    if stop_after_intents:
        cmd.append("--stop-after-intents")
    if discover:
        cmd.append("--discover-plugins")
    if verbose:
        cmd.append("--verbose")
    if storage_config is not None:
        cmd.extend(["--storage-config", str(storage_config.absolute())])
    if results_dir is not None:
        cmd.extend(["--results-dir", str(results_dir.absolute())])
    if control_dir is not None:
        cmd.extend(["--control-dir", str(control_dir.absolute())])

    log_fd = os.open(startup_log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(log_fd, "wb") as log_handle:
            process = subprocess.Popen(
                cmd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=log_handle,
                close_fds=True,
            )
    except Exception as error:
        rmtree(ready_dir, ignore_errors=True)
        error_console.print(
            f"[bold red]Error:[/bold red] could not launch background run owner: {error}"
        )
        raise typer.Exit(code=1) from error

    deadline = monotonic() + timeout_seconds
    while monotonic() < deadline:
        if ready_file.exists():
            try:
                data = json.loads(ready_file.read_text(encoding="utf-8"))
            except OSError, ValueError:
                time.sleep(0.05)
                continue
            if data.get("status") == "running":
                return process, data, ready_dir
            error_msg = str(data.get("error") or "owner failed during startup")
            rmtree(ready_dir, ignore_errors=True)
            error_console.print(f"[bold red]Error:[/bold red] {error_msg}")
            raise typer.Exit(code=1)
        exit_code = process.poll()
        if exit_code is not None:
            details = ""
            with suppress(OSError):
                details = startup_log.read_text(encoding="utf-8").strip()
            rmtree(ready_dir, ignore_errors=True)
            message = details or f"background owner exited with status {exit_code}"
            error_console.print(f"[bold red]Error:[/bold red] {message}")
            raise typer.Exit(code=exit_code or 1)
        time.sleep(0.05)

    rmtree(ready_dir, ignore_errors=True)
    error_console.print(
        f"[bold red]Error:[/bold red] timed out waiting {timeout_seconds:.0f}s for run owner startup"
    )
    raise typer.Exit(code=1)


@app.command(cls=StorageCommand)
def run(
    experiment: Annotated[
        Path,
        typer.Argument(
            exists=False, dir_okay=False, readable=True, help="Experiment YAML file."
        ),
    ],
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Compile and print the plan without creating network resources.",
        ),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option(
            "--format",
            "-f",
            help="Command results on stdout; independent of --verbose. JSON is not a live event stream.",
            rich_help_panel="Results and output",
        ),
    ] = OutputFormat.TEXT,
    initial_intents: Annotated[
        list[str],
        typer.Option(
            "--intent",
            help="Initial manual intent as AGENT=TEXT; may be repeated.",
        ),
    ] = _DEFAULT_INITIAL_INTENTS,
    stop_after_intents: Annotated[
        bool,
        typer.Option(
            "--stop-after-intents",
            help="Stop after every initial --intent reaches a final result.",
        ),
    ] = False,
    discover: Annotated[
        bool,
        typer.Option(
            "--discover-plugins",
            help="Load installed capability plugins.",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Add detailed progress on stderr; saved diagnostics are equally detailed without it.",
            rich_help_panel="Results and output",
        ),
    ] = False,
    storage_config: Annotated[
        Path | None,
        typer.Option(
            "--storage-config",
            help="Explicit YAML with optional log_file, ledger_db, shared_state_db, agno_db paths, relative to this file. Each overrides only its own default.",
            rich_help_panel="Advanced storage",
        ),
    ] = None,
    results_dir: Annotated[
        Path | None,
        typer.Option(
            "--results-dir",
            help="Parent live storage root, not an exact run directory or export destination. Default: /var/lib/mininet-ai for effective UID 0; otherwise absolute XDG_STATE_HOME/mininet-ai or ~/.local/state/mininet-ai. May include memory/. Private and potentially sensitive; not necessarily safe to share or use on a VM shared filesystem.",
            rich_help_panel="Results and output",
        ),
    ] = None,
    control_dir: Annotated[
        Path | None,
        typer.Option(
            "--control-dir", help="Private directory for local intent submission."
        ),
    ] = DEFAULT_CONTROL_DIRECTORY,
    interactive: Annotated[
        bool,
        typer.Option(
            "--interactive",
            "-i",
            help="Launch the interactive OpenCode-style console once the run is active.",
        ),
    ] = False,
    detach: Annotated[
        bool,
        typer.Option(
            "--detach",
            "-d",
            help="Run the experiment owner in the background and print its run ID.",
        ),
    ] = False,
    events: Annotated[
        EventFilterMode,
        typer.Option(
            "--events",
            help="Initial background event filter for --interactive (important, quiet, all).",
        ),
    ] = EventFilterMode.IMPORTANT,
    keep_alive_on_failure: Annotated[
        bool,
        typer.Option("--keep-alive-on-failure", hidden=True),
    ] = False,
    owner_ready_file: Annotated[
        Path | None,
        typer.Option("--_owner-ready-file", hidden=True),
    ] = None,
) -> None:
    """Own a complete continuous experiment until interrupted or stopped.

    Built-in runs announce their recorded ID and absolute results directory.
    When safely available, inspect summary.md, equivalent summary.json and
    complete recorded structured responses in evidence/ledger.json there.
    These private derived views are not an export or proof of experiment success.
    """

    if interactive and detach:
        raise typer.BadParameter("cannot combine --interactive and --detach")
    if dry_run and (interactive or detach):
        raise typer.BadParameter(
            "cannot combine --dry-run with --interactive or --detach"
        )
    if interactive and output_format == OutputFormat.JSON:
        raise typer.BadParameter("cannot combine --interactive with --format json")
    if interactive and stop_after_intents:
        raise typer.BadParameter(
            "cannot combine --interactive with --stop-after-intents"
        )

    storage = load_storage_config(storage_config)
    log_file = storage.get("log_file")
    ledger_db = storage.get("ledger_db")
    shared_state_db = storage.get("shared_state_db")
    agno_db = storage.get("agno_db")
    deployment_plan = _load_plan_or_compile_or_exit(experiment)
    if dry_run:
        if output_format == OutputFormat.JSON:
            _print_json(deployment_plan)
        else:
            _print_text_plan(deployment_plan)
        return

    if interactive or detach:
        process, ready, ready_dir = _spawn_detached_owner(
            experiment=experiment,
            initial_intents=initial_intents,
            stop_after_intents=stop_after_intents,
            discover=discover,
            verbose=verbose,
            storage_config=storage_config,
            results_dir=results_dir,
            control_dir=control_dir,
        )
        run_id = str(ready["runId"])
        results_path = str(ready.get("resultsDir") or "")
        log_path = str(ready.get("logFile") or "")
        rmtree(ready_dir, ignore_errors=True)
        if detach:
            if output_format == OutputFormat.JSON:
                console.print_json(
                    json.dumps(
                        {
                            "runId": run_id,
                            "substrate": ready.get("substrate"),
                            "resultsDir": results_path or None,
                            "logFile": log_path or None,
                            "pid": process.pid,
                        }
                    )
                )
            else:
                console.print(
                    f"[green]Started[/green] run [bold]{run_id}[/bold] (pid {process.pid})"
                )
                if results_path:
                    console.print(f"Results: {results_path}")
                if log_path:
                    console.print(f"Log:     {log_path}")
                console.print("Console: mininet-ai console")
                console.print("Stop:    mininet-ai stop")
            return

        from mininet_ai.console import run_console_app

        inspection = _operation_or_exit(
            lambda: IntentClient(control_dir).inspect(run_id)
        )
        action = run_console_app(
            inspection,
            control_dir=control_dir,
            initial_filter=events,
        )
        if action.kind == "stop":
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        _print_console_exit_summary(action)
        return

    root_selection = "--results-dir" if results_dir is not None else "default"
    artifact_root = (results_dir or default_artifact_root()).absolute()
    print_event(
        error_console,
        "INFO",
        "Run",
        f"Storage root ({root_selection}): {artifact_root}",
    )

    try:
        reserved_id, substrate = _operation_or_exit(
            lambda: reserve_run(deployment_plan.substrate), output_format
        )
    except (LookupError, TypeError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    registries = ProviderRegistries()
    register_builtin_providers(registries, substrate)
    loaded = (
        _operation_or_exit(lambda: discover_plugins(registries)) if discover else ()
    )
    parsed_intents = []
    for declaration in initial_intents:
        agent_id, separator, intent = declaration.partition("=")
        if not separator or not agent_id or not intent:
            raise typer.BadParameter(
                "initial intents must use AGENT=TEXT",
                param_hint="--intent",
            )
        parsed_intents.append((agent_id, intent))
    if stop_after_intents and not parsed_intents:
        raise typer.BadParameter(
            "requires at least one --intent",
            param_hint="--stop-after-intents",
        )

    persistent_memory = any(
        agent.memory.learned is not None and agent.memory.learned.scope == "agent"
        for agent in deployment_plan.agents
    )
    legacy_memory = artifact_root.absolute() / "agno.sqlite3"
    if persistent_memory and agno_db is None and legacy_memory.exists():
        raise typer.BadParameter(
            f"Existing learned-memory store found at {legacy_memory}. "
            f"Use --storage-config FILE with agno_db: {legacy_memory} to retain its agent memory, or explicitly "
            "select a new agno_db path to start fresh. This starts a new run, not an old session. No automatic migration is performed.",
            param_hint="--storage-config",
        )
    artifacts = None
    if reserved_id is None:
        if any(
            path is None for path in (log_file, ledger_db, shared_state_db, agno_db)
        ):
            raise typer.BadParameter(
                "This registered adapter does not support built-in identity reservation. "
                "Provide all four paths (log_file, ledger_db, shared_state_db, agno_db) through --storage-config FILE; "
                "its zero-argument factory and runtime protocol remain unchanged."
            )
        artifact_description = (
            "explicit file paths (adapter assigns identity during deployment)"
        )
    else:
        artifacts = _operation_or_exit(
            lambda: reserve_artifacts(
                artifact_root,
                reserved_id,
                persistent_memory=persistent_memory and agno_db is None,
            )
        )
        artifact_description = str(artifacts.directory)
        log_file = log_file or artifacts.log
        ledger_db = ledger_db or artifacts.ledger
        shared_state_db = shared_state_db or artifacts.shared_state
        agno_db = agno_db or artifacts.agno
    assert (
        log_file is not None
        and ledger_db is not None
        and shared_state_db is not None
        and agno_db is not None
    )
    log_file = log_file.absolute()
    ledger_db = ledger_db.absolute()
    shared_state_db = shared_state_db.absolute()
    agno_db = agno_db.absolute()
    print_event(
        error_console,
        "INFO",
        "Run",
        f"Artifacts: {artifact_description}\nLog: {log_file}\nLedger: {ledger_db}\n"
        f"Shared state: {shared_state_db}\nAgno sessions/memory: {agno_db}",
    )
    if persistent_memory:
        print_event(
            error_console,
            "INFO",
            "Run",
            "Learned memory uses the selected Agno path; stores in other roots are not automatically reused or imported.",
        )
    evidence = None
    if artifacts is not None and reserved_id is not None:
        print_event(
            error_console,
            "INFO",
            "Run",
            f"Recorded run ID: {reserved_id}; Results directory: {artifacts.directory}",
        )
        verified_writers = (
            not loaded
            and all(
                item["implementation"]["type"] == "declarative"
                for item in deployment_plan.snapshot.get("blueprints", [])
            )
            and all(
                item.get("provider")
                in {None, "substrate.action", "substrate.observation", "fake.openflow"}
                and item["metadata"]["name"] != "host.process.start"
                for item in deployment_plan.snapshot.get("capabilityDefinitions", [])
            )
        )
        evidence = _operation_or_exit(
            lambda: RunEvidence(
                artifacts.directory,
                reserved_id,
                {
                    "log": log_file,
                    "ledger": ledger_db,
                    "shared_state": shared_state_db,
                    "agno": agno_db,
                    "artifacts": artifacts.directory / "artifacts",
                },
                verified_writers=verified_writers,
            )
        )
    try:
        progress = _operation_or_exit(
            lambda: _RunProgress(
                log_file,
                verbose=verbose,
                run_id=reserved_id,
                substrate=deployment_plan.substrate,
                network_capabilities=frozenset(
                    item["metadata"]["name"]
                    for item in deployment_plan.snapshot.get(
                        "capabilityDefinitions", []
                    )
                    if item.get("provider") in {"substrate.action", "fake.openflow"}
                    and not item["metadata"]["name"].startswith("host.process.")
                ),
            )
        )
    except BaseException:
        if evidence is not None:
            evidence.close()
        raise
    progress.info(
        f"Artifacts: {artifact_description}; log={log_file}; ledger={ledger_db}; shared-state={shared_state_db}; Agno={agno_db}"
    )
    progress.info(
        f"Reserved run {reserved_id}; Prepared experiment {deployment_plan.metadata.name} "
        f"({len(deployment_plan.resources)} resources, "
        f"{len(deployment_plan.agents)} agents)"
    )
    ledger = None
    state_store = None
    owner = None
    intent_server = None
    report = None
    operation_failed = False
    operation_problem = None
    pending_error: MininetAIError | None = None
    diagnostics = None
    stop_latch = None
    try:
        if reserved_id is not None:
            diagnostics = RunDiagnostics(
                reserved_id,
                progress.emit,
                mininet=deployment_plan.substrate == "mininet-ovs",
            ).__enter__()
        progress.info(f"Opening run ledger {ledger_db}")
        ledger = _operation_or_exit(lambda: SQLiteRunLedger(ledger_db))
        progress.info(f"Opening shared state database {shared_state_db}")
        state_store = _operation_or_exit(
            lambda: SQLiteSharedStateStore(shared_state_db)
        )
        progress.info(
            f"Starting {deployment_plan.substrate} substrate and runtime services",
            visible=True,
        )
        stop_latch = _SignalLatch()
        intent_tracker = (
            _InitialIntentTracker(
                len(parsed_intents),
                progress,
                stop_latch.request_stop,
            )
            if stop_after_intents
            else None
        )
        has_agno_agents = any(
            agent.decision_scenario is None for agent in deployment_plan.agents
        )
        agno_factory = (
            _operation_or_exit(lambda: AgnoAgentFactory(database_path=agno_db))
            if has_agno_agents
            else None
        )
        server_ref: list[IntentServer] = []

        def _on_invocation(record: ContinuousInvocationRecord) -> None:
            if intent_tracker is not None:
                intent_tracker.complete(record)
            if server_ref:
                with suppress(Exception):
                    server_ref[0].publish_invocation_completed(record)

        def _on_runtime_event(event: RuntimeEvent) -> None:
            if server_ref:
                with suppress(Exception):
                    server_ref[0].publish_runtime_event(event)

        def _on_runtime_issue(issue: object) -> None:
            if server_ref:
                with suppress(Exception):
                    server_ref[0].publish_runtime_issue(issue)  # type: ignore[arg-type]

        def _on_audit_event(event: AuditEvent) -> None:
            if server_ref:
                with suppress(Exception):
                    server_ref[0].publish_audit_event(event)

        owner = ExperimentRuntime(
            deployment_plan,
            substrate,
            registries,
            audit=AuditRecorder(
                _ReportingAuditSink(
                    ledger,
                    progress,
                    on_failure=stop_latch.request_stop,
                    on_event=_on_audit_event,
                    stop_on_failure=not keep_alive_on_failure,
                )
            ),
            agent_factory=agno_factory,
            shared_state=state_store,
            ledger=ledger,
            plugins=tuple(
                PluginManifest(group=plugin.group, name=plugin.name)
                for plugin in loaded
            ),
            invocation_listener=_on_invocation,
            runtime_event_listener=_on_runtime_event,
            runtime_issue_listener=_on_runtime_issue,
        )
        with stop_latch:
            run_info = owner.start()
            if evidence is not None:
                evidence.active()
            if reserved_id is not None and run_info.id != reserved_id:
                raise MininetAIError("deployed run ID differs from reserved identity")
            intent_server = IntentServer(
                owner,
                control_dir,
                on_submit=lambda event: progress.info(
                    f"Queued terminal intent {event.event_id} for agent {event.subject}"
                ),
                on_stop_request=stop_latch.request_stop,
                results_dir=artifacts.directory if artifacts is not None else None,
                ledger_db=ledger_db,
            )
            intent_server.__enter__()
            server_ref.append(intent_server)
            _write_owner_ready(
                owner_ready_file,
                {
                    "status": "running",
                    "runId": run_info.id,
                    "substrate": run_info.substrate,
                    "resultsDir": str(artifacts.directory)
                    if artifacts is not None
                    else None,
                    "logFile": str(log_file),
                },
            )
            progress.info(f"Control endpoint: {intent_server.path}", visible=True)
            progress.info(
                f"Run {run_info.id} is active on {run_info.substrate}", visible=True
            )
            for agent_id, intent in parsed_intents:
                event = owner.submit_intent(agent_id, intent)
                progress.info(f"Queued intent {event.event_id} for agent {agent_id}")
                if intent_tracker is not None:
                    intent_tracker.track(event.event_id)
            if intent_tracker is not None:
                intent_tracker.seal()
            if output_format == OutputFormat.TEXT:
                wait_message = (
                    "Stopping after initial intents finish; press Ctrl+C "
                    "to stop sooner."
                    if stop_after_intents
                    else "Press Ctrl+C to stop."
                )
                progress.info(
                    f"Running {run_info.id} on "
                    f"{run_info.substrate}. {wait_message}\n"
                    f"Log: {log_file}",
                    visible=True,
                )
            stop_latch.wait()
    except BaseException as error:
        operation_failed = True
        operation_problem = {
            "code": str(getattr(error, "code", "operation.failed")),
            "reason": str(error) or type(error).__name__,
            "phase": "startup/operation",
            "source": str(log_file),
        }
        progress.error(f"Run {reserved_id} startup/operation failed: {error}")
        if intent_server is None:
            _write_owner_ready(
                owner_ready_file,
                {"status": "failed", "error": str(error) or type(error).__name__},
            )
        error_console.print(
            "Run failed; diagnostic output retained. For storage errors use --results-dir on a private local filesystem supporting SQLite locking."
        )
        if isinstance(error, MininetAIError):
            pending_error = error
        else:
            raise
    finally:
        try:
            if intent_server is not None:
                intent_server.close()
        finally:
            try:
                if owner is not None and owner.state == ExperimentRuntimeState.RUNNING:
                    progress.info(
                        "Stop requested; draining work and tearing down", visible=True
                    )
                    try:
                        report = _operation_or_exit(owner.stop, output_format)
                    except BaseException as error:
                        progress.error(f"Cleanup failed for run {reserved_id}: {error}")
                        raise
                    if report.issues:
                        for issue in report.issues:
                            progress.error(
                                f"Cleanup failed for run {report.run.id}: {issue.code}: {issue.message}"
                            )
                    else:
                        progress.info(
                            f"Run {report.run.id} stopped with "
                            f"{report.continuous.completed} completed and "
                            f"{report.continuous.failed} failed invocations",
                            visible=True,
                        )
            finally:
                try:
                    try:
                        try:
                            if state_store is not None:
                                state_store.close()
                        finally:
                            if ledger is not None:
                                ledger.close()
                    finally:
                        try:
                            if diagnostics is not None:
                                diagnostics.__exit__()
                        finally:
                            progress.close()
                    if evidence is not None:
                        evidence.finish(
                            finalized=owner is not None and owner.writers_stopped,
                            outcome=(
                                "failed"
                                if operation_failed
                                or report is None
                                or report.state == ExperimentRuntimeState.FAILED
                                or report.continuous.failed
                                else "succeeded"
                            ),
                            operation=(
                                report.operation
                                if report is not None and not operation_failed
                                else OperationOutcome.FAILED
                            ),
                            cleanup=(
                                owner.cleanup if owner is not None else CleanupOutcome()
                            ),
                            effects=(
                                pending_error.effects
                                if pending_error is not None
                                else MutationEffects.UNKNOWN
                            ),
                            teardown_error=(
                                owner.teardown_error if owner is not None else None
                            ),
                        )
                        from mininet_ai.inspection import publish_inspection

                        try:
                            print_event(
                                error_console,
                                "INFO",
                                "Run",
                                f"Recorded run ID: {reserved_id}; Results directory: {evidence.directory}",
                            )
                            for message in publish_inspection(
                                evidence,
                                interrupted=getattr(
                                    stop_latch, "interruption_observed", None
                                ),
                                report=report,
                                operation_problem=operation_problem,
                            ):
                                print_event(
                                    error_console,
                                    "WARNING"
                                    if message.startswith("Inspection unavailable:")
                                    else "INFO",
                                    "Run",
                                    message,
                                )
                        except Exception as inspection_error:
                            # A broken diagnostic stream must not introduce an
                            # inspection-only exit rule or mask original errors.
                            with suppress(Exception):
                                print_event(
                                    error_console,
                                    "WARNING",
                                    "Run",
                                    f"Inspection unavailable: summary.md, summary.json, evidence/ledger.json: {inspection_error}; sources: {evidence.metadata.sources}",
                                )
                finally:
                    if evidence is not None:
                        evidence.close()
    if pending_error is not None:
        # Report only after teardown, so cleanup evidence is the final outcome,
        # not the default uncertainty at the instant the operation failed.
        pending_error.with_cleanup(
            owner.cleanup if owner is not None else CleanupOutcome(),
            teardown_error=owner.teardown_error if owner is not None else None,
        )

        def failed_operation():
            assert pending_error is not None
            raise pending_error

        _operation_or_exit(failed_operation, output_format)
    if report is None:
        return
    if output_format == OutputFormat.JSON:
        _print_json(report)
    else:
        released = (
            len(report.teardown.released_resources)
            if report.teardown is not None
            else 0
        )
        console.print(
            f"{'Stopped' if report.cleanup.verified else 'Unresolved'} {report.run.id}; operation: {report.operation.value}; cleanup: {report.cleanup.status.value}; "
            f"{report.continuous.completed} invocations, "
            f"released {released} resources"
        )
        _print_cleanup(report.cleanup)
        if report.teardown_error is not None:
            console.print(
                f"Teardown operation: {report.teardown_error.operation.value}; effects: {report.teardown_error.effects.value}"
            )
    if report.state == ExperimentRuntimeState.FAILED or report.continuous.failed > 0:
        raise typer.Exit(code=1)


@dataclass(frozen=True)
class _ResolvedSubstrateTarget:
    run_id: str
    substrate: str
    runtime: SubstrateRuntime | None = None
    live_inspection: RunInspection | None = None


def _raise_control_error(message: str, code: str) -> None:
    raise IntentControlError(message, code=code)


def _print_ambiguous_runs_table(active: list[RunInspection]) -> None:
    error_console.print(
        "[bold yellow]Multiple active runs found; specify a run ID:[/bold yellow]"
    )
    table = Table("Run ID", "Experiment", "Substrate", "Started")
    for item in active:
        table.add_row(
            item.run.id,
            item.experiment_name,
            item.run.substrate,
            item.run.started_at.isoformat(),
        )
    error_console.print(table)


def _resolve_active_inspection(
    control_dir: Path | None,
    *,
    output_format: OutputFormat = OutputFormat.TEXT,
    start_hint: str = "mininet-ai run <experiment.yaml>",
) -> RunInspection:
    client = _operation_or_exit(lambda: IntentClient(control_dir), output_format)
    active = client.list_active_runs()
    if not active:
        message = (
            f"No active Mininet-AI runs found in {client.directory}; "
            f"start one with '{start_hint}'"
        )
        if output_format == OutputFormat.JSON:
            _operation_or_exit(
                lambda: _raise_control_error(message, "runtime.control.no-active-run"),
                output_format,
            )
        error_console.print(f"[bold red]Error:[/bold red] {message}")
        raise typer.Exit(code=1)
    if len(active) > 1:
        if output_format == OutputFormat.JSON:
            ids = ", ".join(item.run.id for item in active)
            _operation_or_exit(
                lambda: _raise_control_error(
                    f"Multiple active Mininet-AI runs found ({ids}); specify a run ID",
                    "runtime.control.ambiguous-run",
                ),
                output_format,
            )
        _print_ambiguous_runs_table(active)
        raise typer.Exit(code=1)
    return active[0]


def _resolve_substrate_target(
    run_id: str | None,
    *,
    substrate: str | None,
    control_dir: Path | None,
    output_format: OutputFormat = OutputFormat.TEXT,
) -> _ResolvedSubstrateTarget:
    if run_id is not None:
        live: RunInspection | None = None
        if substrate is None:
            with suppress(IntentControlError):
                live = IntentClient(control_dir).inspect(run_id, timeout_seconds=1.0)
            effective_substrate = (
                live.run.substrate if live is not None else "mininet-ovs"
            )
        else:
            effective_substrate = substrate
        return _ResolvedSubstrateTarget(
            run_id=run_id,
            substrate=effective_substrate,
            live_inspection=live,
        )

    client = _operation_or_exit(lambda: IntentClient(control_dir), output_format)
    active = client.list_active_runs()
    if substrate is not None:
        active = [item for item in active if item.run.substrate == substrate]
    if len(active) == 1:
        return _ResolvedSubstrateTarget(
            run_id=active[0].run.id,
            substrate=active[0].run.substrate,
            live_inspection=active[0],
        )
    if len(active) > 1:
        if output_format == OutputFormat.JSON:
            ids = ", ".join(item.run.id for item in active)
            _operation_or_exit(
                lambda: _raise_control_error(
                    f"Multiple active Mininet-AI runs found ({ids}); specify a run ID",
                    "runtime.control.ambiguous-run",
                ),
                output_format,
            )
        _print_ambiguous_runs_table(active)
        raise typer.Exit(code=1)

    if substrate in (None, "mininet-ovs"):
        candidate_substrate = substrate or "mininet-ovs"
        candidate_runtime = _runtime_or_exit(candidate_substrate)
        if isinstance(candidate_runtime, PersistedRunRuntime):
            persisted = _operation_or_exit(
                candidate_runtime.persisted_active_run, output_format
            )
            if persisted is not None:
                return _ResolvedSubstrateTarget(
                    run_id=persisted.id,
                    substrate=candidate_substrate,
                    runtime=candidate_runtime,
                )

    message = (
        f"No active Mininet-AI runs found in {client.directory}; "
        "start one with 'mininet-ai run <experiment.yaml>'"
    )
    if output_format == OutputFormat.JSON:
        _operation_or_exit(
            lambda: _raise_control_error(message, "runtime.control.no-active-run"),
            output_format,
        )
    error_console.print(f"[bold red]Error:[/bold red] {message}")
    raise typer.Exit(code=1)


def _snapshot_for_target(
    target: _ResolvedSubstrateTarget,
    *,
    control_dir: Path | None,
    output_format: OutputFormat = OutputFormat.TEXT,
) -> RuntimeSnapshot:
    runtime = target.runtime or _runtime_or_exit(target.substrate)

    def inspect_target() -> RuntimeSnapshot:
        try:
            return runtime.inspect(target.run_id)
        except RuntimeOperationError as error:
            if error.code != "runtime.run.unknown":
                raise
            live = target.live_inspection
            if live is None:
                with suppress(IntentControlError):
                    live = IntentClient(control_dir).inspect(
                        target.run_id, timeout_seconds=1.0
                    )
            if live is not None and live.run.substrate == target.substrate:
                return RuntimeSnapshot(
                    run=live.run,
                    observed_at=datetime.now(UTC),
                    resources=live.resources,
                )
            raise

    return _operation_or_exit(inspect_target, output_format)


@app.command("export")
def export_results(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Finalized run identity (required unless --latest is passed)."
        ),
    ] = None,
    *,
    latest: Annotated[
        bool,
        typer.Option(
            "--latest",
            help="Export the most recently recorded run in --artifact-root.",
        ),
    ] = False,
    destination: Annotated[
        Path, typer.Option(help="Exact new bundle directory; parent must exist.")
    ],
    artifact_root: Annotated[
        Path | None,
        typer.Option(
            help="Source storage root; defaults to effective-user local state."
        ),
    ] = None,
    acknowledge_sensitive_data: Annotated[
        bool,
        typer.Option(
            help="Acknowledge that shared results are not sanitized and may expose sensitive data."
        ),
    ] = False,
) -> None:
    """Export finalized managed evidence as host-readable JSON, logs and artifacts."""
    if run_id is not None and latest:
        raise typer.BadParameter("cannot combine RUN_ID with --latest")
    if run_id is None and not latest:
        raise typer.BadParameter("provide RUN_ID or pass --latest")
    if not acknowledge_sensitive_data:
        raise typer.BadParameter(
            "export requires --acknowledge-sensitive-data; evidence is not sanitized"
        )
    root = artifact_root or default_artifact_root()
    selected_run_id = (
        run_id
        if run_id is not None
        else _operation_or_exit(lambda: resolve_latest_run(root))
    )
    if latest:
        error_console.print(f"Selected latest run: {selected_run_id}")
    complete = _operation_or_exit(
        lambda: export_managed(root, selected_run_id, destination)
    )
    console.print(f"Exported: {destination.absolute()}")
    if not complete:
        error_console.print(
            "Warning: export complete, but experiment evidence is incomplete; see manifest.json"
        )


@app.command("export-offline")
def export_offline_results(
    run_id: Annotated[
        str, typer.Argument(help="Run identity to filter from prepared snapshots.")
    ],
    destination: Annotated[
        Path, typer.Option(help="Exact new bundle directory; parent must exist.")
    ],
    ledger_db: Annotated[
        Path | None, typer.Option(help="Private, consistent offline ledger snapshot.")
    ] = None,
    shared_state_db: Annotated[
        Path | None,
        typer.Option(help="Private, consistent offline shared-state snapshot."),
    ] = None,
    log_file: Annotated[
        Path | None, typer.Option(help="Private offline run log.")
    ] = None,
    artifacts_dir: Annotated[
        Path | None, typer.Option(help="Private offline artifact directory.")
    ] = None,
    acknowledge_sensitive_data: Annotated[
        bool,
        typer.Option(
            help="Acknowledge that exported evidence is sensitive and not sanitized."
        ),
    ] = False,
    acknowledge_offline_consistency: Annotated[
        bool,
        typer.Option(
            help="Take responsibility for stopping writers and preparing consistent private snapshots."
        ),
    ] = False,
) -> None:
    """Export operator-prepared offline snapshots, not a force-live export."""
    if not acknowledge_sensitive_data or not acknowledge_offline_consistency:
        raise typer.BadParameter(
            "offline export requires --acknowledge-sensitive-data and --acknowledge-offline-consistency"
        )
    sources = {
        role: path
        for role, path in {
            "ledger": ledger_db,
            "shared_state": shared_state_db,
            "log": log_file,
            "artifacts": artifacts_dir,
        }.items()
        if path is not None
    }
    complete = _operation_or_exit(lambda: export_offline(run_id, sources, destination))
    console.print(f"Exported offline snapshots: {destination.absolute()}")
    if not complete:
        error_console.print(
            "Warning: export complete, but experiment evidence is incomplete; see manifest.json"
        )


@app.command()
def status(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Substrate run identifier (auto-detected if omitted and unique)."
        ),
    ] = None,
    substrate: Annotated[
        str | None,
        typer.Option(
            "--substrate",
            help="Runtime adapter name (auto-detected from active run; defaults to mininet-ovs).",
        ),
    ] = None,
    control_dir: Annotated[
        Path | None,
        typer.Option("--control-dir", help="The owner's private control directory."),
    ] = DEFAULT_CONTROL_DIRECTORY,
    output_format: Annotated[
        OutputFormat, typer.Option("--format", "-f", help="Output format.")
    ] = OutputFormat.TEXT,
) -> None:
    """Show lifecycle state for a substrate run."""

    target = _resolve_substrate_target(
        run_id,
        substrate=substrate,
        control_dir=control_dir,
        output_format=output_format,
    )
    snapshot = _snapshot_for_target(
        target,
        control_dir=control_dir,
        output_format=output_format,
    )
    info = snapshot.run
    if output_format == OutputFormat.JSON:
        _print_json(snapshot)
    else:
        console.print(f"[bold]{info.id}[/bold]")
        console.print(f"Substrate: {info.substrate}")
        console.print(f"State: {info.state.value}")
        console.print(f"Operation: {info.operation.value}")
        _print_cleanup(info.cleanup)
        console.print(f"Plan digest: {info.plan_digest}")
        console.print(f"Started: {info.started_at.isoformat()}")
        if info.stopped_at is not None:
            console.print(f"Stopped: {info.stopped_at.isoformat()}")
        if info.issue is not None:
            console.print(f"Issue: {info.issue.code}: {info.issue.message}")
    if info.state.value == "failed" or (
        info.state.value == "stopped"
        and (not info.cleanup.verified or info.operation != OperationOutcome.SUCCEEDED)
    ):
        raise typer.Exit(code=1)


def _print_cleanup(cleanup: CleanupOutcome) -> None:
    console.print(f"Cleanup: {cleanup.status.value}")
    if cleanup.remaining_resources:
        console.print(f"Remaining resources: {', '.join(cleanup.remaining_resources)}")
    if cleanup.unknown_resources:
        console.print(f"Unknown resources: {', '.join(cleanup.unknown_resources)}")
    for gap in cleanup.evidence_gaps:
        console.print(f"Evidence gap: {gap}")
    if not cleanup.verified:
        console.print(
            "Inspect run status; seek administrator help for unresolved resources. No trusted recovery authority is provided by legacy cleanup."
        )


@app.command()
def topology(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Substrate run identifier (auto-detected if omitted and unique)."
        ),
    ] = None,
    substrate: Annotated[
        str | None,
        typer.Option(
            "--substrate",
            help="Runtime adapter name (auto-detected from active run; defaults to mininet-ovs).",
        ),
    ] = None,
    control_dir: Annotated[
        Path | None,
        typer.Option("--control-dir", help="The owner's private control directory."),
    ] = DEFAULT_CONTROL_DIRECTORY,
    output_format: Annotated[
        OutputFormat, typer.Option("--format", "-f", help="Output format.")
    ] = OutputFormat.TEXT,
) -> None:
    """Show the normalized resource graph for a substrate run."""

    target = _resolve_substrate_target(
        run_id,
        substrate=substrate,
        control_dir=control_dir,
        output_format=output_format,
    )
    snapshot = _snapshot_for_target(
        target,
        control_dir=control_dir,
        output_format=output_format,
    )
    if output_format == OutputFormat.JSON:
        _print_json(snapshot)
        return
    table = Table("Resource", "Kind", "State", "Parent")
    for resource in snapshot.resources:
        table.add_row(
            resource.name,
            resource.kind.value,
            resource.state.value,
            str(resource.attributes.get("parent") or "—"),
        )
    console.print(table)


@app.command()
def stop(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Substrate run identifier (auto-detected if omitted and unique)."
        ),
    ] = None,
    substrate: Annotated[
        str | None,
        typer.Option(
            "--substrate",
            help="Runtime adapter name (auto-detected from active run; defaults to mininet-ovs).",
        ),
    ] = None,
    control_dir: Annotated[
        Path | None,
        typer.Option("--control-dir", help="The owner's private control directory."),
    ] = DEFAULT_CONTROL_DIRECTORY,
    timeout_seconds: Annotated[
        float,
        typer.Option(
            "--timeout",
            min=0.001,
            help="Maximum seconds to wait for owner teardown.",
        ),
    ] = 30,
    output_format: Annotated[
        OutputFormat, typer.Option("--format", "-f", help="Output format.")
    ] = OutputFormat.TEXT,
) -> None:
    """Stop an owned run, recovering it first if the owner has exited."""

    target = _resolve_substrate_target(
        run_id,
        substrate=substrate,
        control_dir=control_dir,
        output_format=output_format,
    )
    resolved_run_id = target.run_id
    runtime = target.runtime or _runtime_or_exit(target.substrate)
    if isinstance(runtime, ExternallyStoppableRuntime):
        result = _operation_or_exit(
            lambda: runtime.request_stop(
                resolved_run_id,
                timeout_seconds=timeout_seconds,
            ),
            output_format,
        )
    else:
        live_inspection = target.live_inspection
        client: IntentClient | None = None
        if live_inspection is None:
            with suppress(IntentControlError):
                client = IntentClient(control_dir)
                live_inspection = client.inspect(resolved_run_id, timeout_seconds=1.0)
        else:
            client = _operation_or_exit(
                lambda: IntentClient(control_dir), output_format
            )
        if live_inspection is not None and client is not None:
            active_client = client
            _operation_or_exit(
                lambda: active_client.control(
                    resolved_run_id, "stop", timeout_seconds=5.0
                ),
                output_format,
            )
            deadline = monotonic() + timeout_seconds
            stopped = False
            while monotonic() < deadline:
                try:
                    active_client.inspect(resolved_run_id, timeout_seconds=0.5)
                except IntentControlError:
                    stopped = True
                    break
                time.sleep(0.1)
            if not stopped:
                error_console.print(
                    f"[bold red]Error:[/bold red] timed out waiting {timeout_seconds:.0f}s "
                    f"for run {resolved_run_id!r} to stop"
                )
                raise typer.Exit(code=1)
            if output_format == OutputFormat.JSON:
                console.print_json(
                    json.dumps(
                        {
                            "runId": resolved_run_id,
                            "substrate": live_inspection.run.substrate,
                            "operation": "succeeded",
                            "state": "stopped",
                        }
                    )
                )
            else:
                console.print(f"Run {resolved_run_id}; stop operation: succeeded")
            return
        result = _operation_or_exit(
            lambda: runtime.teardown(resolved_run_id), output_format
        )
    if output_format == OutputFormat.JSON:
        _print_json(result)
    else:
        console.print(f"Run {result.run.id}; stop operation: {result.operation.value}")
        _print_cleanup(result.cleanup)
    if not result.succeeded:
        raise typer.Exit(code=1)


@app.command("console")
def console_command(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Running experiment identifier (auto-detected if omitted and unique)."
        ),
    ] = None,
    control_dir: Annotated[
        Path | None,
        typer.Option("--control-dir", help="The owner's private control directory."),
    ] = DEFAULT_CONTROL_DIRECTORY,
    events: Annotated[
        EventFilterMode,
        typer.Option(
            "--events",
            help="Initial background event filter (important, quiet, all).",
        ),
    ] = EventFilterMode.IMPORTANT,
) -> None:
    """Attach the interactive OpenCode-style console to a live experiment run."""

    if run_id is None:
        inspection = _resolve_active_inspection(
            control_dir,
            start_hint="mininet-ai run <experiment.yaml> -i",
        )
    else:
        inspection = _operation_or_exit(
            lambda: IntentClient(control_dir).inspect(run_id)
        )

    from mininet_ai.console import run_console_app

    action = run_console_app(
        inspection,
        control_dir=control_dir,
        initial_filter=events,
    )
    _print_console_exit_summary(action)


@app.command(cls=StorageCommand)
def invoke(
    target_or_run_id: Annotated[
        str,
        typer.Argument(
            metavar="AGENT_ID|RUN_ID",
            help="Compiled agent instance identifier (or RUN_ID when followed by AGENT_ID; active run is auto-detected when RUN_ID is omitted).",
        ),
    ],
    agent_id: Annotated[
        str | None,
        typer.Argument(
            help="Compiled agent instance identifier when RUN_ID is explicitly provided."
        ),
    ] = None,
    *,
    intent: Annotated[
        str,
        typer.Option(
            "--intent", "-i", help="Manual intent to queue in the foreground owner."
        ),
    ],
    control_dir: Annotated[
        Path | None,
        typer.Option(
            "--control-dir", help="The foreground owner's private control directory."
        ),
    ] = DEFAULT_CONTROL_DIRECTORY,
    timeout_seconds: Annotated[
        float,
        typer.Option(
            "--timeout",
            min=0.001,
            help="Seconds to wait for intent acceptance, not completion.",
        ),
    ] = 5,
    audit_log: Annotated[
        Path | None,
        typer.Option("--audit-log", help="Deprecated: audit is recorded by the owner."),
    ] = None,
    discover: Annotated[
        bool,
        typer.Option("--discover-plugins", help="Deprecated: discover plugins on run."),
    ] = False,
    output_format: Annotated[
        OutputFormat, typer.Option("--format", "-f", help="Accepted event format.")
    ] = OutputFormat.TEXT,
) -> None:
    """Queue an intent in an already-running owner, including from another terminal."""

    if audit_log is not None or discover:
        error_console.print(
            "[yellow]Deprecated invoke configuration options are ignored; "
            "the foreground owner uses the databases, audit, and plugins configured on run.[/yellow]"
        )
    if agent_id is not None:
        resolved_run_id = target_or_run_id
        resolved_agent_id = agent_id
    else:
        inspection = _resolve_active_inspection(
            control_dir,
            output_format=output_format,
        )
        resolved_run_id = inspection.run.id
        compiled_agents = {item.id for item in inspection.agents}
        if (
            target_or_run_id == resolved_run_id
            and target_or_run_id not in compiled_agents
        ):
            raise typer.BadParameter(
                f"missing AGENT_ID after run ID {target_or_run_id!r}; "
                "usage: mininet-ai invoke [RUN_ID] AGENT_ID --intent TEXT"
            )
        resolved_agent_id = target_or_run_id
    event = _operation_or_exit(
        lambda: IntentClient(control_dir).submit(
            resolved_run_id,
            resolved_agent_id,
            intent,
            timeout_seconds=timeout_seconds,
        )
    )
    if output_format == OutputFormat.JSON:
        _print_json(event)
    else:
        console.print(
            f"[green]Queued[/green] {event.event_id} for {resolved_agent_id}; "
            "follow the owner's run log for results"
        )


@app.command()
def agents(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Running substrate identifier (auto-detected if omitted and unique)."
        ),
    ] = None,
    control_dir: Annotated[
        Path | None,
        typer.Option(
            "--control-dir", help="The foreground owner's private control directory."
        ),
    ] = DEFAULT_CONTROL_DIRECTORY,
    timeout_seconds: Annotated[
        float,
        typer.Option(
            "--timeout", min=0.001, help="Seconds to wait for agent discovery."
        ),
    ] = 5,
    output_format: Annotated[
        OutputFormat, typer.Option("--format", "-f", help="Agent discovery format.")
    ] = OutputFormat.TEXT,
) -> None:
    """List live owner agent IDs and whether they accept manual intents."""
    resolved_run_id = (
        run_id
        if run_id is not None
        else _resolve_active_inspection(control_dir, output_format=output_format).run.id
    )
    description = _operation_or_exit(
        lambda: IntentClient(control_dir).describe(
            resolved_run_id, timeout_seconds=timeout_seconds
        )
    )
    if output_format == OutputFormat.JSON:
        _print_json(description)
        return
    console.print(f"[bold]{description.run_id}[/bold]")
    console.print(f"Plan digest: {description.plan_digest}")
    table = Table("Agent", "Manual intents")
    for agent_id in description.agents:
        table.add_row(
            agent_id, "yes" if agent_id in description.manual_agents else "no"
        )
    console.print(table)


@app.command("schema")
def print_schema(
    name: Annotated[
        SchemaName, typer.Argument(help="Schema to print.")
    ] = SchemaName.EXPERIMENT,
) -> None:
    """Print a JSON Schema for a current public document."""

    models = {
        SchemaName.EXPERIMENT: Experiment,
        SchemaName.AGENT_BLUEPRINT: AgentBlueprint,
        SchemaName.CAPABILITY: CapabilityDefinition,
        SchemaName.DEPLOYMENT_PLAN: DeploymentPlan,
        SchemaName.RUNTIME_EVENT: RuntimeEvent,
        SchemaName.COORDINATION_MESSAGE: CoordinationMessage,
        SchemaName.COORDINATION_OUTCOME: CoordinationOutcome,
    }
    console.print_json(json.dumps(models[name].model_json_schema(by_alias=True)))


if __name__ == "__main__":
    app()
