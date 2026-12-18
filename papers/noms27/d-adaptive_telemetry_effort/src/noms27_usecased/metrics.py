"""Run-ledger observation extraction and capture/detection-latency scoring."""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Any

from mininet_ai.runtime.contracts import RuntimeEventType
from mininet_ai.runtime.ledger import RunLedger

from .model import (
    FlapOutcome,
    FlapRecord,
    PortStateObservation,
    ideal_capture_rate,
    theoretical_latency_bound_seconds,
)

DEFAULT_RECOVERY_SLACK_SECONDS = 0.025


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def extract_port_observations(
    ledger: RunLedger,
    run_id: str,
    *,
    target_port: str,
) -> list[PortStateObservation]:
    """Read all ``ovs.port-state`` samples for ``target_port`` from a run ledger."""
    extracted: list[PortStateObservation] = []
    for entry in ledger.records(run_id):
        if entry.type != RuntimeEventType.OBSERVATION_RECORDED:
            continue
        event_data = entry.data if isinstance(entry.data, dict) else {}
        payload = event_data.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("observation") != "ovs.port-state":
            continue
        values = payload.get("values")
        if not isinstance(values, dict):
            continue

        event_id = str(event_data.get("eventId") or "")
        agent_id = str(payload.get("agentId") or "")
        fallback_ts = (
            _parse_iso_datetime(payload.get("windowEndedAt"))
            or _parse_iso_datetime(event_data.get("occurredAt"))
            or entry.recorded_at
        )

        for switch_name, switch_value in values.items():
            if not isinstance(switch_value, dict):
                continue
            ports = switch_value.get("ports")
            if not isinstance(ports, list):
                continue
            for port_entry in ports:
                if not isinstance(port_entry, dict):
                    continue
                if port_entry.get("name") != target_port:
                    continue
                obs_ts = (
                    _parse_iso_datetime(port_entry.get("observedAt"))
                    or fallback_ts
                )
                extracted.append(
                    PortStateObservation(
                        event_id=event_id,
                        agent_id=agent_id,
                        switch=str(switch_name),
                        port=target_port,
                        state=str(port_entry.get("state") or "unknown"),
                        observed_at=obs_ts,
                    )
                )
    extracted.sort(key=lambda item: item.observed_at)
    return extracted


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = fraction * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    weight = pos - lo
    return ordered[lo] * (1.0 - weight) + ordered[hi] * weight


def score_flaps(
    flaps: list[FlapRecord],
    observations: list[PortStateObservation],
    *,
    duration_ms: int,
    interval_ms: int,
    recovery_slack_seconds: float = DEFAULT_RECOVERY_SLACK_SECONDS,
) -> dict[str, Any]:
    """Correlate ground-truth flaps against ``ovs.port-state`` ledger samples."""
    ordered_flaps = sorted(flaps, key=lambda item: item.onset_utc)
    down_obs = sorted(
        (obs for obs in observations if obs.state == "down"),
        key=lambda item: item.observed_at,
    )

    outcomes: list[FlapOutcome] = []
    for idx, flap in enumerate(ordered_flaps):
        window_end = flap.recovery_utc + timedelta(
            seconds=recovery_slack_seconds
        )
        if idx + 1 < len(ordered_flaps):
            next_onset = ordered_flaps[idx + 1].onset_utc
            if window_end >= next_onset:
                window_end = next_onset - timedelta(microseconds=1)

        matches = [
            obs
            for obs in down_obs
            if flap.onset_utc <= obs.observed_at <= window_end
        ]
        if matches:
            first_obs = matches[0].observed_at
            latency = max(0.0, (first_obs - flap.onset_utc).total_seconds())
            outcomes.append(
                FlapOutcome(
                    flap_index=flap.flap_index,
                    port=flap.port,
                    target_duration_ms=flap.target_duration_ms,
                    measured_duration_seconds=flap.measured_duration_seconds,
                    captured=True,
                    detection_latency_seconds=latency,
                    matching_observations=len(matches),
                    first_observed_utc=first_obs,
                )
            )
        else:
            outcomes.append(
                FlapOutcome(
                    flap_index=flap.flap_index,
                    port=flap.port,
                    target_duration_ms=flap.target_duration_ms,
                    measured_duration_seconds=flap.measured_duration_seconds,
                    captured=False,
                    detection_latency_seconds=None,
                    matching_observations=0,
                    first_observed_utc=None,
                )
            )

    latencies = [
        item.detection_latency_seconds
        for item in outcomes
        if item.detection_latency_seconds is not None
    ]
    injected_count = len(outcomes)
    captured_count = len(latencies)
    capture_rate = captured_count / injected_count if injected_count else 0.0

    # Measure empirical sampling interval & jitter from consecutive observations.
    obs_deltas = [
        (observations[i].observed_at - observations[i - 1].observed_at).total_seconds()
        for i in range(1, len(observations))
    ]
    measured_durations = [flap.measured_duration_seconds for flap in ordered_flaps]

    return {
        "durationMs": duration_ms,
        "intervalMs": interval_ms,
        "injectedFlaps": injected_count,
        "capturedFlaps": captured_count,
        "missedFlaps": injected_count - captured_count,
        "captureRate": capture_rate,
        "idealCaptureRate": ideal_capture_rate(duration_ms, interval_ms),
        "theoreticalLatencyBoundSeconds": theoretical_latency_bound_seconds(
            duration_ms, interval_ms
        ),
        "detectionLatenciesSeconds": latencies,
        "detectionLatencyMean": statistics.fmean(latencies) if latencies else None,
        "detectionLatencyMedian": statistics.median(latencies) if latencies else None,
        "detectionLatencyStd": (
            statistics.stdev(latencies) if len(latencies) > 1 else (0.0 if latencies else None)
        ),
        "detectionLatencyP95": _percentile(latencies, 0.95) if latencies else None,
        "detectionLatencyMin": min(latencies) if latencies else None,
        "detectionLatencyMax": max(latencies) if latencies else None,
        "measuredFlapDurationMeanSeconds": (
            statistics.fmean(measured_durations) if measured_durations else None
        ),
        "totalObservations": len(observations),
        "downObservations": len(down_obs),
        "observedIntervalMeanSeconds": (
            statistics.fmean(obs_deltas) if obs_deltas else None
        ),
        "observedIntervalStdSeconds": (
            statistics.stdev(obs_deltas) if len(obs_deltas) > 1 else None
        ),
        "outcomes": [
            {
                "flapIndex": item.flap_index,
                "port": item.port,
                "targetDurationMs": item.target_duration_ms,
                "measuredDurationSeconds": item.measured_duration_seconds,
                "captured": item.captured,
                "detectionLatencySeconds": item.detection_latency_seconds,
                "matchingObservations": item.matching_observations,
                "firstObservedUtc": (
                    item.first_observed_utc.isoformat()
                    if item.first_observed_utc is not None
                    else None
                ),
            }
            for item in outcomes
        ],
    }
