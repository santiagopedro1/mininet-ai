"""Private, bounded local intent submission and live control for a run owner."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import socket
import stat
import struct
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import Field, TypeAdapter, ValidationError

from mininet_ai.errors import MininetAIError
from mininet_ai.runtime.contracts import (
    AgentLifecycleState,
    ContinuousInvocationRecord,
    ContinuousRuntimeIssue,
    RuntimeEvent,
)
from mininet_ai.sdk import ExecutionCatalog, SharedStateEntry
from mininet_ai.specification.models import StrictModel
from mininet_ai.storage import (
    PrivateStoragePathError,
    check_private_directory,
    open_private_directory,
)
from mininet_ai.substrates import LiveResource, RunInfo

if TYPE_CHECKING:
    from mininet_ai.audit import AuditEvent
    from mininet_ai.experiment import ExperimentRuntime

DEFAULT_CONTROL_DIRECTORY = None
_MAX_MESSAGE_BYTES = 65_536
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_SUBSCRIBER_QUEUE_MAXSIZE = 512


class IntentControlError(MininetAIError):
    def __init__(self, message: str, *, code: str = "runtime.control.failed") -> None:
        super().__init__(message)
        self.code = code


class _IntentRequest(StrictModel):
    kind: Literal["submit"] = "submit"
    run_id: str = Field(alias="runId", min_length=1, max_length=256)
    plan_digest: str | None = Field(
        default=None, alias="planDigest", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    agent_id: str = Field(alias="agentId", min_length=1, max_length=512)
    intent: str = Field(min_length=1, max_length=8192)


class _DescribeRequest(StrictModel):
    kind: Literal["describe"] = "describe"
    run_id: str = Field(alias="runId", min_length=1, max_length=256)


class _InspectRequest(StrictModel):
    kind: Literal["inspect"] = "inspect"
    run_id: str | None = Field(
        default=None, alias="runId", min_length=1, max_length=256
    )


class _ControlRequest(StrictModel):
    kind: Literal["control"] = "control"
    run_id: str = Field(alias="runId", min_length=1, max_length=256)
    action: Literal["pause", "resume", "cancel", "stop"]
    agent_id: str | None = Field(
        default=None, alias="agentId", min_length=1, max_length=512
    )


class _SubscribeRequest(StrictModel):
    kind: Literal["subscribe"] = "subscribe"
    run_id: str = Field(alias="runId", min_length=1, max_length=256)


class RunDescription(StrictModel):
    """Live owner's identity and compiled manual-intent destinations."""

    run_id: str = Field(alias="runId", min_length=1, max_length=256)
    plan_digest: str = Field(alias="planDigest", pattern=r"^sha256:[0-9a-f]{64}$")
    agents: tuple[str, ...]
    manual_agents: tuple[str, ...] = Field(alias="manualAgents")


class AgentSummary(StrictModel):
    """Live summary of one compiled agent instance."""

    id: str = Field(min_length=1)
    blueprint: str = Field(min_length=1)
    execution_kind: Literal["agno", "bounded-decision"] = Field(alias="executionKind")
    model_provider: str | None = Field(default=None, alias="modelProvider")
    model_name: str | None = Field(default=None, alias="modelName")
    triggers: tuple[str, ...] = ()
    accepts_manual_intent: bool = Field(alias="acceptsManualIntent")
    state: AgentLifecycleState


class RunInspection(StrictModel):
    """Full live read-only snapshot of an active run owner."""

    run: RunInfo
    experiment_name: str = Field(alias="experimentName", min_length=1)
    plan_digest: str = Field(alias="planDigest", pattern=r"^sha256:[0-9a-f]{64}$")
    coordination_mode: str = Field(alias="coordinationMode", min_length=1)
    entry_agent_id: str | None = Field(default=None, alias="entryAgentId")
    agents: tuple[AgentSummary, ...] = ()
    resources: tuple[LiveResource, ...] = ()
    shared_state: dict[str, dict[str, SharedStateEntry]] = Field(
        default_factory=dict, alias="sharedState"
    )
    results_dir: str | None = Field(default=None, alias="resultsDir")
    ledger_db: str | None = Field(default=None, alias="ledgerDb")


