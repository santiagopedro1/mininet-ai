"""UI-agnostic view models and formatting helpers for the Mininet-AI Console."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from mininet_ai.audit import AuditEventType
from mininet_ai.runtime.contracts import (
    ContinuousInvocationRecord,
    RuntimeEventType,
)
from mininet_ai.runtime.control import AgentSummary
from mininet_ai.substrates import ActionStatus


class EventFilterMode(StrEnum):
    IMPORTANT = "important"
    QUIET = "quiet"
    ALL = "all"


@dataclass(frozen=True)
class ConsoleExitAction:
    kind: Literal["detach", "stop", "error"]
    run_id: str
    message: str | None = None


@dataclass(frozen=True)
class ProposalEntry:
    kind: Literal["delegation", "action"]
    title: str
    badge: str
    badge_variant: Literal["info", "pass", "fail", "warn"]
    duration_text: str = ""
    details: str = ""
    expanded: bool = False


@dataclass
class TranscriptTurn:
    turn_id: str
    role: Literal["user", "agent", "event"]
    agent_id: str
    timestamp: datetime
    text: str
    status: Literal["queued", "running", "succeeded", "failed", "rejected", "info"] = (
        "info"
    )
    proposals: list[ProposalEntry] = field(default_factory=list)
    live_steps: list[str] = field(default_factory=list)
    footer_meta: str = ""
    event_id: str | None = None
    tokens: int = 0


@dataclass
class SidebarStats:
    ok_count: int = 0
    err_count: int = 0
    rollback_count: int = 0
    total_tokens: int = 0
    suppressed_events: int = 0


def short_exec_badge(agent: AgentSummary | None) -> str:
    if agent is None:
        return "observer"
    return "S1" if agent.execution_kind == "bounded-decision" else "S2"


def short_model_label(agent: AgentSummary | None) -> str:
    if agent is None:
        return "read-only"
    if agent.model_provider and agent.model_name:
        return f"{agent.model_provider}/{agent.model_name}"
    if agent.model_name:
        return agent.model_name
    if agent.model_provider:
        return agent.model_provider
    return agent.execution_kind


def agent_color_variant(agent_id: str | None, manual_agents: tuple[str, ...]) -> str:
    if agent_id is None or not manual_agents:
        return "agent-obs"
    try:
        index = manual_agents.index(agent_id)
    except ValueError:
        return "agent-obs"
    variants = ("agent-primary", "agent-alt", "agent-tertiary")
    return variants[index % len(variants)]


def extract_leading_agent_mention(
    text: str, manual_agents: tuple[str, ...]
) -> tuple[str | None, str]:
    """If text starts with ``@<manual-agent>``, return (agent_id, remaining_text)."""
    stripped = text.strip()
    if not stripped.startswith("@"):
        return None, stripped
    first, _, rest = stripped[1:].partition(" ")
    token = first.rstrip(",:")
    if token in manual_agents:
        return token, rest.strip()
    return None, stripped


def parse_slash_input(text: str) -> tuple[str, str] | None:
    """Return ``(command, args)`` when text begins with ``/``."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


