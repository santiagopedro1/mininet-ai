"""Optional Agno S2 chat client using native Ollama structured outputs."""

import json
import time
from dataclasses import dataclass
from typing import Annotated, Literal

from agno.agent import Agent
from agno.models.ollama import Ollama
from ollama import Client
from pydantic import BaseModel, ConfigDict, Field

from noms27.models import SYSTEM_TWO_INSTRUCTIONS, SystemTwoClient, token_counts, validate_response


class _Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    evidence: list[Annotated[str, Field(max_length=240)]] = Field(max_length=3)


class Detection(_Decision):
    has_problem: bool


class Diagnosis(_Decision):
    label: Literal["no_error", "invalid_forwarding_rule", "capacity_issue", "interface_down"]


@dataclass
class AgnoSystemTwoClient(SystemTwoClient):
    """Drop-in S2 alternative; each call has a fresh, history-free Agno agent."""

    def call(self, stage: str, snapshot: dict, context: dict | None, records: list) -> dict:
        schema = Detection if stage == "detect" else Diagnosis
        record = {"role": self.role, "model": self.model, "stage": stage,
                  "backend": "agno", "endpoint": self.url.rstrip("/") + "/api/chat"}
        records.append(record)
        start = time.perf_counter()
        failure = None

        class RecordingClient(Client):
            def chat(client_self, **kwargs):
                nonlocal failure
                # Capture the actual SDK request/response, not a reconstructed prompt.
                record["request"] = kwargs
                try:
                    response = super().chat(**kwargs)
                    raw = response.model_dump(mode="json")
                    record["raw_response"] = raw
                    record["tokens"] = token_counts("ollama", raw)
                    if raw.get("done_reason") == "length":
                        raise ValueError(
                            f"Ollama response truncated at the output token limit "
                            f"(num_predict={self.max_tokens}, eval_count={raw.get('eval_count')}). "
                            "No diagnosis accepted; increase --max-tokens if needed, especially with --think."
                        )
                    # Agno can repair JSON/drop extra fields on parsing failures.
                    # Require the original output to satisfy the same typed schema.
                    schema.model_validate_json(raw["message"]["content"])
                    return response
                except Exception as error:
                    failure = error
                    raise

        try:
            options = {"temperature": 0, "num_predict": self.max_tokens}
            if self.num_ctx is not None:
                options["num_ctx"] = self.num_ctx
            agent = Agent(
                model=Ollama(id=self.model, host=self.url, timeout=self.timeout,
                             client=RecordingClient(host=self.url, timeout=self.timeout),
                             options=options, request_params={"think": self.think}),
                system_message=SYSTEM_TWO_INSTRUCTIONS,
                output_schema=schema,
                structured_outputs=True,
                use_json_mode=False,
                retries=0,
                telemetry=False,
            )
            response = agent.run(json.dumps({"telemetry": snapshot, "previous_stage": context}))
            # Agno may return an error RunOutput instead of raising provider errors.
            if failure is not None:
                raise failure
            if not isinstance(response.content, schema):
                raise ValueError("Agno did not return the requested structured decision")
            result = validate_response(response.content.model_dump(), stage, require_confidence=False)
            result["tokens"] = record.get("tokens")
            record["parsed"] = result
            return result
        except Exception as error:
            record["error"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            record["latency_seconds"] = time.perf_counter() - start