_REQUEST = TypeAdapter(
    Annotated[
        _IntentRequest
        | _DescribeRequest
        | _InspectRequest
        | _ControlRequest
        | _SubscribeRequest,
        Field(discriminator="kind"),
    ]
)


def _socket_path(directory: Path, run_id: str) -> Path:
    name = hashlib.sha256(run_id.encode()).hexdigest()[:24]
    return directory.absolute() / name / "control.sock"


def resolve_control_directory(directory: Path | None = None) -> Path:
    """Resolve at execution time; never fall back from invalid XDG configuration."""
    if directory is not None:
        return directory.absolute()
    uid = os.geteuid()
    if uid == 0:
        return Path("/run/mininet-ai/control")
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg is not None:
        parent = Path(xdg)
        if not parent.is_absolute():
            raise IntentControlError(
                "XDG_RUNTIME_DIR must be an absolute private directory"
            )
        try:
            _private_directory(parent, create=False)
        except (OSError, IntentControlError) as error:
            raise IntentControlError(
                f"invalid XDG_RUNTIME_DIR {parent}: {error}; fix or unset XDG_RUNTIME_DIR"
            ) from error
        return parent / "mininet-ai/control"
    return Path(f"/tmp/mininet-ai-{uid}/control")


def _private_directory(directory: Path, *, create: bool) -> None:
    descriptor = _open_control_directory(directory, create=create)
    os.close(descriptor)


def _open_control_directory(
    directory: Path,
    *,
    create: bool,
    private_levels: int = 1,
) -> int:
    try:
        return open_private_directory(
            directory, create=create, private_levels=private_levels
        )
    except PrivateStoragePathError as error:
        raise IntentControlError(
            f"control {error}", code="runtime.control.permissions"
        ) from error


def _check_directory(metadata: os.stat_result, directory: Path) -> None:
    try:
        check_private_directory(metadata, directory)
    except PrivateStoragePathError as error:
        raise IntentControlError(
            f"control {error}", code="runtime.control.permissions"
        ) from error


def _check_socket_length(path: Path) -> None:
    if len(os.fsencode(path)) >= 108:
        raise IntentControlError(
            f"control socket path is too long: {path}; use a shorter absolute --control-dir"
        )


def _receive(
    connection: socket.socket,
    *,
    deadline: float,
    max_bytes: int = _MAX_MESSAGE_BYTES,
) -> bytes:
    data = bytearray()
    while len(data) <= max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("control request deadline exceeded")
        connection.settimeout(remaining)
        chunk = connection.recv(min(4096, max_bytes + 1 - len(data)))
        if not chunk:
            raise IntentControlError(
                "control connection closed before a complete response"
            )
        data.extend(chunk)
        if len(data) > max_bytes:
            break
        if b"\n" in chunk:
            return bytes(data).split(b"\n", 1)[0]
    raise IntentControlError(f"control message exceeds {max_bytes} bytes")


def _send(
    connection: socket.socket,
    payload: Mapping[str, object],
    *,
    max_bytes: int = _MAX_RESPONSE_BYTES,
) -> None:
    data = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
    )
    if len(data) > max_bytes:
        raise IntentControlError(f"control message exceeds {max_bytes} bytes")
    connection.sendall(data)


def _resolve_entry_agent_id(owner: ExperimentRuntime) -> str | None:
    plan = owner.plan
    manual_ids = owner.manual_agent_ids
    mode = plan.coordination.mode.value
    if mode in {"centralized", "hierarchical"} and plan.coordination.edges:
        targets = {
            edge.target
            for edge in plan.coordination.edges
            if edge.relationship in {"coordinates", "parent"}
        }
        sources = {
            edge.source
            for edge in plan.coordination.edges
            if edge.relationship in {"coordinates", "parent"}
        }
        roots = [agent.id for agent in plan.agents if agent.id in sources - targets]
        for root in roots:
            if root in manual_ids:
                return root
        if roots:
            return roots[0]
    if len(manual_ids) == 1:
        return manual_ids[0]
    return manual_ids[0] if manual_ids else None


