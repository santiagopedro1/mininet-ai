"""Shared domain dataclasses and paper sweep constants for Use Case D."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# Paper parameters (04-UseCases.tex, §Adaptive Telemetry Effort):
# T in {100, 200, 400} ms, I in {100, 250, 500, 1000, 2000} ms, 100 flaps/config.
PAPER_FLAP_DURATIONS_MS: tuple[int, ...] = (100, 200, 400)
PAPER_SAMPLING_INTERVALS_MS: tuple[int, ...] = (100, 250, 500, 1000, 2000)
PAPER_FLAPS_PER_CONFIG = 100

DEFAULT_SWITCH_NAME = "s1"
DEFAULT_FLAP_PORT = "s1-eth2"
DEFAULT_AGENT_DEPLOYMENT = "switch-agent"
DEFAULT_AGENT_ID = f"{DEFAULT_AGENT_DEPLOYMENT}@{DEFAULT_SWITCH_NAME}"


def format_duration_ms(milliseconds: int) -> str:
    """Format a millisecond value as a canonical Mininet-AI duration string."""
    if milliseconds <= 0:
        raise ValueError(f"duration must be positive, got {milliseconds!r}")
    if milliseconds >= 1000 and milliseconds % 1000 == 0:
        return f"{milliseconds // 1000}s"
    return f"{milliseconds}ms"


def ideal_capture_rate(duration_ms: int, interval_ms: int) -> float:
    """Ideal periodic-sampling capture limit min(1, T / I)."""
    if duration_ms <= 0 or interval_ms <= 0:
        raise ValueError("duration_ms and interval_ms must be positive")
    return min(1.0, duration_ms / interval_ms)


def theoretical_latency_bound_seconds(duration_ms: int, interval_ms: int) -> float:
    """Ideal upper bound min(T, I) in seconds for a captured flap."""
    if duration_ms <= 0 or interval_ms <= 0:
        raise ValueError("duration_ms and interval_ms must be positive")
    return min(duration_ms, interval_ms) / 1000.0


@dataclass(frozen=True)
class FlapRecord:
    """Ground-truth timing of one injected switch-port flap."""

    flap_index: int
    port: str
    target_duration_ms: int
    onset_utc: datetime
    recovery_utc: datetime
    measured_duration_seconds: float
    pre_gap_seconds: float


@dataclass(frozen=True)
class PortStateObservation:
    """One timestamped ``ovs.port-state`` sample recorded in the run ledger."""

    event_id: str
    agent_id: str
    switch: str
    port: str
    state: str
    observed_at: datetime


@dataclass(frozen=True)
class FlapOutcome:
    """Capture and detection-latency evaluation for one injected flap."""

    flap_index: int
    port: str
    target_duration_ms: int
    measured_duration_seconds: float
    captured: bool
    detection_latency_seconds: float | None
    matching_observations: int
    first_observed_utc: datetime | None
