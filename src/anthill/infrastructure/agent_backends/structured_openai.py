"""One bounded JSON-mode Chat Completions request per model proposal."""

import json
import re
from asyncio import timeout
from hashlib import sha256
from time import monotonic
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue, ValidationError
from pydantic_core import to_json

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.exceptions import AgentBackendUnavailable, ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import CASE_MODEL_CALL_LIMIT, CASE_MODEL_SECONDS

MAX_CALLS = CASE_MODEL_CALL_LIMIT
MAX_OUTPUT_TOKENS = 6000
MAX_INPUT_BYTES = 200_000
MAX_CASE_SECONDS = CASE_MODEL_SECONDS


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


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ModelCallFailed("INVALID_MODEL_OUTPUT: $:duplicate_json_key")
    return obj


def _validation_detail(exc: ValidationError) -> tuple[dict[str, JsonValue], ...]:
    details: list[dict[str, JsonValue]] = []
    for issue in exc.errors(include_input=False, include_url=False)[:8]:
        error_type = issue["type"]
        context = issue.get("ctx") or {}
        loc = issue["loc"][:-1] if error_type == "extra_forbidden" else issue["loc"]
        path = ""
        for item in loc:
            if isinstance(item, int):
                path += f"[{item}]"
            else:
                name = item if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,48}", item) else "<field>"
                path = f"{path}.{name}" if path else name
        if error_type.startswith(("diagnosis_", "evidence_")) and "field" in context:
            field = context["field"]
            path = f"{path}.{field}" if path else field
        if error_type == "extra_forbidden":
            extra_key = issue["loc"][-1] if issue["loc"] else None
            if isinstance(extra_key, str) and re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]{0,48}", extra_key
            ):
                path = f"{path}.<extra:{extra_key}>" if path else f"<extra:{extra_key}>"
            else:
                path = f"{path}.<extra>" if path else "<extra>"
        message = {
            "missing": "Supply this required field.",
            "literal_error": "Use an allowed value from the output schema.",
            "value_error": "This object violates a validation constraint in the output schema.",
        }.get(error_type, "Use the type and constraints declared in the output schema.")
        constraint = error_type
        if error_type == "literal_error" and isinstance(expected := context.get("expected"), str):
            message = f"Use one of the allowed values: {expected}."
        elif error_type == "extra_forbidden":
            extra_key = issue["loc"][-1] if issue["loc"] else None
            if isinstance(extra_key, str):
                message = (
                    f"Unexpected field '{extra_key}' is not in the output schema; "
                    "remove it and use only declared fields."
                )
        elif error_type == "value_error":
            raw_msg = issue.get("msg", "")
            if isinstance(raw_msg, str) and raw_msg.strip():
                message = raw_msg.removeprefix("Value error, ").strip()
        if error_type.startswith(("diagnosis_", "evidence_")):
            message = issue["msg"]  # Static templates from the diagnosis contracts.
        elif error_type in {"string_too_long", "too_long", "string_too_short", "too_short"}:
            upper = error_type.endswith("_long")
            bound = "max_length" if upper else "min_length"
            if isinstance(limit := context.get(bound), int):
                unit = "characters" if error_type.startswith("string_") else "items"
                direction = "at most" if upper else "at least"
                constraint = f"{bound}={limit}"
                message = f"Supply {direction} {limit} {unit}."
        details.append({
            "stage": "MODEL_SCHEMA_VALIDATION",
            "error_type": error_type,
            "field_path": path[:160] or "$",
            "constraint": constraint,
            "message": message[:240],
            "retryable": True,
        })
    return tuple(details)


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
        self._case_budget_bound = False
        self._call_count = 0

    def bind_case_budget(self, budget: BudgetLedger, deadline: float) -> None:
        self.budget = budget
        self._case_budget_bound = True
        self._deadline = min(self._deadline, deadline)

    def remaining_calls(self) -> int:
        return self.budget.available(BudgetResource.LLM_CALL)

    def remaining_seconds(self) -> float:
        return max(0.0, self._deadline - monotonic())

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
        seconds = min(definition.max_seconds, self.remaining_seconds())
        if seconds <= 0:
            raise ModelCallFailed("LLM_CASE_DEADLINE")
        key = f"llm:{self._call_count + 1}"
        quota = {BudgetResource.LLM_CALL: 1}
        # The verifier planner has already charged its existing assignment lease.
        precharged = self._case_budget_bound and role == "diagnosis.verifier"
        if not precharged:
            self.budget.reserve(key, quota)
        self._call_count += 1
        self._trace.append(
            "llm_started",
            {
                "call_id": key,
                "role": role,
                "model": definition.model,
                "role_version": definition.definition_version,
                "input_sha256": sha256(system.encode() + b"\0" + content).hexdigest(),
                "max_output_tokens": MAX_OUTPUT_TOKENS,
                "case_call_limit": self.budget.limits[BudgetResource.LLM_CALL],
                "timeout_seconds": round(seconds, 3),
            },
        )
        if not precharged:
            self.budget.commit(key, quota)
        validation_detail: tuple[dict[str, JsonValue], ...] = ()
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
            if role == "diagnosis.verifier":
                json.loads(choice.message.content, object_pairs_hook=_unique_json_object)
            outcome = "VALIDATED"
            return result
        except ValidationError as exc:
            validation_detail = _validation_detail(exc)
            errors = ", ".join(
                f"{item['field_path']}:{item['error_type']}" for item in validation_detail
            )
            outcome = f"INVALID_MODEL_OUTPUT: {errors}"
            raise ModelCallFailed(outcome, detail=validation_detail) from exc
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
                    "remaining_calls": self.remaining_calls(),
                    **({"detail": list(validation_detail)} if validation_detail else {}),
                },
            )