def _build_run_inspection(
    owner: ExperimentRuntime,
    *,
    results_dir: Path | None,
    ledger_db: Path | None,
) -> RunInspection:
    plan = owner.plan
    run = owner.run
    states = owner.agent_states()
    manual_set = set(owner.manual_agent_ids)
    try:
        catalog = ExecutionCatalog(plan)
    except Exception:
        catalog = None

    agent_summaries: list[AgentSummary] = []
    for agent in plan.agents:
        model_provider: str | None = None
        model_name: str | None = None
        if catalog is not None:
            try:
                definition = catalog.resolve(agent.id)
                model = definition.blueprint.model
                if model is not None:
                    provider = getattr(model, "provider", None)
                    name = getattr(model, "name", None)
                    if isinstance(provider, str) and provider:
                        model_provider = provider
                    if isinstance(name, str) and name:
                        model_name = name
            except Exception:
                logging.getLogger(__name__).debug(
                    "could not resolve model metadata for agent %s",
                    agent.id,
                    exc_info=True,
                )
        agent_summaries.append(
            AgentSummary(
                id=agent.id,
                blueprint=agent.blueprint,
                executionKind=(
                    "bounded-decision"
                    if agent.decision_scenario is not None
                    else "agno"
                ),
                modelProvider=model_provider,
                modelName=model_name,
                triggers=tuple(trigger.type for trigger in agent.triggers),
                acceptsManualIntent=agent.id in manual_set,
                state=states.get(agent.id, AgentLifecycleState.STOPPED),
            )
        )

    try:
        snapshot = owner.live_topology()
        resources = snapshot.resources
        live_run = snapshot.run
    except Exception:
        resources = ()
        live_run = run

    try:
        shared_state = owner.live_shared_state()
    except Exception:
        shared_state = {}

    return RunInspection(
        run=live_run,
        experimentName=plan.metadata.name,
        planDigest=run.plan_digest,
        coordinationMode=plan.coordination.mode.value,
        entryAgentId=_resolve_entry_agent_id(owner),
        agents=tuple(agent_summaries),
        resources=resources,
        sharedState=shared_state,
        resultsDir=str(results_dir.absolute()) if results_dir is not None else None,
        ledgerDb=str(ledger_db.absolute()) if ledger_db is not None else None,
    )


