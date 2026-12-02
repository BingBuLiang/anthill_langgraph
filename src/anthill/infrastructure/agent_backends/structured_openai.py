"""One bounded JSON-mode Chat Completions request per model proposal."""

from __future__ import annotations

import json
import re
from asyncio import sleep, timeout
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue, ValidationError
from pydantic_core import to_json, to_jsonable_python

from anthill.case.budget import BudgetLedger
from anthill.contracts.enums import BudgetResource
from anthill.contracts.goals import VerificationTurnProposal
from anthill.diagnosis.agents.exceptions import AgentBackendUnavailable, ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import (
    CASE_MODEL_CALL_LIMIT,
    CASE_MODEL_SECONDS,
    model_delivery,
    verification_model_call,
)
from anthill.diagnosis.agents.validation import invalid_output, schema_issue
from anthill.diagnosis.agents.validation import validation_detail as _validation_detail
from anthill.diagnosis.general_diagnosis.supervisor import (
    _compact_diagnosis_view,
    _compact_verification_feedback,
)
from anthill.diagnosis.hypothesis_verification.planner import (
    VerificationProgress,
    _compact_assessment_records,
)
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive

if TYPE_CHECKING:
    from openai.types.completion_usage import CompletionUsage

MAX_CALLS = CASE_MODEL_CALL_LIMIT
MAX_OUTPUT_TOKENS = 6000
THINKING_MAX_OUTPUT_TOKENS = 16000
MAX_INPUT_BYTES = 200_000
MAX_CASE_SECONDS = CASE_MODEL_SECONDS
CONNECT_TIMEOUT_SECONDS = 20.0
TRANSPORT_RETRIES = 3


def is_deepseek_endpoint(base_url: str | None) -> bool:
    return urlsplit(base_url or "").hostname == "api.deepseek.com"


def _compact_schema(value: object, *, field_schema: bool = False) -> object:
    """Retain field contracts and remove model and enum documentation from the wire."""
    if isinstance(value, dict):
        compact = {}
        for key, child in value.items():
            if key == "title" or (key == "description" and not field_schema):
                continue
            if key == "properties" and isinstance(child, dict):
                compact[key] = {
                    name: _compact_schema(schema, field_schema=True) for name, schema in child.items()
                }
            elif key in {"default", "const", "enum", "discriminator"}:
                compact[key] = child
            else:
                compact[key] = _compact_schema(child)
        return compact
    if isinstance(value, list):
        return [_compact_schema(child) for child in value]
    return value


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise invalid_output((schema_issue(
            "duplicate_json_key", "$",
            "A JSON object contains a duplicate key. Resubmit one complete object with each key appearing once, including in nested objects.",
        ),))
    return obj


def _invalid_json_constant(_: str) -> None:
    raise invalid_output((schema_issue(
        "json_invalid", "$", "Use valid JSON values without Infinity or NaN.",
    ),))


def _remove_json_trailing_commas(raw: str) -> str:
    """Remove commas before closing delimiters outside strings, without completing JSON."""
    result: list[str] = []
    in_string = False
    escaped = False
    for index, char in enumerate(raw):
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            result.append(char)
        elif (char == "," and next((c for c in reversed(result) if not c.isspace()), "")
              not in {"", "{", "[", ",", ":"}
              and raw[index + 1:].lstrip().startswith(("}", "]"))):
            continue
        else:
            result.append(char)
    return "".join(result)


_OBJECT_MEMBER = re.compile(r'"(?:[^"\\]|\\.)*"\s*:')


def _escape_json_string_controls(raw: str) -> str:
    result: list[str] = []
    in_string = False
    escaped = False
    for char in raw:
        if escaped:
            escaped = False
        elif char == "\\" and in_string:
            escaped = True
        elif char == '"':
            in_string = not in_string
        elif in_string and ord(char) < 32:
            char = json.dumps(char)[1:-1]
        result.append(char)
    return "".join(result)


