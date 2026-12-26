"""Read-only history hydration from a live run's SQLite ledger."""

from __future__ import annotations

import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mininet_ai.audit import AuditEventType
from mininet_ai.console.models import ProposalEntry, TranscriptTurn
from mininet_ai.runtime.contracts import RuntimeEventType
from mininet_ai.runtime.ledger import LedgerRecord


def _safe_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(UTC)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _format_ledger_actions(actions: list[dict[str, Any]]) -> list[ProposalEntry]:
    entries: list[ProposalEntry] = []
    started: dict[str, dict[str, Any]] = {}
    for event in actions:
        ev_type = str(event.get("type", ""))
        data = _as_dict(event.get("data"))
        if ev_type == AuditEventType.CAPABILITY_STARTED.value:
            prop = data.get("proposal")
            if isinstance(prop, dict) and prop.get("id"):
                started[str(prop["id"])] = prop
        elif ev_type == AuditEventType.CAPABILITY_COMPLETED.value:
            result = data.get("result")
            if not isinstance(result, dict):
                continue
            req_id = str(result.get("request_id", ""))
            prop = started.get(req_id, {})
            capability = str(prop.get("capability", "capability"))
            target = str(prop.get("target", req_id or "target"))
            status = str(result.get("status", "succeeded"))
            has_rollback = result.get("rollback") is not None
            if has_rollback:
                badge, variant = "ROLLBACK", "warn"
            elif status == "succeeded":
                badge, variant = "PASS", "pass"
            elif status == "rejected":
                badge, variant = "REJECTED", "fail"
            else:
                badge, variant = "FAILED", "fail"
            latency = result.get("effectLatencySeconds")
            duration_text = (
                f"{round(float(latency) * 1000)}ms"
                if isinstance(latency, (int, float)) and latency < 1.0
                else (
                    f"{float(latency):.1f}s"
                    if isinstance(latency, (int, float))
                    else ""
                )
            )
            detail_parts = []
            if prop:
                detail_parts.append(f"arguments: {prop.get('arguments', {})}")
            if result.get("output"):
                detail_parts.append(f"output: {result['output']}")
            if result.get("issue"):
                detail_parts.append(f"issue: {result['issue']}")
            entries.append(
                ProposalEntry(
                    kind="action",
                    title=f"{capability} target={target}",
                    badge=badge,
                    badge_variant=variant,  # type: ignore[arg-type]
                    duration_text=duration_text,
                    details="\n".join(detail_parts) or f"status: {status}",
                )
            )
    return entries


def load_console_history(
    ledger_db: Path | str | None,
    run_id: str,
    *,
    limit: int = 20,
) -> list[TranscriptTurn]:
    """Read recent manual intents and notable outcomes without locking writers."""
    if not ledger_db:
        return []
    path = Path(ledger_db)
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            return []
    except OSError:
        return []

    uri = f"file:{quote(str(path.absolute()))}?mode=ro"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        rows = connection.execute(
            """
            SELECT record_json
            FROM records
            WHERE run_id = ?
            ORDER BY sequence ASC
            """,
            (run_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if connection is not None:
            connection.close()

    records: list[LedgerRecord] = []
    for (raw,) in rows:
        try:
            records.append(LedgerRecord.model_validate_json(raw))
        except ValueError:
            continue

    turns: list[TranscriptTurn] = []
    actions_by_invocation: dict[str, list[dict[str, Any]]] = {}

    for record in records:
        if record.type in {
            AuditEventType.CAPABILITY_STARTED.value,
            AuditEventType.CAPABILITY_COMPLETED.value,
            AuditEventType.CAPABILITY_FAILED.value,
        }:
            inv_id = str(record.data.get("invocationId") or record.correlation_id or "")
            if inv_id:
                actions_by_invocation.setdefault(inv_id, []).append(record.data)

    for record in records:
        if record.type == RuntimeEventType.MANUAL_INTENT.value:
            payload = record.data.get("payload")
            if not isinstance(payload, dict):
                continue
            agent_id = str(payload.get("agentId") or record.data.get("subject") or "")
            intent = str(payload.get("intent") or "")
            event_id = str(
                record.data.get("eventId") or record.correlation_id or record.sequence
            )
            if not agent_id or not intent:
                continue
            turns.append(
                TranscriptTurn(
                    turn_id=f"hist-user-{event_id}",
                    role="user",
                    agent_id=agent_id,
                    timestamp=_safe_timestamp(record.recorded_at),
                    text=intent,
                    status="succeeded",
                    event_id=event_id,
                )
            )
        elif record.type == AuditEventType.AGENT_COMPLETED.value:
            agent_id = str(record.data.get("agentId") or "")
            inv_id = str(record.data.get("invocationId") or record.correlation_id or "")
            data = _as_dict(record.data.get("data"))
            response = _as_dict(data.get("response"))
            message = str(response.get("message") or "").strip()
            runtime_info = _as_dict(data.get("runtime"))
            metrics = _as_dict(runtime_info.get("metrics"))
            tokens = (
                int(metrics["totalTokens"])
                if isinstance(metrics.get("totalTokens"), int)
                else 0
            )
            proposals = _format_ledger_actions(actions_by_invocation.get(inv_id, []))
            if not message and not proposals:
                continue
            footer_parts = [f"▣ {agent_id}"]
            model_name = runtime_info.get("model")
            provider = runtime_info.get("modelProvider")
            if provider and model_name:
                footer_parts.append(f"{provider}/{model_name}")
            elif model_name:
                footer_parts.append(str(model_name))
            duration = metrics.get("durationSeconds")
            if isinstance(duration, (int, float)) and duration > 0:
                footer_parts.append(f"{float(duration):.1f}s")
            if tokens > 0:
                footer_parts.append(f"{tokens:,} tok")
            turns.append(
                TranscriptTurn(
                    turn_id=f"hist-agent-{inv_id or record.sequence}",
                    role="agent",
                    agent_id=agent_id,
                    timestamp=_safe_timestamp(record.recorded_at),
                    text=message or "Completed with actions.",
                    status="succeeded",
                    proposals=proposals,
                    footer_meta=" · ".join(footer_parts),
                    tokens=tokens,
                )
            )
        elif record.type == AuditEventType.AGENT_FAILED.value:
            agent_id = str(record.data.get("agentId") or "")
            inv_id = str(record.data.get("invocationId") or record.correlation_id or "")
            data = _as_dict(record.data.get("data"))
            code = str(data.get("code", "failed"))
            msg = str(data.get("message", "invocation failed"))
            turns.append(
                TranscriptTurn(
                    turn_id=f"hist-fail-{inv_id or record.sequence}",
                    role="agent",
                    agent_id=agent_id,
                    timestamp=_safe_timestamp(record.recorded_at),
                    text=f"**Invocation failed** (`{code}`): {msg}",
                    status="failed",
                    proposals=_format_ledger_actions(
                        actions_by_invocation.get(inv_id, [])
                    ),
                    footer_meta=f"▣ {agent_id} · failed",
                )
            )

    if len(turns) > limit:
        return turns[-limit:]
    return turns