class IntentServer:
    """Accept intents, inspection, control, and live event streams for one owner."""

    def __init__(
        self,
        owner: ExperimentRuntime,
        directory: Path | None = None,
        *,
        on_submit: Callable[[RuntimeEvent], None] | None = None,
        on_stop_request: Callable[[], None] | None = None,
        results_dir: Path | None = None,
        ledger_db: Path | None = None,
    ) -> None:
        self._owner = owner
        self._directory = resolve_control_directory(directory)
        self._on_submit = on_submit
        self._on_stop_request = on_stop_request
        self._results_dir = results_dir
        self._ledger_db = ledger_db
        self._stop = Event()
        self._socket: socket.socket | None = None
        self._thread: Thread | None = None
        self._path: Path | None = None
        self._identity: tuple[int, int] | None = None
        self._base_fd: int | None = None
        self._run_fd: int | None = None
        self._run_name: str | None = None
        self._run_identity: tuple[int, int] | None = None
        self._connection_lock = Lock()
        self._active_connections: set[socket.socket] = set()
        self._client_threads: set[Thread] = set()
        self._subscribers_lock = Lock()
        self._subscribers: dict[socket.socket, queue.Queue[dict[str, Any] | None]] = {}

    def __enter__(self) -> Self:
        try:
            path = _socket_path(self._directory, self._owner.run.id)
            _check_socket_length(path)
            self._base_fd = _open_control_directory(
                self._directory,
                create=True,
            )
            # Exclusive claim: even stale or colliding endpoints are never adopted.
            os.mkdir(path.parent.name, 0o700, dir_fd=self._base_fd)
            self._run_name = path.parent.name
            metadata = os.stat(
                self._run_name, dir_fd=self._base_fd, follow_symlinks=False
            )
            self._run_identity = (metadata.st_dev, metadata.st_ino)
            self._run_fd = os.open(
                self._run_name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=self._base_fd,
            )
            metadata = os.fstat(self._run_fd)
            if (metadata.st_dev, metadata.st_ino) != self._run_identity:
                raise IntentControlError("control run directory changed during setup")
            _check_directory(metadata, path.parent)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._socket = listener
            listener.bind(f"/proc/self/fd/{self._run_fd}/control.sock")
            self._path = path
            metadata = os.stat(
                "control.sock", dir_fd=self._run_fd, follow_symlinks=False
            )
            self._identity = (metadata.st_dev, metadata.st_ino)
            os.chmod("control.sock", 0o600, dir_fd=self._run_fd, follow_symlinks=False)
            listener.listen(16)
            listener.settimeout(0.1)
            thread = Thread(target=self._serve, name="mininet-ai-intents", daemon=True)
            thread.start()
            self._thread = thread
            return self
        except BaseException as error:
            self.close()
            if not isinstance(error, Exception) or isinstance(
                error, IntentControlError
            ):
                raise
            raise IntentControlError(
                f"could not open intent endpoint in {self._directory}: {error}"
            ) from error

    def __exit__(self, *error: object) -> None:
        self.close()

    @property
    def path(self) -> Path | None:
        return self._path

    def publish_stream_event(self, payload: Mapping[str, Any]) -> None:
        """Non-blocking fan-out to live subscribers; drops slow clients."""
        frame = dict(payload)
        evicted: list[socket.socket] = []
        with self._subscribers_lock:
            for conn, sub_queue in list(self._subscribers.items()):
                try:
                    sub_queue.put_nowait(frame)
                except queue.Full:
                    self._subscribers.pop(conn, None)
                    evicted.append(conn)
        for conn in evicted:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def publish_runtime_event(self, event: RuntimeEvent) -> None:
        self.publish_stream_event(
            {
                "stream": "runtime_event",
                "event": event.model_dump(mode="json", by_alias=True),
            }
        )

    def publish_audit_event(self, event: AuditEvent) -> None:
        self.publish_stream_event(
            {
                "stream": "audit_event",
                "event": event.model_dump(mode="json", by_alias=True),
            }
        )

    def publish_invocation_completed(self, record: ContinuousInvocationRecord) -> None:
        self.publish_stream_event(
            {
                "stream": "invocation_completed",
                "record": record.model_dump(mode="json", by_alias=True),
            }
        )

    def publish_runtime_issue(self, issue: ContinuousRuntimeIssue) -> None:
        self.publish_stream_event(
            {
                "stream": "runtime_issue",
                "issue": issue.model_dump(mode="json", by_alias=True),
            }
        )

    def publish_lifecycle(
        self,
        state: str,
        *,
        agent_id: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> None:
        frame: dict[str, Any] = {"stream": "lifecycle", "state": state}
        if agent_id is not None:
            frame["agentId"] = agent_id
        if summary is not None:
            frame["summary"] = dict(summary)
        self.publish_stream_event(frame)

    def close(self) -> None:
        already_stopped = self._stop.is_set()
        self._stop.set()
        if not already_stopped:
            with self._subscribers_lock:
                sub_items = list(self._subscribers.items())
            for conn, sub_queue in sub_items:
                try:
                    sub_queue.put_nowait(None)
                except queue.Full:
                    pass
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        with self._connection_lock:
            connections = list(self._active_connections)
            client_threads = list(self._client_threads)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        for thread in client_threads:
            thread.join(timeout=1)
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        if self._path is not None:
            try:
                metadata = os.stat(
                    "control.sock", dir_fd=self._run_fd, follow_symlinks=False
                )
                if (metadata.st_dev, metadata.st_ino) == self._identity:
                    os.unlink("control.sock", dir_fd=self._run_fd)
            except FileNotFoundError:
                pass
            self._path = None
        if self._run_fd is not None:
            os.close(self._run_fd)
            self._run_fd = None
        if self._base_fd is not None:
            try:
                if self._run_name is not None:
                    metadata = os.stat(
                        self._run_name, dir_fd=self._base_fd, follow_symlinks=False
                    )
                    if (metadata.st_dev, metadata.st_ino) == self._run_identity:
                        os.rmdir(self._run_name, dir_fd=self._base_fd)
            except OSError:
                # Nonempty/replaced directories belong to someone else now.
                pass
            finally:
                os.close(self._base_fd)
                self._base_fd = None

    def _serve(self) -> None:
        assert self._socket is not None
        while not self._stop.is_set():
            try:
                connection, _ = self._socket.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._connection_lock:
                if self._stop.is_set():
                    connection.close()
                    continue
                self._active_connections.add(connection)
                self._client_threads = {t for t in self._client_threads if t.is_alive()}
                client_thread = Thread(
                    target=self._serve_connection,
                    args=(connection,),
                    name="mininet-ai-control-client",
                    daemon=True,
                )
                self._client_threads.add(client_thread)
            try:
                client_thread.start()
            except Exception:
                with self._connection_lock:
                    self._active_connections.discard(connection)
                    self._client_threads.discard(client_thread)
                connection.close()

    def _serve_connection(self, connection: socket.socket) -> None:
        with connection:
            try:
                connection.settimeout(2)
                request = self._parse_request(connection)
                if isinstance(request, _SubscribeRequest):
                    self._handle_subscribe(connection, request)
                    return
                response, post_send = self._dispatch_request(request)
                connection.settimeout(2)
                try:
                    _send(connection, response)
                except OSError, IntentControlError:
                    # A lost acknowledgement must not undo or replay accepted work.
                    pass
                if post_send is not None:
                    with self._connection_lock:
                        self._active_connections.discard(connection)
                    post_send()
            except (MininetAIError, ValueError, OSError) as error:
                try:
                    _send(
                        connection,
                        {
                            "error": {
                                "code": getattr(
                                    error, "code", "runtime.control.invalid-request"
                                ),
                                "message": str(error),
                            }
                        },
                    )
                except OSError, IntentControlError:
                    pass
            finally:
                with self._connection_lock:
                    self._active_connections.discard(connection)

    def _parse_request(
        self, connection: socket.socket
    ) -> (
        _IntentRequest
        | _DescribeRequest
        | _InspectRequest
        | _ControlRequest
        | _SubscribeRequest
    ):
        _, uid, _ = struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != os.geteuid():
            raise IntentControlError("intent client must run as the owner user")
        payload = json.loads(
            _receive(
                connection,
                deadline=time.monotonic() + 2,
                max_bytes=_MAX_MESSAGE_BYTES,
            )
        )
        if isinstance(payload, dict):
            payload.setdefault("kind", "submit")
        request = _REQUEST.validate_python(payload)
        run = self._owner.run
        if isinstance(request, _InspectRequest):
            if request.run_id is not None and request.run_id != run.id:
                raise IntentControlError(
                    "intent does not match the owner's run and deployment plan",
                    code="runtime.control.run-mismatch",
                )
        elif request.run_id != run.id:
            raise IntentControlError(
                "intent does not match the owner's run and deployment plan",
                code="runtime.control.run-mismatch",
            )
        return request

    def _dispatch_request(
        self,
        request: _IntentRequest | _DescribeRequest | _InspectRequest | _ControlRequest,
    ) -> tuple[Mapping[str, object], Callable[[], None] | None]:
        run = self._owner.run
        if isinstance(request, _DescribeRequest):
            description = RunDescription(
                runId=run.id,
                planDigest=run.plan_digest,
                agents=self._owner.agent_ids,
                manualAgents=self._owner.manual_agent_ids,
            )
            return (
                {"describe": description.model_dump(mode="json", by_alias=True)},
                None,
            )
        if isinstance(request, _InspectRequest):
            inspection = _build_run_inspection(
                self._owner,
                results_dir=self._results_dir,
                ledger_db=self._ledger_db,
            )
            return (
                {"inspect": inspection.model_dump(mode="json", by_alias=True)},
                None,
            )
        if isinstance(request, _ControlRequest):
            return self._handle_control(request)
        if request.plan_digest is not None and request.plan_digest != run.plan_digest:
            raise IntentControlError(
                "intent does not match the owner's run and deployment plan",
                code="runtime.control.run-mismatch",
            )
        event = self._owner.submit_intent(
            request.agent_id, request.intent, source="terminal"
        )
        if self._on_submit is not None:
            try:
                self._on_submit(event)
            except Exception:
                logging.getLogger(__name__).exception(
                    "could not log accepted terminal intent"
                )
        return {"event": event.model_dump(mode="json", by_alias=True)}, None

    def _handle_control(
        self, request: _ControlRequest
    ) -> tuple[Mapping[str, object], Callable[[], None] | None]:
        if request.action == "pause":
            if not request.agent_id:
                raise IntentControlError(
                    "pause requires agentId", code="runtime.control.invalid-request"
                )
            self._owner.pause_agent(request.agent_id)
            self.publish_lifecycle("agent.paused", agent_id=request.agent_id)
            return (
                {
                    "control": {
                        "action": "pause",
                        "agentId": request.agent_id,
                        "status": "ok",
                    }
                },
                None,
            )
        if request.action == "resume":
            if not request.agent_id:
                raise IntentControlError(
                    "resume requires agentId", code="runtime.control.invalid-request"
                )
            self._owner.resume_agent(request.agent_id)
            self.publish_lifecycle("agent.resumed", agent_id=request.agent_id)
            return (
                {
                    "control": {
                        "action": "resume",
                        "agentId": request.agent_id,
                        "status": "ok",
                    }
                },
                None,
            )
        if request.action == "cancel":
            if not request.agent_id:
                raise IntentControlError(
                    "cancel requires agentId", code="runtime.control.invalid-request"
                )
            cancelled = self._owner.cancel_bounded_decision(request.agent_id)
            return (
                {
                    "control": {
                        "action": "cancel",
                        "agentId": request.agent_id,
                        "cancelled": cancelled,
                    }
                },
                None,
            )
        if self._on_stop_request is None:
            raise IntentControlError(
                "owner does not support remote stop requests",
                code="runtime.control.stop-unsupported",
            )
        self.publish_lifecycle("stopping", summary={"runId": self._owner.run.id})
        return {
            "control": {"action": "stop", "status": "stopping"}
        }, self._on_stop_request

    def _handle_subscribe(
        self, connection: socket.socket, request: _SubscribeRequest
    ) -> None:
        run = self._owner.run
        sub_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=_SUBSCRIBER_QUEUE_MAXSIZE
        )
        with self._subscribers_lock:
            self._subscribers[connection] = sub_queue
        try:
            connection.settimeout(2)
            _send(
                connection,
                {
                    "subscribed": {
                        "runId": request.run_id,
                        "planDigest": run.plan_digest,
                    }
                },
            )
            while not self._stop.is_set():
                try:
                    frame = sub_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if frame is None:
                    break
                connection.settimeout(2)
                _send(connection, frame)
        except OSError, IntentControlError:
            pass
        finally:
            with self._subscribers_lock:
                self._subscribers.pop(connection, None)


