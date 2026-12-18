"""Mininet/OVS orphan recovery shared by the trial runner and batch driver."""

from __future__ import annotations


def teardown_orphaned_runtime() -> str | None:
    """Tear down a recorded Mininet/OVS run whose owner process is gone.

    Returns a diagnostic note, or ``None`` when there is no active state.
    Never steals a run whose owner PID is still alive.
    """
    try:
        from mininet_ai.substrates.mininet_ovs.runtime import MininetOVSRuntime
        from mininet_ai.substrates.mininet_ovs.state import RunStateStore
    except Exception as error:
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
    except Exception as error:
        return f"orphan teardown failed: {type(error).__name__}: {error}"