def _parse_model_json(raw: str, *, repair_duplicate_keys: bool = False) -> tuple[str, str | None]:
    """Accept complete JSON and apply the permitted repairs before schema validation."""
    def parse(candidate: str) -> tuple[object, bool]:
        duplicates = False

        def last_value_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
            nonlocal duplicates
            obj = dict(pairs)
            duplicates |= len(obj) != len(pairs)
            return obj

        value = json.loads(
            candidate,
            object_pairs_hook=last_value_object if repair_duplicate_keys else _unique_json_object,
            parse_constant=_invalid_json_constant,
        )
        return value, duplicates

    def repaired_json(candidate: str, value: object, duplicates: bool, kind: str | None) -> tuple[str, str | None]:
        if duplicates:
            return json.dumps(value, ensure_ascii=True), (
                f"{kind}+DUPLICATE_KEY_LAST_VALUE" if kind else "DUPLICATE_KEY_LAST_VALUE"
            )
        return candidate, kind

    wrapper = re.fullmatch(r"[ \t\r\n]*```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t\r\n]*", raw, re.DOTALL)
    if wrapper is not None:
        raw = wrapper[1]
    try:
        value, duplicates = parse(raw)
        if not isinstance(value, dict):
            raise invalid_output((schema_issue("json_object_required", "$", "Return one JSON object."),))
        return repaired_json(raw, value, duplicates, "CODE_FENCE" if wrapper else None)
    except RecursionError:
        raise invalid_output((schema_issue("json_invalid", "$", "JSON nesting is too deep."),)) from None
    except json.JSONDecodeError as original:
        if original.msg == "Extra data":
            raise invalid_output((schema_issue(
                "json_invalid", "$", "Return exactly one complete JSON object. Remove any following values or text.",
            ),)) from None
        candidates = []
        repaired = _remove_json_trailing_commas(raw)
        if repaired != raw:
            candidates.append((repaired, "TRAILING_COMMA"))
        if original.msg == "Expecting ',' delimiter" and _OBJECT_MEMBER.match(raw, original.pos):
            candidates.append((raw[:original.pos] + "," + raw[original.pos:], "MISSING_MEMBER_COMMA"))
        if original.msg.startswith("Invalid control character"):
            candidates.append((_escape_json_string_controls(raw), "UNESCAPED_STRING_CONTROL"))
        for candidate, kind in candidates:
            try:
                value, duplicates = parse(candidate)
                if not isinstance(value, dict):
                    continue
            except (json.JSONDecodeError, RecursionError):
                continue
            return repaired_json(candidate, value, duplicates, kind)
        detail = schema_issue(
            "json_invalid", "$",
            "Return one complete JSON object with closed strings, arrays and objects.",
        )
        detail.update(
            syntax_line=original.lineno, syntax_column=original.colno,
            syntax_at_end=original.pos >= len(raw.rstrip()),
            syntax_category=original.msg.partition(":")[0],
        )
        raise invalid_output((detail,)) from None


class ModelTrace(Protocol):
    @property
    def case_id(self) -> str: ...

    def append(self, kind: str, payload: dict[str, JsonValue]) -> None: ...