class EventSubscription:
    """Live NDJSON event stream subscription with explicit immediate close."""

    def __init__(self, connection: socket.socket, initial: dict[str, Any]) -> None:
        self._connection = connection
        self._buffer = bytearray()
        self._closed = False
        self._lock = Lock()
        self.run_id: str = str(initial.get("runId", ""))
        self.plan_digest: str = str(initial.get("planDigest", ""))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *error: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[dict[str, Any]]:
        while True:
            frame = self.next_event()
            if frame is None:
                return
            yield frame

    def next_event(
        self, *, timeout_seconds: float | None = None
    ) -> dict[str, Any] | None:
        """Return the next parsed JSON frame, or ``None`` when closed/EOF."""
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                raw = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                if not raw:
                    continue
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
                continue
            with self._lock:
                if self._closed:
                    return None
                conn = self._connection
            try:
                conn.settimeout(timeout_seconds)
                chunk = conn.recv(8192)
            except TimeoutError:
                return None
            except OSError:
                return None
            if not chunk:
                return None
            if len(self._buffer) + len(chunk) > _MAX_RESPONSE_BYTES:
                raise IntentControlError(
                    f"stream frame exceeds {_MAX_RESPONSE_BYTES} bytes"
                )
            self._buffer.extend(chunk)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            conn = self._connection
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass


