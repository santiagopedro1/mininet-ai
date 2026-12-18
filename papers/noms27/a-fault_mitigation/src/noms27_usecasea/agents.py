"""Agno Ollama agent factories for Distributed and Hierarchical fault mitigation.

- ``create_fault_scoped_global_agent`` wraps Agno's ``Ollama`` model for
  ``global-agent`` so its prompt-visible ``coordination.allowedDestinations``
  list is intersected with the fault's local neighborhood (keeping prompt size
  ``O(1)`` as ``N`` scales from 5 to 200 switches) while preserving native
  Ollama inference, token accounting, and full ``CoordinationGraph`` edge
  authorization.
- ``create_delegated_switch_executor`` implements the hierarchical child switch
  executor: it validates the Global Agent's delegated ``openflow.flow.install``
  proposal against its own switch scope (``targets[0]``) and submits it to the
  capability engine without issuing a redundant LLM call. This matches the
  paper's token profile where hierarchical coordination performs one Global
  Agent reasoning pass per fault rather than independent full-context local
  reasoning passes on both endpoints.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

from agno.agent import Agent
from agno.metrics import MessageMetrics
from agno.models.base import Model
from agno.models.ollama import Ollama
from agno.models.response import ModelResponse

from mininet_ai.agents.agno.ollama_factory import (
    create_deterministic_prompt_parsed_agent,
)
from mininet_ai.agents.agno.ollama_model import create_ollama_model
from mininet_ai.sdk import AgentContext, AgentExecutionDefinition, AgentResponse
from mininet_ai.specification.models import ModelConfiguration

from .intent import FLOW_INSTALL_CAPABILITY, decode_intent

_SAFE_OUTPUT_INSTRUCTIONS = (
    "Return a response matching the required schema. Action proposals must use "
    "only capabilities and targets present in the supplied scoped context. "
    "Delegation proposals must use only coordination.allowed_destinations. "
    "Shared-state updates must use only shared_state.allowed_scopes. "
    "Do not execute network changes directly."
)


def _message_content(message: Any) -> str | None:
    content = getattr(message, "content", None)
    return content if isinstance(content, str) else None


def scope_global_context_json(raw_json: str) -> str:
    """Filter ``coordination.allowedDestinations`` in an ``AgentContext`` JSON string.

    When ``intent`` is a fault-mitigation global payload carrying
    ``neighborhoodAgents``, only authorized destinations belonging to that
    fault neighborhood are retained in the model-facing prompt. If ``intent``
    is any other string or filtering leaves no destinations, ``raw_json`` is
    returned unchanged.
    """
    try:
        context = json.loads(raw_json)
    except ValueError:
        return raw_json
    if not isinstance(context, dict):
        return raw_json
    coordination = context.get("coordination")
    if not isinstance(coordination, dict):
        return raw_json
    allowed = coordination.get("allowedDestinations")
    if not isinstance(allowed, list) or not allowed:
        return raw_json
    intent_text = context.get("intent")
    if not isinstance(intent_text, str):
        return raw_json
    try:
        intent = json.loads(intent_text)
    except ValueError:
        return raw_json
    if not isinstance(intent, dict):
        return raw_json
    neighborhood = intent.get("neighborhoodAgents")
    if not isinstance(neighborhood, list) or not neighborhood:
        return raw_json
    wanted = {item for item in neighborhood if isinstance(item, str)}
    filtered = [item for item in allowed if item in wanted]
    if not filtered:
        return raw_json
    updated = dict(context)
    updated_coord = dict(coordination)
    updated_coord["allowedDestinations"] = filtered
    updated["coordination"] = updated_coord
    return json.dumps(updated, separators=(",", ":"))


def _scope_messages(messages: list[Any]) -> list[Any]:
    scoped: list[Any] = []
    for message in messages:
        if getattr(message, "role", None) == "user":
            text = _message_content(message)
            if text is not None:
                trimmed = scope_global_context_json(text)
                if trimmed != text:
                    cloned = copy.copy(message)
                    cloned.content = trimmed
                    scoped.append(cloned)
                    continue
        scoped.append(message)
    return scoped


class FaultScopedOllama(Ollama):
    """Ollama model subclass that keeps Global Agent prompt context O(1) in N."""

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        args, kwargs = self._rewrite_call(args, kwargs)
        return super().invoke(*args, **kwargs)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        args, kwargs = self._rewrite_call(args, kwargs)
        return await super().ainvoke(*args, **kwargs)

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[ModelResponse]:
        args, kwargs = self._rewrite_call(args, kwargs)
        yield from super().invoke_stream(*args, **kwargs)

    async def ainvoke_stream(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[ModelResponse]:
        args, kwargs = self._rewrite_call(args, kwargs)
        async for chunk in super().ainvoke_stream(*args, **kwargs):
            yield chunk

    @staticmethod
    def _rewrite_call(
        args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if args and isinstance(args[0], list):
            new_args = (_scope_messages(args[0]), *args[1:])
            return new_args, kwargs
        if "messages" in kwargs and isinstance(kwargs["messages"], list):
            new_kwargs = dict(kwargs)
            new_kwargs["messages"] = _scope_messages(kwargs["messages"])
            return args, new_kwargs
        return args, kwargs


class DelegatedSwitchExecutorModel(Model):
    """Deterministic switch-side executor for Global Agent delegations."""

    def __init__(self, *, switch_name: str) -> None:
        super().__init__(
            id="delegated-switch-executor",
            name="DelegatedSwitchExecutorModel",
            provider="MininetAI",
        )
        self._switch_name = switch_name

    def _build_response(self, messages: list[Any]) -> AgentResponse:
        context_obj: dict[str, Any] | None = None
        for message in reversed(messages):
            text = _message_content(message)
            if text is None:
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict) and "intent" in parsed:
                context_obj = parsed
                break
        if context_obj is None:
            raise ValueError("delegated switch executor received no AgentContext")
        intent = decode_intent(str(context_obj["intent"]))
        if intent.get("mode") != "hierarchical-delegation":
            raise ValueError(
                f"unexpected delegated intent mode: {intent.get('mode')!r}"
            )
        proposal = intent.get("proposal")
        if not isinstance(proposal, dict):
            raise TypeError("delegated intent is missing proposal")
        if proposal.get("target") != self._switch_name:
            raise ValueError(
                f"delegated target {proposal.get('target')!r} does not match "
                f"switch scope {self._switch_name!r}"
            )
        if proposal.get("capability") != FLOW_INSTALL_CAPABILITY:
            raise ValueError(
                f"delegated capability {proposal.get('capability')!r} is not allowed"
            )
        return AgentResponse.model_validate(
            {
                "message": (
                    f"Executing Global Agent detour on {self._switch_name}."
                ),
                "proposals": [proposal],
                "delegations": [],
                "sharedStateUpdates": [],
                "metadata": {"executor": "delegated-switch-executor"},
            }
        )

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        messages = (
            args[0]
            if args and isinstance(args[0], list)
            else kwargs.get("messages", [])
        )
        response = self._build_response(messages)
        return ModelResponse(
            content=response.model_dump_json(by_alias=True),
            response_usage=MessageMetrics(
                input_tokens=0,
                output_tokens=0,
                total_tokens=0,
            ),
        )

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self.invoke(*args, **kwargs)

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[ModelResponse]:
        yield self.invoke(*args, **kwargs)

    async def ainvoke_stream(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[ModelResponse]:
        yield self.invoke(*args, **kwargs)

    def _parse_provider_response(
        self, response: Any, **kwargs: Any
    ) -> ModelResponse:
        del kwargs
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


def create_fault_scoped_global_agent(
    definition: AgentExecutionDefinition,
) -> Agent:
    """Agno factory for ``global-agent`` in hierarchical coordination."""
    configuration = definition.blueprint.model
    if (
        not isinstance(configuration, ModelConfiguration)
        or configuration.provider != "ollama"
    ):
        raise ValueError(
            "create_fault_scoped_global_agent requires an Ollama model"
        )
    base_ollama = create_ollama_model(configuration, prompt_parsed=True)
    scoped_model = FaultScopedOllama(
        id=base_ollama.id,
        host=base_ollama.host,
        request_params=base_ollama.request_params,
        supports_native_structured_outputs=False,
        options={"temperature": 0, "seed": 0},
    )
    instance = definition.instance
    return Agent(
        id=instance.id,
        name=instance.id,
        description=definition.blueprint.metadata.description,
        model=scoped_model,
        instructions=[
            definition.blueprint.reasoning.instructions
            or "Coordinate fault mitigation across the affected switches.",
            _SAFE_OUTPUT_INSTRUCTIONS,
        ],
        input_schema=AgentContext,
        output_schema=AgentResponse,
        structured_outputs=False,
        telemetry=False,
    )


def create_delegated_switch_executor(
    definition: AgentExecutionDefinition,
) -> Agent:
    """Agno factory for hierarchical child switch executors (zero extra LLM calls)."""
    instance = definition.instance
    switch_name = instance.attachment.targets[0]
    return Agent(
        id=instance.id,
        name=instance.id,
        description=definition.blueprint.metadata.description,
        model=DelegatedSwitchExecutorModel(switch_name=switch_name),
        input_schema=AgentContext,
        output_schema=AgentResponse,
        structured_outputs=False,
        telemetry=False,
    )


def create_local_switch_agent(definition: AgentExecutionDefinition) -> Agent:
    """Thin alias around mininet-ai's deterministic prompt-parsed Ollama factory."""
    return create_deterministic_prompt_parsed_agent(definition)
