"""Lightweight shared port-state watcher for Use Case A.

Instead of spawning N independent subprocess loops (one per switch agent up to
N=200), ``PortStateWatcher`` polls ``ip -j link`` once per interval across all
monitored switch adapters, detects ``UP -> DOWN`` transitions on the injected
fault links, and invokes a callback as soon as a fault's adapters go down.

This keeps background telemetry overhead bounded at N=200 switches while
measuring real detection latency inside ``mitigationTimeSeconds`` without
modifying ``mininet-ai`` core.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from .model import LinkFaultSpec


@dataclass(frozen=True)
class DetectedFaultEvent:
    """Recorded when both adapters of an injected link fault are observed down."""

    fault: LinkFaultSpec
    detected_tick: float
    down_adapters: tuple[str, ...]
    poll_cycle: int


def parse_down_interfaces(ip_link_json: str) -> set[str]:
    """Return interface names reported operationally or administratively down."""
    entries = json.loads(ip_link_json)
    if not isinstance(entries, list):
        return set()
    down: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = item.get("ifname")
        if not isinstance(name, str) or not name:
            continue
        operstate = str(item.get("operstate") or "").upper()
        flags = item.get("flags")
        has_up_flag = isinstance(flags, list) and "UP" in flags
        if operstate in {"DOWN", "LOWERLAYERDOWN", "NOTPRESENT"} or (
            isinstance(flags, list) and not has_up_flag
        ):
            down.add(name)
    return down


class PortStateWatcher:
    """Poll Linux link state across all switches and emit fault-detection callbacks."""

    def __init__(
        self,
        faults: list[LinkFaultSpec],
        *,
        read_links: Callable[[], str],
        on_fault_detected: Callable[[DetectedFaultEvent], None],
        poll_interval_seconds: float = 0.2,
        monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        self._faults = list(faults)
        self._read_links = read_links
        self._on_fault_detected = on_fault_detected
        self._poll_interval = poll_interval_seconds
        self._monotonic = monotonic_clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._detected_ids: set[str] = set()
        self._events: list[DetectedFaultEvent] = []
        self._polls = 0
        self._errors: list[str] = []

    @property
    def poll_count(self) -> int:
        with self._lock:
            return self._polls

    @property
    def detected_events(self) -> list[DetectedFaultEvent]:
        with self._lock:
            return list(self._events)

    @property
    def errors(self) -> list[str]:
        with self._lock:
            return list(self._errors)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="usecasea-port-watcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def poll_once(self) -> list[DetectedFaultEvent]:
        """Run one synchronous poll cycle and return newly detected faults."""
        raw = self._read_links()
        down_interfaces = parse_down_interfaces(raw)
        now = self._monotonic()
        newly_detected: list[DetectedFaultEvent] = []
        with self._lock:
            self._polls += 1
            cycle = self._polls
            for fault in self._faults:
                if fault.fault_id in self._detected_ids:
                    continue
                adapters = (fault.link.a_adapter, fault.link.b_adapter)
                matched = tuple(a for a in adapters if a in down_interfaces)
                if matched:
                    event = DetectedFaultEvent(
                        fault=fault,
                        detected_tick=now,
                        down_adapters=matched,
                        poll_cycle=cycle,
                    )
                    self._detected_ids.add(fault.fault_id)
                    self._events.append(event)
                    newly_detected.append(event)
        for event in newly_detected:
            self._on_fault_detected(event)
        return newly_detected

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as error:
                with self._lock:
                    self._errors.append(f"{type(error).__name__}: {error}")
            if self._stop.wait(self._poll_interval):
                return