def _truncate(value: str, limit: int = 56) -> str:
    clean = " ".join(value.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def _format_duration_ms(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds < 1.0:
        return f"{round(seconds * 1000)}ms"
    return f"{seconds:.1f}s"


def _format_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    except TypeError, ValueError:
        return str(value)


def format_invocation_proposals(
    record: ContinuousInvocationRecord,
) -> tuple[list[ProposalEntry], int]:
    """Build collapsible proposal entries and rollback count for one invocation."""
    entries: list[ProposalEntry] = []
    rollbacks = 0

    if record.coordination is not None:
        arbitration_summary = (
            f"{record.coordination.arbitration.model_dump(mode='json', by_alias=True)}"
            if record.coordination.arbitration is not None
            else "none"
        )
        for message in record.coordination.messages:
            if message.kind.value != "delegation":
                continue
            intent_preview = str(message.payload.get("intent", ""))
            source = message.source_agent_id or "operator"
            details_lines = [
                f"correlationId: {message.correlation_id}",
                f"source: {source} -> target: {message.target_agent_id}",
                f"messageId: {message.message_id}",
                f"arbitration: {arbitration_summary}",
            ]
            if intent_preview:
                details_lines.append(f"intent: {intent_preview}")
            entries.append(
                ProposalEntry(
                    kind="delegation",
                    title=f'delegated @{message.target_agent_id} · "{_truncate(intent_preview, 44)}"',
                    badge=f"HOP {message.hop_count}",
                    badge_variant="info",
                    details="\n".join(details_lines),
                )
            )

    response = record.result.response
    proposals_by_id = {
        proposal.id: proposal for proposal in (response.proposals if response else ())
    }
    seen_ids: set[str] = set()
    for action_result in record.result.action_results:
        seen_ids.add(action_result.request_id)
        proposal = proposals_by_id.get(action_result.request_id)
        capability = proposal.capability if proposal is not None else "capability"
        target = proposal.target if proposal is not None else action_result.request_id

        if action_result.rollback is not None:
            rollbacks += 1
            badge = "ROLLBACK"
            badge_variant: Literal["info", "pass", "fail", "warn"] = "warn"
        elif action_result.status == ActionStatus.SUCCEEDED:
            badge = "PASS"
            badge_variant = "pass"
        elif action_result.status == ActionStatus.REJECTED:
            badge = "REJECTED"
            badge_variant = "fail"
        else:
            badge = "FAILED"
            badge_variant = "fail"

        detail_parts: list[str] = []
        if proposal is not None:
            detail_parts.append(f"arguments: {_format_json(proposal.arguments)}")
            if proposal.reason:
                detail_parts.append(f"reason: {proposal.reason}")
        if action_result.output:
            detail_parts.append(f"output: {_format_json(action_result.output)}")
        if action_result.postconditions:
            pcs = [
                pc.model_dump(mode="json", by_alias=True)
                for pc in action_result.postconditions
            ]
            detail_parts.append(f"postconditions: {_format_json(pcs)}")
        if action_result.rollback is not None:
            rb = action_result.rollback.model_dump(mode="json", by_alias=True)
            detail_parts.append(f"rollback: {_format_json(rb)}")
        if action_result.issue is not None:
            detail_parts.append(
                f"issue: {action_result.issue.code}: {action_result.issue.message}"
            )

        entries.append(
            ProposalEntry(
                kind="action",
                title=f"{capability} target={target}",
                badge=badge,
                badge_variant=badge_variant,
                duration_text=_format_duration_ms(action_result.effect_latency_seconds),
                details="\n".join(detail_parts)
                or f"status: {action_result.status.value}",
            )
        )

    for proposal_id, proposal in proposals_by_id.items():
        if proposal_id in seen_ids:
            continue
        entries.append(
            ProposalEntry(
                kind="action",
                title=f"{proposal.capability} target={proposal.target}",
                badge="PENDING",
                badge_variant="warn",
                details=f"arguments: {_format_json(proposal.arguments)}",
            )
        )

    return entries, rollbacks


def extract_invocation_tokens(record: ContinuousInvocationRecord) -> int:
    response = record.result.response
    if response is None or not isinstance(response.metadata, dict):
        return 0
    runtime_meta = response.metadata.get("runtime")
    if isinstance(runtime_meta, dict):
        metrics = runtime_meta.get("metrics")
        if isinstance(metrics, dict):
            total = metrics.get("totalTokens")
            if isinstance(total, int) and total >= 0:
                return total
    metrics = response.metadata.get("metrics")
    if isinstance(metrics, dict):
        total = metrics.get("totalTokens")
        if isinstance(total, int) and total >= 0:
            return total
    return 0


def format_invocation_footer(
    agent: AgentSummary | None,
    record: ContinuousInvocationRecord,
    tokens: int,
) -> str:
    parts = [f"▣ {record.agent_id}", short_exec_badge(agent)]
    model_label = short_model_label(agent)
    if model_label and model_label != "read-only":
        parts.append(model_label)
    if record.result.timings.total_seconds > 0:
        parts.append(f"{record.result.timings.total_seconds:.1f}s")
    if tokens > 0:
        parts.append(f"{tokens:,} tok")
    return " · ".join(parts)


def classify_stream_background_strip(
    frame: dict[str, Any],
    *,
    filter_mode: EventFilterMode,
    agent: AgentSummary | None = None,
) -> tuple[bool, str | None]:
    """Classify a non-manual stream frame for EventStrip display.

    Returns ``(should_display, formatted_text)``. When ``should_display`` is
    ``False`` and ``formatted_text`` is non-None, the event was suppressed by
    the active filter mode (so callers can increment ``suppressed_events``).
    """
    stream = frame.get("stream")
    text: str | None = None
    is_important = False

    if stream == "runtime_event":
        event = frame.get("event")
        if not isinstance(event, dict):
            return False, None
        event_type = str(event.get("type", ""))
        if event_type == RuntimeEventType.MANUAL_INTENT.value:
            return False, None
        raw_payload = event.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        if event_type == RuntimeEventType.OBSERVATION_RECORDED.value:
            detector = payload.get("detector")
            if detector:
                is_important = True
                target = payload.get("target") or ",".join(
                    str(t) for t in payload.get("targets", ())
                )
                text = f"detector {detector} ({target}) on {event.get('subject') or event.get('source')}"
            else:
                obs = payload.get("observation", "observation")
                targets = payload.get("targets", ())
                text = f"observation {obs} ({', '.join(str(t) for t in targets)})"
        elif event_type == RuntimeEventType.AGENT_LIFECYCLE.value:
            state = str(payload.get("state", ""))
            agent_id = str(payload.get("agentId") or event.get("subject") or "")
            is_important = state in {"paused", "running", "failed", "stopped"}
            text = f"agent {agent_id} → {state}"
        elif event_type == RuntimeEventType.RUNTIME_FAILURE.value:
            is_important = True
            text = f"runtime failure: {payload.get('code', 'error')} — {payload.get('message', '')}"
        elif event_type == RuntimeEventType.INTERVAL_ELAPSED.value:
            agent_id = str(payload.get("agentId") or event.get("subject") or "")
            trigger = str(payload.get("trigger", "interval"))
            text = f"interval tick {trigger} → {agent_id}"

    elif stream == "runtime_issue":
        issue = frame.get("issue")
        if isinstance(issue, dict):
            is_important = True
            code = issue.get("code", "issue")
            msg = issue.get("message", "")
            agent_id = issue.get("agentId")
            prefix = f"{agent_id}: " if agent_id else ""
            text = f"issue {prefix}{code} — {msg}"

    elif stream == "lifecycle":
        state = str(frame.get("state", ""))
        agent_id = frame.get("agentId")
        is_important = True
        if agent_id:
            text = f"agent {agent_id} → {state}"
        else:
            text = f"run → {state}"

    elif stream == "invocation_completed":
        raw_record = frame.get("record")
        if isinstance(raw_record, dict):
            trigger = str(raw_record.get("trigger", ""))
            if trigger == "manual":
                return False, None
            agent_id = str(raw_record.get("agentId", ""))
            raw_result = raw_record.get("result")
            result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
            status = str(result.get("status", "unknown")).upper()
            action_results = result.get("actionResults") or []
            has_rollback = any(
                isinstance(ar, dict) and ar.get("rollback") is not None
                for ar in action_results
            )
            raw_resp = result.get("response")
            resp: dict[str, Any] = raw_resp if isinstance(raw_resp, dict) else {}
            has_proposals = bool(resp.get("proposals"))
            has_delegations = bool(resp.get("delegations"))
            is_important = (
                status != "SUCCEEDED"
                or has_rollback
                or has_proposals
                or has_delegations
            )
            badge = short_exec_badge(agent)
            detail = "ROLLBACK" if has_rollback else status
            summary_msg = ""
            if resp.get("message"):
                summary_msg = f" · {_truncate(str(resp['message']), 48)}"
            elif isinstance(result.get("issue"), dict):
                summary_msg = f" · {result['issue'].get('code', 'failed')}"
            text = f"{trigger} → {agent_id} [{badge}] ({detail}){summary_msg}"

    elif stream == "audit_event":
        event = frame.get("event")
        if not isinstance(event, dict):
            return False, None
        ev_type = str(event.get("type", ""))
        if ev_type in {
            AuditEventType.AGENT_FAILED.value,
            AuditEventType.MODEL_FAILED.value,
            AuditEventType.CAPABILITY_FAILED.value,
            AuditEventType.SHARED_STATE_FAILED.value,
        }:
            is_important = True
            raw_audit_data = event.get("data")
            data: dict[str, Any] = (
                raw_audit_data if isinstance(raw_audit_data, dict) else {}
            )
            text = f"{ev_type} ({event.get('agentId', '')}): {_truncate(str(data.get('message', 'failed')), 60)}"

    if text is None:
        return False, None
    if filter_mode == EventFilterMode.QUIET:
        return False, text
    if filter_mode == EventFilterMode.IMPORTANT and not is_important:
        return False, text
    return True, text
