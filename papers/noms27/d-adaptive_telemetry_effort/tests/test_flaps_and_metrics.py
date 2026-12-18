"""Unit tests for flap scheduling, ideal bounds, and flap-to-observation scoring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from noms27_usecased.flaps import inject_flap_train, plan_flap_gaps
from noms27_usecased.metrics import score_flaps
from noms27_usecased.model import (
    DEFAULT_AGENT_ID,
    DEFAULT_FLAP_PORT,
    DEFAULT_SWITCH_NAME,
    FlapRecord,
    PortStateObservation,
    ideal_capture_rate,
    theoretical_latency_bound_seconds,
)


@pytest.mark.parametrize(
    ("duration_ms", "interval_ms", "expected_rate", "expected_bound"),
    [
        (100, 100, 1.0, 0.1),
        (100, 250, 0.4, 0.1),
        (200, 250, 0.8, 0.2),
        (400, 250, 1.0, 0.25),
        (400, 500, 0.8, 0.4),
        (100, 2000, 0.05, 0.1),
        (400, 2000, 0.2, 0.4),
    ],
)
def test_theoretical_sampling_limits_match_paper_formulas(
    duration_ms: int,
    interval_ms: int,
    expected_rate: float,
    expected_bound: float,
) -> None:
    assert ideal_capture_rate(duration_ms, interval_ms) == pytest.approx(
        expected_rate
    )
    assert theoretical_latency_bound_seconds(
        duration_ms, interval_ms
    ) == pytest.approx(expected_bound)


def test_plan_flap_gaps_is_seeded_and_bounded() -> None:
    gaps_a = plan_flap_gaps(
        flap_count=50, interval_ms=500, min_gap_seconds=0.2, seed=42
    )
    gaps_b = plan_flap_gaps(
        flap_count=50, interval_ms=500, min_gap_seconds=0.2, seed=42
    )
    assert gaps_a == gaps_b
    assert len(gaps_a) == 50
    assert all(0.2 <= g <= 0.7 for g in gaps_a)
    # Phase jitter produces distinct spacing rather than phase-locked constants.
    assert len(set(gaps_a)) == 50


def test_inject_flap_train_always_recovers_port_on_error() -> None:
    now = [0.0]
    transitions: list[tuple[str, bool]] = []

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds
        if len(transitions) == 1:
            raise RuntimeError("interrupted mid-flap")

    with pytest.raises(RuntimeError, match="interrupted mid-flap"):
        inject_flap_train(
            port=DEFAULT_FLAP_PORT,
            duration_ms=200,
            gaps_seconds=[0.1],
            set_port_state=lambda p, up: transitions.append((p, up)),
            clock_utc=lambda: datetime(2026, 12, 18, tzinfo=UTC)
            + timedelta(seconds=now[0]),
            clock_monotonic=lambda: now[0],
            sleeper=fake_sleep,
        )
    assert transitions == [(DEFAULT_FLAP_PORT, False), (DEFAULT_FLAP_PORT, True)]


def test_score_flaps_captures_exact_latencies_and_ignores_other_flaps() -> None:
    t0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    flaps = [
        # Flap 1: [1.000, 1.200] -> observed at 1.070 and 1.170 (first latency 0.070s)
        FlapRecord(
            flap_index=1,
            port=DEFAULT_FLAP_PORT,
            target_duration_ms=200,
            onset_utc=t0 + timedelta(seconds=1.0),
            recovery_utc=t0 + timedelta(seconds=1.2),
            measured_duration_seconds=0.2,
            pre_gap_seconds=0.3,
        ),
        # Flap 2: [2.000, 2.200] -> missed (samples at 1.900 and 2.300 are UP)
        FlapRecord(
            flap_index=2,
            port=DEFAULT_FLAP_PORT,
            target_duration_ms=200,
            onset_utc=t0 + timedelta(seconds=2.0),
            recovery_utc=t0 + timedelta(seconds=2.2),
            measured_duration_seconds=0.2,
            pre_gap_seconds=0.8,
        ),
        # Flap 3: [3.000, 3.200] -> observed at 3.190 (latency 0.190s)
        FlapRecord(
            flap_index=3,
            port=DEFAULT_FLAP_PORT,
            target_duration_ms=200,
            onset_utc=t0 + timedelta(seconds=3.0),
            recovery_utc=t0 + timedelta(seconds=3.2),
            measured_duration_seconds=0.2,
            pre_gap_seconds=0.8,
        ),
    ]
    observations = [
        PortStateObservation("e1", DEFAULT_AGENT_ID, DEFAULT_SWITCH_NAME, DEFAULT_FLAP_PORT, "up", t0 + timedelta(seconds=0.5)),
        PortStateObservation("e2", DEFAULT_AGENT_ID, DEFAULT_SWITCH_NAME, DEFAULT_FLAP_PORT, "down", t0 + timedelta(seconds=1.07)),
        PortStateObservation("e3", DEFAULT_AGENT_ID, DEFAULT_SWITCH_NAME, DEFAULT_FLAP_PORT, "down", t0 + timedelta(seconds=1.17)),
        PortStateObservation("e4", DEFAULT_AGENT_ID, DEFAULT_SWITCH_NAME, DEFAULT_FLAP_PORT, "up", t0 + timedelta(seconds=1.9)),
        PortStateObservation("e5", DEFAULT_AGENT_ID, DEFAULT_SWITCH_NAME, DEFAULT_FLAP_PORT, "up", t0 + timedelta(seconds=2.3)),
        PortStateObservation("e6", DEFAULT_AGENT_ID, DEFAULT_SWITCH_NAME, DEFAULT_FLAP_PORT, "down", t0 + timedelta(seconds=3.19)),
    ]

    result = score_flaps(flaps, observations, duration_ms=200, interval_ms=250)
    assert result["injectedFlaps"] == 3
    assert result["capturedFlaps"] == 2
    assert result["missedFlaps"] == 1
    assert result["captureRate"] == pytest.approx(2 / 3)
    assert result["detectionLatenciesSeconds"] == pytest.approx([0.07, 0.19])
    assert result["detectionLatencyMin"] == pytest.approx(0.07)
    assert result["detectionLatencyMax"] == pytest.approx(0.19)
    assert result["outcomes"][0]["matchingObservations"] == 2
    assert result["outcomes"][1]["captured"] is False
    assert result["outcomes"][2]["captured"] is True