class IntentClient:
    def __init__(self, directory: Path | None = None) -> None:
        self._directory = resolve_control_directory(directory)

    @property
    def directory(self) -> Path:
        return self._directory

    def submit(
        self,
        run_id: str,
        agent_id: str,
        intent: str,
        *,
        plan_digest: str | None = None,
        timeout_seconds: float = 5,
    ) -> RuntimeEvent:
        """Return the accepted event, not an agent execution result; never retry."""
        try:
            request = _IntentRequest(
                runId=run_id, planDigest=plan_digest, agentId=agent_id, intent=intent
            )
            response = self._request(run_id, request, timeout_seconds=timeout_seconds)
            return RuntimeEvent.model_validate(response["event"])
        except IntentControlError:
            raise
        except (ValueError, KeyError, TypeError, ValidationError) as error:
            raise IntentControlError(
                f"invalid intent response or request: {error}"
            ) from error

    def describe(self, run_id: str, *, timeout_seconds: float = 5) -> RunDescription:
        """Discover agents from the live owner without reading the experiment YAML."""
        try:
            request = _DescribeRequest(runId=run_id)
            response = self._request(run_id, request, timeout_seconds=timeout_seconds)
            description = RunDescription.model_validate(response["describe"])
            if description.run_id != run_id:
                raise IntentControlError(
                    "description does not match requested run",
                    code="runtime.control.run-mismatch",
                )
            return description
        except IntentControlError:
            raise
        except (ValueError, KeyError, TypeError, ValidationError) as error:
            raise IntentControlError(
                f"invalid description response or request: {error}"
            ) from error

    def inspect(
        self,
        run_id: str | None = None,
        *,
        socket_path: Path | None = None,
        timeout_seconds: float = 5,
    ) -> RunInspection:
        """Read a live owner's full runtime inspection snapshot."""
        try:
            request = _InspectRequest(runId=run_id)
            response = self._request(
                run_id,
                request,
                socket_path=socket_path,
                timeout_seconds=timeout_seconds,
            )
            inspection = RunInspection.model_validate(response["inspect"])
            if run_id is not None and inspection.run.id != run_id:
                raise IntentControlError(
                    "inspection does not match requested run",
                    code="runtime.control.run-mismatch",
                )
            return inspection
        except IntentControlError:
            raise
        except (ValueError, KeyError, TypeError, ValidationError) as error:
            raise IntentControlError(
                f"invalid inspection response or request: {error}"
            ) from error

    def list_active_runs(self, *, timeout_seconds: float = 2) -> list[RunInspection]:
        """Discover live runs owned by the current user inside control_dir."""
        if not self._directory.is_dir():
            return []
        try:
            _private_directory(self._directory, create=False)
        except OSError, IntentControlError:
            return []
        found: list[RunInspection] = []
        try:
            entries = list(self._directory.iterdir())
        except OSError:
            return []
        for entry in entries:
            sock = entry / "control.sock"
            if not entry.is_dir() or entry.is_symlink():
                continue
            try:
                inspection = self.inspect(
                    socket_path=sock, timeout_seconds=timeout_seconds
                )
            except IntentControlError, OSError:
                continue
            found.append(inspection)
        found.sort(key=lambda item: item.run.started_at, reverse=True)
        return found

    def control(
        self,
        run_id: str,
        action: Literal["pause", "resume", "cancel", "stop"],
        *,
        agent_id: str | None = None,
        timeout_seconds: float = 5,
    ) -> dict[str, Any]:
        """Send a lifecycle control request to a live run owner."""
        try:
            request = _ControlRequest(runId=run_id, action=action, agentId=agent_id)
            response = self._request(run_id, request, timeout_seconds=timeout_seconds)
            payload = response.get("control")
            if not isinstance(payload, dict):
                raise IntentControlError("control response missing 'control' object")
            return payload
        except IntentControlError:
            raise
        except (ValueError, KeyError, TypeError, ValidationError) as error:
            raise IntentControlError(
                f"invalid control response or request: {error}"
            ) from error

    def subscribe(
        self, run_id: str, *, timeout_seconds: float = 5
    ) -> EventSubscription:
        """Open a concurrent live event subscription stream for one owner."""
        path = _socket_path(self._directory, run_id)
        try:
            _check_socket_length(path)
            descriptor = _open_control_directory(
                path.parent,
                create=False,
                private_levels=2,
            )
            connection: socket.socket | None = None
            try:
                metadata = os.stat(
                    "control.sock", dir_fd=descriptor, follow_symlinks=False
                )
                if (
                    not stat.S_ISSOCK(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) & 0o077
                ):
                    raise IntentControlError(
                        "intent endpoint must be a private socket owned by the current user"
                    )
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                deadline = time.monotonic() + timeout_seconds
                connection.settimeout(timeout_seconds)
                connection.connect(f"/proc/self/fd/{descriptor}/control.sock")
                _, uid, _ = struct.unpack(
                    "3i",
                    connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12),
                )
                if uid != os.geteuid():
                    raise IntentControlError("intent owner must run as the client user")
                request = _SubscribeRequest(runId=run_id)
                _send(connection, request.model_dump(by_alias=True, exclude_none=True))
                ack = json.loads(
                    _receive(
                        connection,
                        deadline=deadline,
                        max_bytes=_MAX_RESPONSE_BYTES,
                    )
                )
            except BaseException:
                if connection is not None:
                    connection.close()
                raise
            finally:
                os.close(descriptor)
            if not isinstance(ack, dict):
                connection.close()
                raise IntentControlError("subscribe acknowledgement must be an object")
            if "error" in ack:
                connection.close()
                raise IntentControlError(
                    ack["error"]["message"], code=ack["error"]["code"]
                )
            subscribed = ack.get("subscribed")
            if not isinstance(subscribed, dict):
                connection.close()
                raise IntentControlError(
                    "subscribe acknowledgement missing 'subscribed' object"
                )
            connection.settimeout(None)
            return EventSubscription(connection, subscribed)
        except IntentControlError:
            raise
        except (OSError, ValueError, KeyError, TypeError, ValidationError) as error:
            raise IntentControlError(
                f"could not subscribe to run {run_id!r} at {path}: {error}",
                code="runtime.control.unavailable",
            ) from error

    def _request(
        self,
        run_id: str | None,
        request: _IntentRequest | _DescribeRequest | _InspectRequest | _ControlRequest,
        *,
        socket_path: Path | None = None,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        target_label = (
            run_id if run_id is not None else str(socket_path or self._directory)
        )
        path = (
            socket_path.absolute()
            if socket_path is not None
            else _socket_path(self._directory, run_id or "")
        )
        try:
            _check_socket_length(path)
            descriptor = _open_control_directory(
                path.parent,
                create=False,
                private_levels=2,
            )
            try:
                metadata = os.stat(
                    "control.sock", dir_fd=descriptor, follow_symlinks=False
                )
                if (
                    not stat.S_ISSOCK(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) & 0o077
                ):
                    raise IntentControlError(
                        "intent endpoint must be a private socket owned by the current user"
                    )
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    deadline = time.monotonic() + timeout_seconds
                    connection.settimeout(timeout_seconds)
                    connection.connect(f"/proc/self/fd/{descriptor}/control.sock")
                    _, uid, _ = struct.unpack(
                        "3i",
                        connection.getsockopt(
                            socket.SOL_SOCKET, socket.SO_PEERCRED, 12
                        ),
                    )
                    if uid != os.geteuid():
                        raise IntentControlError(
                            "intent owner must run as the client user"
                        )
                    _send(
                        connection, request.model_dump(by_alias=True, exclude_none=True)
                    )
                    response = json.loads(
                        _receive(
                            connection,
                            deadline=deadline,
                            max_bytes=_MAX_RESPONSE_BYTES,
                        )
                    )
            finally:
                os.close(descriptor)
            if not isinstance(response, dict):
                raise IntentControlError("control response must be an object")
            if "error" in response:
                raise IntentControlError(
                    response["error"]["message"], code=response["error"]["code"]
                )
            return response
        except IntentControlError:
            raise
        except (OSError, ValueError, KeyError, TypeError, ValidationError) as error:
            raise IntentControlError(
                f"could not contact run {target_label!r} at {path}: {error}; use the owner's user and control directory; do not retry intent submissions automatically after a timeout",
                code="runtime.control.unavailable",
            ) from error
