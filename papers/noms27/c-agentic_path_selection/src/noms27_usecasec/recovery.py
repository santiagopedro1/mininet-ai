"""Mininet/OVS orphan recovery shared by the runner and the batch driver.

A SIGKILLed runner (or a host reboot) can leave the substrate's active-run
record behind. The framework then refuses every later deployment with
``runtime.run.orphaned`` until someone tears the old run down. Both entrypoints
use this helper: the runner before every trial, and the batch after a timeout.
"""

from __future__ import annotations


def teardown_orphaned_runtime() -> str | None:
    """Tear down a recorded run whose owner is gone.

    Returns a human-readable note, or ``None`` when there is no active state.
    Never touches a run whose owner is still alive: a concurrent run is an
    operator problem, not an orphan to steal.
    """
    try:
        from mininet_ai.substrates.mininet_ovs.runtime import MininetOVSRuntime
        from mininet_ai.substrates.mininet_ovs.state import RunStateStore
    except Exception as error:  # noqa: BLE001 - recovery must not mask the trial
        return f"framework import failed: {type(error).__name__}: {error}"
    try:
        record = RunStateStore().read()
        if record is None:
            return None
        if record.owner.is_alive():
            return (
                f"run {record.run.id} is still owned by pid {record.owner.pid};"
                " not torn down"
            )
        result = MininetOVSRuntime().teardown(record.run.id)
        return f"tore down {record.run.id}: {result.operation}"
    except Exception as error:  # noqa: BLE001 - report, never raise
        return f"orphan teardown failed: {type(error).__name__}: {error}"
