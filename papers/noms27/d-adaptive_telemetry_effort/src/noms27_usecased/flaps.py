"""Phase-randomized interface-flap scheduling and precision injection.

A fixed inter-flap spacing that happens to be an integer multiple of the
sampling interval ``I`` phase-locks the flap train against the periodic
telemetry sampler, skewing capture rates toward 0% or 100%.

``plan_flap_gaps`` avoids phase locking by adding a reproducible
``Uniform(0, I)`` random phase offset on top of a minimum recovery guard gap
between consecutive flaps. That ensures:
1. Each flap's onset lands uniformly in ``[0, I)`` relative to the sampler,
   matching the paper's ideal periodic-sampling baseline ``min(1, T / I)``.
2. Consecutive flaps are strictly separated by at least ``min_gap_seconds``,
   making flap-to-observation attribution unambiguous.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import UTC, datetime
from time import monotonic, sleep

from .model import FlapRecord

DEFAULT_MIN_GAP_SECONDS = 0.2


def plan_flap_gaps(
    *,
    flap_count: int,
    interval_ms: int,
    min_gap_seconds: float = DEFAULT_MIN_GAP_SECONDS,
    seed: int = 1,
) -> list[float]:
    """Return ``flap_count`` seeded pre-flap gaps with uniform ``[0, I)`` phase."""
    if flap_count < 1:
        raise ValueError(f"flap_count must be >= 1, got {flap_count!r}")
    if interval_ms <= 0:
        raise ValueError(f"interval_ms must be positive, got {interval_ms!r}")
    if min_gap_seconds <= 0:
        raise ValueError(
            f"min_gap_seconds must be positive, got {min_gap_seconds!r}"
        )
    interval_s = interval_ms / 1000.0
    rng = random.Random(seed)
    return [
        min_gap_seconds + rng.uniform(0.0, interval_s)
        for _ in range(flap_count)
    ]


def inject_flap_train(
    *,
    port: str,
    duration_ms: int,
    gaps_seconds: list[float],
    set_port_state: Callable[[str, bool], None],
    clock_utc: Callable[[], datetime] = lambda: datetime.now(UTC),
    clock_monotonic: Callable[[], float] = monotonic,
    sleeper: Callable[[float], None] = sleep,
) -> list[FlapRecord]:
    """Inject a sequence of ``DOWN -> sleep(T) -> UP`` interface flaps.

    ``set_port_state(port, up)`` transitions ``port`` to ``down`` (``False``)
    or ``up`` (``True``). The ``finally`` guard guarantees the port is brought
    back ``up`` even if an interruption occurs mid-flap.
    """
    if duration_ms <= 0:
        raise ValueError(f"duration_ms must be positive, got {duration_ms!r}")
    duration_s = duration_ms / 1000.0
    records: list[FlapRecord] = []

    for index, gap in enumerate(gaps_seconds, start=1):
        if gap > 0:
            sleeper(gap)
        onset_utc = clock_utc()
        onset_tick = clock_monotonic()
        set_port_state(port, False)
        try:
            remaining = (onset_tick + duration_s) - clock_monotonic()
            if remaining > 0:
                sleeper(remaining)
        finally:
            set_port_state(port, True)
        recovery_utc = clock_utc()
        recovery_tick = clock_monotonic()
        records.append(
            FlapRecord(
                flap_index=index,
                port=port,
                target_duration_ms=duration_ms,
                onset_utc=onset_utc,
                recovery_utc=recovery_utc,
                measured_duration_seconds=max(0.0, recovery_tick - onset_tick),
                pre_gap_seconds=gap,
            )
        )
    return records