class OpenAIStructuredModel:
    manages_verification_dispatch = True
    manages_model_delivery = True

    def __init__(
        self,
        trace: ModelTrace,
        *,
        api_key: str | None,
        base_url: str | None,
        model: str | None,
        deepseek_thinking: bool = True,
        local_debug_dir: Path | None = None,
        roles: AgentRoleRegistry | None = None,
    ) -> None:
        self._trace = trace
        self._api_key = api_key
        self._base_url = base_url
        self._deepseek_thinking = deepseek_thinking
        self._model = model
        self._debug = (
            LocalModelDebugArchive(local_debug_dir, trace.case_id, api_key)
            if local_debug_dir is not None else None
        )
        self._roles = roles if roles is not None else AgentRoleRegistry.from_package()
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
        # The verifier owns its own assignment-level retry and dispatch accounting.
        return await self._retry_call(role, instructions, payload, schema)

    async def propose_tools(
        self, role: str, instructions: str, messages: list[dict], tools: list[dict],
    ) -> dict:
        """Return the native assistant message, including tool calls and provider extensions.

        `messages` contains the conversation after the system instructions. Tool results
        must carry their original tool_call_id; replay the returned assistant message
        unchanged, including reasoning_content when the provider supplies it.
        """
        if role == "diagnosis.scoping" and model_delivery.get() is None:
            return await self._propose_once(role, instructions, messages, None, tools=tools)
        return await self._retry_call(role, instructions, messages, None, tools=tools)

    async def _retry_call(
        self, role: str, instructions: str, payload: object, schema: type[BaseModel] | None,
        *, tools: list[dict] | None = None,
    ):
        delivery = model_delivery.get()
        retries = (
            0 if role == "diagnosis.verifier" or (delivery and delivery.retry is None)
            else TRANSPORT_RETRIES
        )
        if delivery and delivery.max_retries is not None:
            retries = min(retries, delivery.max_retries)
        for attempt in range(retries + 1):
            try:
                return await self._propose_once(role, instructions, payload, schema, tools=tools)
            except ModelCallFailed as exc:
                delay = 2 ** attempt
                if (
                    exc.stage != "MODEL_TRANSPORT" or not exc.retryable
                    or (delivery is not None and delivery.confirmed)
                    or attempt == retries or self.remaining_calls() <= 0
                    or self.remaining_seconds() <= delay
                ):
                    raise
                self._trace.append("llm_retry", {
                    "role": role, "attempt": attempt + 1, "delay_seconds": delay,
                    "code": exc.code, "remaining_calls": self.remaining_calls(),
                })
                await sleep(delay)
                if delivery and delivery.retry:
                    payload = delivery.retry(payload, attempt + 1)
        raise AssertionError("unreachable")

    async def _propose_once(
        self, role: str, instructions: str, payload: object, schema: type[BaseModel] | None,
        *, tools: list[dict] | None = None,
    ):
        try:
            import httpx
            from openai import (
                NOT_GIVEN,
                APIConnectionError,
                APIError,
                APIStatusError,
                AsyncOpenAI,
                OpenAIError,
            )
        except ImportError as exc:
            raise AgentBackendUnavailable("Install the 'agents' extra for live diagnosis") from exc

        definition = self._roles.blueprint(role, model=self._model)
        thinking_mode = None
        if is_deepseek_endpoint(self._base_url):
            thinking_mode = "enabled" if self._deepseek_thinking else "disabled"
        thinking = thinking_mode == "enabled"
        temperature = None if thinking else 0
        max_output_tokens = THINKING_MAX_OUTPUT_TOKENS if thinking else MAX_OUTPUT_TOKENS
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        seconds = min(definition.max_seconds, self.remaining_seconds())
        if seconds <= 0:
            raise ModelCallFailed("LLM_CASE_DEADLINE")
        key = call.call_id if call else f"llm:{self._call_count + 1}"
        binding: dict[str, JsonValue] = {"call_id": key}
        delivery = model_delivery.get()
        if delivery is not None and delivery.role == role:
            binding["invocation"] = delivery.invocation
        if call:
            binding.update(
                case_id=call.case_id, goal_id=call.goal_id,
                assignment_ref=call.assignment_ref, round=call.round, attempt=call.attempt,
            )
        failure: ModelCallFailed | None = None
        outcome = "INTERRUPTED"
        request_id = None
        response_id = None
        usage = None
        finish_reason = None
        action_kind = None
        dispatched = False
        confirming = False
        started = monotonic()
        raw = None
        parsed_proposal = None
        json_repair_kind = None
        system = schema_json = ""
        content = b""
        try:
            async with (
                timeout(seconds),
                AsyncOpenAI(
                    api_key=self._api_key, base_url=self._base_url, max_retries=0,
                    timeout=httpx.Timeout(seconds, connect=min(CONNECT_TIMEOUT_SECONDS, seconds)),
                ) as client,
            ):
                if call is not None:
                    payload = call.project(call.prepare())
                    instructions = call.instructions()
                if (
                    role == "diagnosis.verifier" and isinstance(payload, dict)
                    and isinstance(payload.get("progress"), VerificationProgress)
                ):
                    progress_view = to_jsonable_python(payload["progress"])
                    progress_view["admitted_assessments"] = _compact_assessment_records(
                        progress_view["admitted_assessments"],
                    )
                    payload = {**payload, "progress": progress_view}
                if role == "diagnosis.general" and isinstance(payload, dict):
                    context = payload.get("context_pack")
                    if isinstance(context, dict):
                        payload = {
                            **payload,
                            "context_pack": _compact_diagnosis_view(
                                context, payload.get("decision_input"),
                            ),
                            "feedback": _compact_verification_feedback(payload.get("feedback")),
                        }
                content = to_json(payload)
                wire_schema = _compact_schema(schema.model_json_schema()) if schema else tools
                schema_json = json.dumps(wire_schema, separators=(",", ":"))
                system = (
                    instructions + "\nOutput JSON Schema:\n" + schema_json if schema else instructions
                )
                system_bytes = system.encode()
                tool_bytes = schema_json.encode() if tools is not None else b""
                if len(content) + len(system_bytes) + len(tool_bytes) > MAX_INPUT_BYTES:
                    raise ModelCallFailed("LLM_INPUT_LIMIT")
                if self.remaining_seconds() <= 0:
                    raise ModelCallFailed("LLM_CASE_DEADLINE")
                quota = {BudgetResource.LLM_CALL: 1}
                precharged = self._case_budget_bound and call is not None and call.precharged
                if not precharged:
                    self.budget.reserve(key, quota)
                    self.budget.commit(key, quota)
                if call:
                    call.on_dispatch()
                feedback = (
                    payload.get("evidence_access_feedback") if isinstance(payload, dict) else None
                )
                admission_correction = {
                    name: payload[name] for name in (
                        "admission_feedback", "admission_correction", "admission_correction_history"
                    ) if isinstance(payload, dict) and payload.get(name)
                } if role == "diagnosis.general" else {}
                sizes: dict[str, JsonValue] = {
                    "system": len(system_bytes), "instructions": len(instructions.encode()),
                    "schema": len(schema_json.encode()), "payload": len(content),
                    "correction": call.correction_bytes if call else (
                        len(to_json(admission_correction)) if admission_correction else 0
                    ),
                    "evidence_feedback": len(to_json(feedback)) if feedback is not None else 0,
                }
                self._trace.append("llm_started", {
                    **binding, "role": role, "model": definition.model,
                    "role_version": definition.definition_version,
                    "input_sha256": sha256(
                        system_bytes + b"\0" + content + (b"\0" + tool_bytes if tools is not None else b"")
                    ).hexdigest(),
                    "prompt_sha256": sha256(system_bytes).hexdigest(),
                    "schema_sha256": sha256(schema_json.encode()).hexdigest(),
                    "payload_sha256": sha256(content).hexdigest(),
                    "input_component_bytes": sizes,
                    "precharged": precharged,
                    "max_output_tokens": max_output_tokens,
                    "response_format": "json_object" if schema else "tools",
                    "temperature": temperature,
                    "thinking_disabled": thinking_mode == "disabled",
                    "thinking_mode": thinking_mode,
                    "case_call_limit": self.budget.limits[BudgetResource.LLM_CALL],
                    "timeout_seconds": round(seconds, 3),
                })
                self._call_count += 1
                dispatched = True
                if call:
                    call.dispatched = True
                messages = [{"role": "system", "content": system}]
                if tools is not None:
                    messages.extend(payload)
                else:
                    messages.append({"role": "user", "content": content.decode()})
                completion = await client.chat.completions.create(
                    model=definition.model,
                    messages=messages,
                    response_format={"type": "json_object"} if schema else NOT_GIVEN,
                    tools=tools if tools is not None else NOT_GIVEN,
                    # Only OpenAI's documented endpoint is known to support this option.
                    # Other OpenAI-compatible providers may reject unknown parameters.
                    parallel_tool_calls=(
                        False if tools is not None and role == "diagnosis.general"
                        and (self._base_url is None or urlsplit(self._base_url).hostname == "api.openai.com")
                        else NOT_GIVEN
                    ),
                    max_tokens=max_output_tokens,
                    temperature=NOT_GIVEN if temperature is None else temperature,
                    extra_body={"thinking": {"type": thinking_mode}} if thinking_mode else None,
                )
            request_id = _provider_id_digest(getattr(completion, "_request_id", None))
            completion_id = getattr(completion, "id", None)
            response_id = _provider_id_digest(completion_id)
            choices = getattr(completion, "choices", None)
            choice = choices[0] if isinstance(choices, list) and choices else None
            message = getattr(choice, "message", None)
            finish_reason = getattr(choice, "finish_reason", None)
            if delivery is not None and delivery.role == role:
                trusted = (
                    isinstance(completion_id, str) and bool(completion_id.strip())
                    and getattr(completion, "object", None) == "chat.completion"
                    and getattr(message, "role", None) == "assistant"
                    and finish_reason in {
                        "stop", "tool_calls", "length", "content_filter", "function_call",
                    }
                )
                if not trusted:
                    raise ModelCallFailed(
                        "INCOMPLETE_MODEL_RESPONSE", stage="MODEL_TRANSPORT", retryable=True,
                    )
                confirming = True
                delivery.acknowledge(messages)
                confirming = False
            if completion_usage := getattr(completion, "usage", None):
                usage = _usage_tokens(completion_usage)
            raw = getattr(message, "content", None)
            if tools is not None:
                if (choice is None or finish_reason not in {"stop", "tool_calls"}
                        or getattr(choice.message, "refusal", None)
                        or (finish_reason == "tool_calls" and not choice.message.tool_calls)):
                    raise ModelCallFailed(
                        "INCOMPLETE_MODEL_RESPONSE", stage="MODEL_TRANSPORT",
                        retryable=finish_reason in {None, "stop"},
                    )
                outcome = "VALIDATED"
                return choice.message.model_dump(exclude_unset=True, exclude_none=True)
            if finish_reason != "stop" or not raw or getattr(choice.message, "refusal", None):
                raise ModelCallFailed(
                    "INCOMPLETE_MODEL_RESPONSE", stage="MODEL_TRANSPORT",
                    retryable=finish_reason in {None, "stop"},
                )
            parsed_raw, json_repair_kind = _parse_model_json(
                raw, repair_duplicate_keys=role == "diagnosis.verifier",
            )
            result = schema.model_validate(json.loads(parsed_raw))
            if isinstance(result, VerificationTurnProposal):
                action_kind = result.action.kind
                parsed_proposal = result.model_dump(mode="json", exclude_unset=True)
            outcome = "VALIDATED"
            return result
        except ValidationError as exc:
            if not dispatched or confirming:
                raise
            failure = invalid_output(_validation_detail(exc, json.loads(schema_json)))
            raise failure from None
        except ModelCallFailed as exc:
            failure = exc
            raise
        except (OpenAIError, TimeoutError) as exc:
            status = exc.status_code if isinstance(exc, APIStatusError) else None
            retryable = dispatched and (
                isinstance(exc, (APIConnectionError, TimeoutError))
                or status in {408, 429} or (status is not None and 500 <= status < 600)
            ) and self.remaining_seconds() > 0
            if isinstance(exc, TimeoutError) and not retryable:
                code = "LLM_CASE_DEADLINE"
            elif status == 401 or not isinstance(exc, (APIError, TimeoutError)):
                code = "MODEL_AUTHENTICATION_FAILED"
            elif status == 403:
                code = "MODEL_PERMISSION_DENIED"
            else:
                code = type(exc).__name__
            failure = ModelCallFailed(
                code, code=code, retryable=retryable,
                stage="MODEL_TRANSPORT" if retryable else "MODEL_DISPATCH",
            )
            raise failure from None
        except Exception:
            if not dispatched or confirming:
                raise
            failure = ModelCallFailed("MODEL_CLIENT_ERROR", code="MODEL_CLIENT_ERROR")
            raise failure from None
        finally:
            if dispatched:
                debug: dict[str, JsonValue] = {}
                if self._debug is not None and role == "diagnosis.verifier":
                    debug = {"local_debug": self._debug.write_call(
                        binding, system, content, schema_json, raw,
                        failure.detail if failure is not None else (), parsed_proposal,
                    )}
                self._trace.append("llm_finished", {
                    **binding,
                    "outcome": str(failure) if failure is not None else outcome,
                    "stage": failure.stage if failure is not None else None,
                    "code": failure.code if failure is not None else None,
                    "retryable": failure.retryable if failure is not None else False,
                    "request_id_sha256": request_id,
                    "response_id_sha256": response_id,
                    "action_kind": action_kind,
                    "json_repaired": json_repair_kind is not None,
                    "json_repair_kind": json_repair_kind,
                    "finish_reason": finish_reason if finish_reason in {
                        "stop", "length", "content_filter", "tool_calls", "function_call",
                    } else None,
                    "usage": usage,
                    "elapsed_seconds": round(monotonic() - started, 3),
                    "remaining_calls": self.remaining_calls(),
                    **({"detail": list(failure.detail)} if failure and failure.detail else {}),
                    **debug,
                })


def _provider_id_digest(value: str | None) -> str | None:
    return sha256(value.encode()).hexdigest() if isinstance(value, str) else None



def _usage_tokens(usage: CompletionUsage) -> dict[str, JsonValue]:
    counters: dict[str, JsonValue] = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if type(value := getattr(usage, name, None)) is int:
            counters[name] = value
    for group, names in (
        ("prompt_tokens_details", ("cached_tokens", "audio_tokens")),
        ("completion_tokens_details", (
            "accepted_prediction_tokens", "audio_tokens", "reasoning_tokens",
            "rejected_prediction_tokens",
        )),
    ):
        details = getattr(usage, group, None)
        reported: dict[str, JsonValue] = {
            name: value for name in names if type(value := getattr(details, name, None)) is int
        }
        if reported:
            counters[group] = reported
    return counters
