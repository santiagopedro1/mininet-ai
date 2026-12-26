"""Background bridge between IntentClient (sync sockets) and Textual messages."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Literal

from textual.app import App
from textual.message import Message

from mininet_ai.runtime.contracts import RuntimeEvent
from mininet_ai.runtime.control import (
    EventSubscription,
    IntentClient,
    IntentControlError,
    RunInspection,
)


class StreamFrameReceived(Message):
    """One live NDJSON frame from control.sock subscribe."""

    def __init__(self, frame: dict[str, Any]) -> None:
        super().__init__()
        self.frame = frame


class StreamDisconnected(Message):
    """Raised when the live event stream terminates."""

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason


class InspectionUpdated(Message):
    """Fresh RunInspection snapshot returned by the owner."""

    def __init__(self, inspection: RunInspection) -> None:
        super().__init__()
        self.inspection = inspection


class IntentSubmitted(Message):
    """Outcome of submitting a manual intent."""

    def __init__(
        self,
        *,
        turn_id: str,
        agent_id: str,
        event: RuntimeEvent | None = None,
        error: str | None = None,
    ) -> None:
        super().__init__()
        self.turn_id = turn_id
        self.agent_id = agent_id
        self.event = event
        self.error = error


class ControlCompleted(Message):
    """Outcome of a pause/resume/cancel/stop control request."""

    def __init__(
        self,
        *,
        action: str,
        agent_id: str | None = None,
        payload: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        super().__init__()
        self.action = action
        self.agent_id = agent_id
        self.payload = payload
        self.error = error


class ShutdownFinished(Message):
    """Raised after sending stop and waiting for the owner endpoint to close."""

    def __init__(self, *, ok: bool, message: str) -> None:
        super().__init__()
        self.ok = ok
        self.message = message


class ConsoleBridge:
    """Thread-safe non-blocking client wrapper for one live run."""

    def __init__(
        self,
        app: App[Any],
        run_id: str,
        *,
        control_dir: Path | None = None,
    ) -> None:
        self._app = app
        self._run_id = run_id
        self._client = IntentClient(control_dir)
        self._stop = threading.Event()
        self._sub_lock = threading.Lock()
        self._subscription: EventSubscription | None = None
        self._sub_thread: threading.Thread | None = None

    @property
    def client(self) -> IntentClient:
        return self._client

    def start_stream(self) -> None:
        if self._sub_thread is not None and self._sub_thread.is_alive():
            return
        self._stop.clear()
        thread = threading.Thread(
            target=self._run_stream,
            name=f"mininet-ai-console-sub-{self._run_id}",
            daemon=True,
        )
        self._sub_thread = thread
        thread.start()

    def _run_stream(self) -> None:
        try:
            subscription = self._client.subscribe(self._run_id)
        except Exception as error:
            if not self._stop.is_set():
                self._app.post_message(StreamDisconnected(str(error)))
            return
        with self._sub_lock:
            if self._stop.is_set():
                subscription.close()
                return
            self._subscription = subscription
        try:
            for frame in subscription:
                if self._stop.is_set():
                    break
                self._app.post_message(StreamFrameReceived(frame))
        except Exception as error:
            if not self._stop.is_set():
                self._app.post_message(StreamDisconnected(str(error)))
        else:
            if not self._stop.is_set():
                self._app.post_message(StreamDisconnected("stream closed by owner"))
        finally:
            subscription.close()
            with self._sub_lock:
                if self._subscription is subscription:
                    self._subscription = None

    def request_inspect(self) -> None:
        def worker() -> None:
            try:
                inspection = self._client.inspect(self._run_id)
            except Exception:
                return
            if not self._stop.is_set():
                self._app.post_message(InspectionUpdated(inspection))

        threading.Thread(target=worker, daemon=True).start()

    def submit_intent(self, turn_id: str, agent_id: str, intent: str) -> None:
        def worker() -> None:
            try:
                event = self._client.submit(self._run_id, agent_id, intent)
            except Exception as error:
                self._app.post_message(
                    IntentSubmitted(
                        turn_id=turn_id,
                        agent_id=agent_id,
                        error=str(error),
                    )
                )
                return
            self._app.post_message(
                IntentSubmitted(turn_id=turn_id, agent_id=agent_id, event=event)
            )

        threading.Thread(target=worker, daemon=True).start()

    def send_control(
        self,
        action: Literal["pause", "resume", "cancel"],
        *,
        agent_id: str | None = None,
    ) -> None:
        def worker() -> None:
            try:
                payload = self._client.control(
                    self._run_id, action, agent_id=agent_id
                )
            except Exception as error:
                self._app.post_message(
                    ControlCompleted(
                        action=action,
                        agent_id=agent_id,
                        error=str(error),
                    )
                )
                return
            self._app.post_message(
                ControlCompleted(
                    action=action,
                    agent_id=agent_id,
                    payload=payload,
                )
            )

        threading.Thread(target=worker, daemon=True).start()

    def stop_and_wait(self, *, timeout_seconds: float = 30.0) -> None:
        def worker() -> None:
            try:
                self._client.control(self._run_id, "stop", timeout_seconds=5)
            except IntentControlError as error:
                if error.code != "runtime.control.unavailable":
                    self._app.post_message(
                        ShutdownFinished(ok=False, message=str(error))
                    )
                    return
                self._app.post_message(
                    ShutdownFinished(ok=True, message="owner already stopped")
                )
                return
            except Exception as error:
                self._app.post_message(ShutdownFinished(ok=False, message=str(error)))
                return

            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                try:
                    self._client.inspect(self._run_id, timeout_seconds=0.5)
                except IntentControlError:
                    self._app.post_message(
                        ShutdownFinished(ok=True, message="experiment stopped")
                    )
                    return
                time.sleep(0.1)
            self._app.post_message(
                ShutdownFinished(
                    ok=False,
                    message=f"timed out waiting {timeout_seconds:.0f}s for owner shutdown",
                )
            )

        threading.Thread(target=worker, daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        with self._sub_lock:
            subscription = self._subscription
            self._subscription = None
        if subscription is not None:
            subscription.close()
        if self._sub_thread is not None and self._sub_thread is not threading.current_thread():
            self._sub_thread.join(timeout=1.0)
            self._sub_thread = None
