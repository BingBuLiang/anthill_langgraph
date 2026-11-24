"""One bounded JSON-mode Chat Completions request per model proposal."""

import json
from asyncio import timeout
from hashlib import sha256
from time import monotonic
from urllib.parse import urlsplit

from pydantic import BaseModel, ValidationError
from pydantic_core import to_json

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.exceptions import AgentBackendUnavailable, ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry

MAX_CALLS = 14
MAX_OUTPUT_TOKENS = 3000
MAX_INPUT_BYTES = 100_000
MAX_CASE_SECONDS = 240


def _compact_schema(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _compact_schema(child)
            for key, child in value.items()
            if key not in {"description", "title"} or not isinstance(child, str)
        }
    if isinstance(value, list):
        return [_compact_schema(child) for child in value]
    return value


class OpenAIStructuredModel:
    def __init__(
        self,
        trace: DiagnosisTrace,
        *,
        api_key: str | None,
        base_url: str | None,
        model: str | None,
    ) -> None:
        self._trace = trace
        self._api_key = api_key
        self._base_url = base_url
        self._model = model
        self._roles = AgentRoleRegistry.from_package()
        self.budget = BudgetLedger({BudgetResource.LLM_CALL: MAX_CALLS})
        self._deadline = monotonic() + MAX_CASE_SECONDS

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T]
    ) -> T:
        try:
            from openai import APIError, AsyncOpenAI
        except ImportError as exc:
            raise AgentBackendUnavailable("Install the 'agents' extra for live diagnosis") from exc

        definition = self._roles.blueprint(role, model=self._model)
        content = to_json(payload)
        schema_json = json.dumps(_compact_schema(schema.model_json_schema()), separators=(",", ":"))
        system = instructions + "\nOutput JSON Schema:\n" + schema_json
        if len(content) + len(system.encode()) > MAX_INPUT_BYTES:
            raise ModelCallFailed("LLM_INPUT_LIMIT")
        seconds = min(definition.max_seconds, self._deadline - monotonic())
        if seconds <= 0:
            raise ModelCallFailed("LLM_CASE_DEADLINE")
        count = self.budget.used.get(BudgetResource.LLM_CALL, 0) + 1
        key = f"llm:{count}"
        quota = {BudgetResource.LLM_CALL: 1}
        self.budget.reserve(key, quota)
        self._trace.append(
            "llm_started",
            {
                "call_id": key,
                "role": role,
                "model": definition.model,
                "role_version": definition.definition_version,
                "input_sha256": sha256(system.encode() + b"\0" + content).hexdigest(),
                "max_output_tokens": MAX_OUTPUT_TOKENS,
                "case_call_limit": MAX_CALLS,
                "timeout_seconds": round(seconds, 3),
            },
        )
        self.budget.commit(key, quota)
        outcome = "INTERRUPTED"
        request_id = None
        response_id = None
        usage = None
        finish_reason = None
        started = monotonic()
        try:
            async with (
                timeout(seconds),
                AsyncOpenAI(
                    api_key=self._api_key, base_url=self._base_url, max_retries=0
                ) as client,
            ):
                completion = await client.chat.completions.create(
                    model=definition.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": content.decode()},
                    ],
                    response_format={"type": "json_object"},
                    max_tokens=MAX_OUTPUT_TOKENS,
                    temperature=0,
                    extra_body=(
                        {"thinking": {"type": "disabled"}}
                        if urlsplit(self._base_url or "").hostname == "api.deepseek.com"
                        else None
                    ),
                )
            request_id = completion._request_id
            response_id = completion.id
            if completion.usage is not None:
                usage = completion.usage.model_dump(mode="json")
            choice = completion.choices[0] if completion.choices else None
            finish_reason = choice.finish_reason if choice is not None else None
            if choice is None or finish_reason != "stop" or not choice.message.content:
                raise ModelCallFailed("INCOMPLETE_MODEL_RESPONSE")
            result = schema.model_validate_json(choice.message.content)
            outcome = "VALIDATED"
            return result
        except ValidationError as exc:
            errors = ", ".join(
                f"{'.'.join(map(str, item['loc']))}:{item['type']}"
                for item in exc.errors(include_input=False, include_url=False)[:8]
            )
            outcome = f"INVALID_MODEL_OUTPUT: {errors}"
            raise ModelCallFailed(outcome) from exc
        except (APIError, TimeoutError, ModelCallFailed) as exc:
            outcome = str(exc) if isinstance(exc, ModelCallFailed) else type(exc).__name__
            raise ModelCallFailed(outcome) from exc
        finally:
            self._trace.append(
                "llm_finished",
                {
                    "call_id": key,
                    "outcome": outcome,
                    "request_id": request_id,
                    "response_id": response_id,
                    "finish_reason": finish_reason,
                    "usage": usage,
                    "elapsed_seconds": round(monotonic() - started, 3),
                    "remaining_calls": self.budget.available(BudgetResource.LLM_CALL),
                },
            )
