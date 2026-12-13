"""Bounded Chat Completions for structured output and native tool conversations."""

from __future__ import annotations

import json
import re
from asyncio import sleep, timeout
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue, ValidationError
from pydantic_core import to_json

from anthill.case.budget import BudgetLedger, wire_balance
from anthill.case.evidence_access import EvidenceAccess
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.exceptions import AgentBackendUnavailable, ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    _remove_json_trailing_commas,
    validate_tool_history,
)
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import (
    CASE_MODEL_CALL_LIMIT,
    CASE_MODEL_SECONDS,
    NativeHistoryBatch,
    delivered_reference_identities,
    disclosed_materials,
    grouped_interaction_archive,
    model_delivery,
    request_material,
    scoping_interaction_archive,
    verification_model_call,
)
from anthill.diagnosis.agents.validation import invalid_output, schema_issue
from anthill.diagnosis.agents.validation import validation_detail as _validation_detail
from anthill.infrastructure.agent_backends.model_debug import (
    LocalGroupedInteractionArchive,
    LocalModelDebugArchive,
    _grouped_argument_inspection,
    _unsafe_interaction_value,
)

if TYPE_CHECKING:
    from openai.types.completion_usage import CompletionUsage

MAX_OUTPUT_TOKENS = 6000
THINKING_MAX_OUTPUT_TOKENS = 16000
MAX_INPUT_BYTES = 2_000_000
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


def _parse_model_json(raw: str) -> tuple[str, str | None]:
    """Accept one complete JSON object and apply bounded syntax repairs."""
    def parse(candidate: str) -> object:
        return json.loads(
            candidate, object_pairs_hook=_unique_json_object, parse_constant=_invalid_json_constant,
        )

    wrapper = re.fullmatch(r"[ \t\r\n]*```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t\r\n]*", raw, re.DOTALL)
    if wrapper is not None:
        raw = wrapper[1]
    try:
        value = parse(raw)
        if not isinstance(value, dict):
            raise invalid_output((schema_issue("json_object_required", "$", "Return one JSON object."),))
        return raw, "CODE_FENCE" if wrapper else None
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
                value = parse(candidate)
                if not isinstance(value, dict):
                    continue
            except (json.JSONDecodeError, RecursionError):
                continue
            return candidate, kind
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


def _unsafe_grouped_assistant(item: dict, api_key: str | None) -> bool:
    # Do not repair the wire. Inspect a recoverable lexical object under the
    # same lossless acceptance policy as the private grouped archive.
    inspected = []
    for call in item.get("tool_calls") or ():
        function = call.get("function")
        raw = function.get("arguments") if isinstance(function, dict) else None
        if not isinstance(raw, str) or _grouped_argument_inspection(raw, api_key) is not None:
            return True
        inspected.append({**call, "function": {**function, "arguments": "{}"}})
    return _unsafe_interaction_value({**item, "tool_calls": inspected}, api_key)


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
        context_limit_tokens: int | None = None,
        max_input_bytes: int | None = None,
        provider_input_token_count: Callable[[list[dict], list[dict]], int] | None = None,
    ) -> None:
        if context_limit_tokens is not None and context_limit_tokens < 1:
            raise ValueError("context_limit_tokens must be positive")
        if max_input_bytes is not None and (type(max_input_bytes) is not int or max_input_bytes < 1):
            raise ValueError("max_input_bytes must be a positive integer")
        self._max_input_bytes = max_input_bytes
        self._context_limit_tokens = context_limit_tokens
        self._provider_input_token_count = provider_input_token_count
        self._trace = trace
        self._api_key = api_key
        self._base_url = base_url
        self._deepseek_thinking = deepseek_thinking
        self._model = model
        self._debug = (
            LocalModelDebugArchive(local_debug_dir, trace.case_id, api_key)
            if local_debug_dir is not None else None
        )
        self._scoping_archive: LocalModelDebugArchive | None = None
        self._roles = roles if roles is not None else AgentRoleRegistry.from_package()
        self.budget = BudgetLedger({BudgetResource.LLM_CALL: CASE_MODEL_CALL_LIMIT})
        self._deadline: float | None = monotonic() + MAX_CASE_SECONDS
        self._case_budget_bound = False
        self._call_count = 0

    def store_scoping_interaction(
        self, kind: str, binding: dict, payload: dict, *, max_records: int | None,
    ) -> dict:
        """Write scoped public exchange data to the existing private archive boundary."""
        archive = self._private_scoping_archive(max_records)
        return ({"status": "ARCHIVE_UNAVAILABLE"} if archive is None
                else archive.write_scoping_interaction(kind, binding, payload))

    def _private_scoping_archive(self, max_records: int | None) -> LocalModelDebugArchive | None:
        if self._scoping_archive is None:
            self._scoping_archive = scoping_interaction_archive(
                self._trace, self._api_key, max_records=max_records,
            )
        return self._scoping_archive

    def scoping_interaction_room(self, *, max_records: int | None) -> tuple[int | None, int]:
        """No archive (for example no Case store) has no writable capacity."""
        archive = self._private_scoping_archive(max_records)
        return (0, 0) if archive is None else archive.scoping_interaction_room()

    def grouped_interaction_archive(
        self, role: str, actor: str,
    ) -> LocalGroupedInteractionArchive | None:
        return grouped_interaction_archive(self._trace, self._api_key, role, actor)

    def bind_case_budget(self, budget: BudgetLedger, deadline: float | None) -> None:
        self.budget = budget
        self._case_budget_bound = True
        # The Host owns the bound Case deadline. The SDK default is for standalone use.
        self._deadline = deadline

    def remaining_calls(self) -> int:
        return self.budget.available(BudgetResource.LLM_CALL)

    def remaining_seconds(self) -> float | None:
        return None if self._deadline is None else max(0.0, self._deadline - monotonic())

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T]
    ) -> T:
        if role in {"diagnosis.general", "diagnosis.verifier"}:
            raise ModelCallFailed(
                "NATIVE_TOOLS_REQUIRED", code="NATIVE_TOOLS_REQUIRED", stage="HOST_DISPATCH",
            )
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
                return await self._propose_once(
                    role, instructions, payload, schema, tools=tools, transport_attempt=attempt + 1,
                )
            except ModelCallFailed as exc:
                delay = 2 ** attempt
                if (
                    exc.stage != "MODEL_TRANSPORT" or not exc.retryable
                    or (delivery is not None and delivery.confirmed)
                    or attempt == retries
                    or (
                        not delivery.retry_available()
                        if delivery and delivery.retry_available is not None
                        else (delivery is None or delivery.charge is None) and self.remaining_calls() <= 0
                    )
                    or ((left := self.remaining_seconds()) is not None and left <= delay)
                ):
                    raise
                self._trace.append("llm_retry", {
                    "role": role, "attempt": attempt + 1, "delay_seconds": delay,
                    "code": exc.code, "remaining_calls": wire_balance(self.remaining_calls()),
                })
                await sleep(delay)
                if delivery and delivery.retry:
                    payload = delivery.retry(payload, attempt + 1)
        raise AssertionError("unreachable")

    async def _propose_once(
        self, role: str, instructions: str, payload: object, schema: type[BaseModel] | None,
        *, tools: list[dict] | None = None, transport_attempt: int = 1,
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
        single_action = tools is not None and role in {"diagnosis.general", "diagnosis.verifier"}
        thinking_mode = None
        if is_deepseek_endpoint(self._base_url):
            thinking_mode = "enabled" if self._deepseek_thinking else "disabled"
        thinking = thinking_mode == "enabled"
        temperature = None if thinking else 0
        max_output_tokens = THINKING_MAX_OUTPUT_TOKENS if thinking else MAX_OUTPUT_TOKENS
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        left = self.remaining_seconds()
        limit = definition.max_seconds
        if (
            definition.handoff_timeout_seconds is not None
            and tools and len(tools) == 1 and tools[0]["function"]["name"] == "handoff"
        ):
            limit = definition.handoff_timeout_seconds
        seconds = limit if left is None else min(limit, left)
        if seconds <= 0:
            raise ModelCallFailed("LLM_CASE_DEADLINE")
        key = call.call_id if call else f"llm:{self._call_count + 1}"
        binding: dict[str, JsonValue] = {"call_id": key, "transport_attempt": transport_attempt}
        delivery = model_delivery.get()
        if delivery is not None and delivery.role == role:
            binding.update(invocation=delivery.invocation, actor=delivery.actor or role)
        if call:
            binding.update(
                case_id=call.case_id, request_ref=call.request_ref,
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
        wire_block: ModelCallFailed | None = None
        started = monotonic()
        raw = None
        json_repair_kind = None
        provider_http_status: int | None = None
        sent_messages: list[dict] | None = None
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
                if tools is not None:
                    validate_tool_history(payload)
                wire_schema = _compact_schema(schema.model_json_schema()) if schema else tools
                schema_json = json.dumps(wire_schema, separators=(",", ":"))
                system = (
                    instructions + "\nOutput JSON Schema:\n" + schema_json if schema else instructions
                )
                system_bytes = system.encode()
                tool_bytes = schema_json.encode() if tools is not None else b""
                input_cap = MAX_INPUT_BYTES if self._max_input_bytes is None else self._max_input_bytes
                payload_capacity = input_cap - len(system_bytes) - len(tool_bytes)
                def messages_for(candidate: object, serialized: bytes) -> list[dict]:
                    system_message = {"role": "system", "content": system}
                    if tools is not None:
                        assert isinstance(candidate, list)
                        return [system_message, *candidate]
                    return [system_message, {"role": "user", "content": serialized.decode()}]

                active_delivery = delivery if delivery is not None and delivery.role == role else None

                names = getattr(self._trace, "material_refs", None) if active_delivery and tools else None

                def rendered(
                    candidate: object,
                    history_selection: tuple[NativeHistoryBatch, ...] | None = None,
                ) -> tuple[object, bytes] | None:
                    if isinstance(candidate, list) and active_delivery is not None:
                        candidate = active_delivery.render(
                            candidate, history_selection=history_selection,
                        )
                    elif (isinstance(candidate, dict) and active_delivery is not None
                          and role.startswith("diagnosis.") and ("context_pack" in candidate or "context" in candidate)):
                        [message] = active_delivery.bind_projection([{"role": "user"}], candidate, ())
                        candidate = json.loads(message["content"])
                    serialized = to_json(candidate)
                    measured = messages_for(candidate, serialized)
                    if names is not None and (len(serialized) > payload_capacity or self._provider_input_token_count):
                        measured = names.preview(measured)
                        serialized = to_json(measured[1:])
                    if len(serialized) > payload_capacity:
                        return None
                    if self._context_limit_tokens is not None and self._provider_input_token_count is not None:
                        count = self._provider_input_token_count(measured, tools or [])
                        if type(count) is not int or count < 0:
                            raise ModelCallFailed("PROVIDER_INPUT_TOKEN_COUNT_INVALID",
                                                  code="PROVIDER_INPUT_TOKEN_COUNT_INVALID")
                        if count + max_output_tokens > self._context_limit_tokens:
                            return None
                    return candidate, serialized

                def fit_rendered(candidate: object) -> tuple[object, bytes] | None:
                    if (
                        isinstance(candidate, list) and active_delivery is not None
                        and active_delivery.history is not None
                    ):
                        if fitted := rendered(candidate):
                            return fitted
                        selected: tuple[NativeHistoryBatch, ...] = ()
                        # Fit whole exchanges; a large newer exchange must not
                        # make a smaller older exchange impossible to retain.
                        for batch in reversed(active_delivery.eligible_history):
                            if rendered(candidate, (batch, *selected)) is not None:
                                selected = (batch, *selected)
                        return rendered(candidate, selected)
                    return rendered(candidate)

                def fits(candidate: object) -> bool:
                    return fit_rendered(candidate) is not None

                if (
                    isinstance(payload, list) and active_delivery is not None
                    and active_delivery.history is not None
                ):
                    payload = active_delivery.prepare_native_current(payload)
                if delivery is not None and delivery.role == role and delivery.prepare is not None:
                    payload = delivery.prepare(payload, fits)
                allow_pool_batch = (
                    role == "diagnosis.general" and delivery is not None
                    and delivery.role == role and delivery.allow_pool_batch
                )
                allow_verification_batch = tools is not None and call is not None
                provider_single_action = (
                    single_action and not (allow_pool_batch or allow_verification_batch)
                    and client.base_url.host == "api.openai.com"
                )
                terminal_tools = bool(single_action and tools) and all(
                    tool["function"]["name"] in (
                        {"report"} if allow_verification_batch
                        else {"respond", "report"}
                    ) for tool in tools
                )
                provider_requires_terminal_tool = terminal_tools and (
                    provider_single_action or thinking_mode == "disabled"
                    or allow_verification_batch and client.base_url.host == "api.openai.com"
                )
                if tools is not None:
                    schema_json = json.dumps(tools, separators=(",", ":"))
                    tool_bytes = schema_json.encode()
                    payload_capacity = input_cap - len(system_bytes) - len(tool_bytes)
                fitted = fit_rendered(payload)
                if fitted is None:
                    self._trace.append("llm_input_limit", {
                        "role": role, "application_limit_bytes": input_cap,
                        "provider_context_tokens": self._context_limit_tokens,
                        "provider_preflight": self._context_limit_tokens is not None
                            and self._provider_input_token_count is not None,
                    })
                    raise ModelCallFailed("LLM_INPUT_LIMIT")
                final_payload, content = fitted
                if self.remaining_seconds() == 0:
                    raise ModelCallFailed("LLM_CASE_DEADLINE")
                messages = messages_for(final_payload, content)
                if tools is not None:
                    validate_tool_history(messages)

                def check_authority(actual: list[dict]) -> None:
                    assert active_delivery is not None
                    active_delivery.check_wire_authority(actual)
                    unsafe_assistant = (
                        _unsafe_grouped_assistant
                        if active_delivery.history is not None else _unsafe_interaction_value
                    )
                    if active_delivery.explicit_native and any(
                        item.get("role") == "assistant"
                        and unsafe_assistant(item, self._api_key)
                        for item in actual
                    ):
                        raise ModelCallFailed(
                            "MODEL_WIRE_HISTORY_UNSAFE", code="MODEL_WIRE_HISTORY_UNSAFE",
                            stage="HOST_DISPATCH",
                        )

                if active_delivery is not None and (
                    active_delivery.authorize_wire is not None or active_delivery.explicit_native
                ):
                    check_authority(messages)

                # Bind the exact SDK projection to the authorized canonical messages.
                # Delivery proofs and native history retain their original identities.
                wire_messages = messages
                if active_delivery is not None and tools is not None and names is not None:
                    wire_messages, active_delivery.resolve_material = names.project(messages)
                    if wire_messages != messages and active_delivery.history is not None:
                        active_delivery.bind_short_wire(messages, wire_messages)
                    content = to_json(wire_messages[1:])
                    if len(content) > payload_capacity:
                        raise ModelCallFailed("LLM_INPUT_LIMIT")

                async def authorize_http(request: httpx.Request) -> None:
                    nonlocal dispatched, wire_block, sent_messages
                    if delivery is not None and delivery.role == role:
                        try:
                            actual = json.loads(request.content)
                            if actual.get("messages") != wire_messages or actual.get("tools") != tools:
                                raise ModelCallFailed(
                                    "SDK_WIRE_CONTENT_CHANGED", code="SDK_WIRE_CONTENT_CHANGED",
                                    stage="HOST_DISPATCH",
                                )
                            check_authority(messages)
                            delivery.record_wire(messages)
                            sent_messages = messages
                        except ModelCallFailed as exc:
                            wire_block = exc
                            self._trace.append("model_wire_blocked", {
                                **binding, "role": role, "code": exc.code,
                            })
                            raise
                    quota = {BudgetResource.LLM_CALL: 1}
                    if call:
                        call.on_dispatch()
                    precharged = self._case_budget_bound and call is not None and call.precharged
                    if delivery is not None and delivery.role == role and delivery.charge is not None:
                        delivery.charge()
                        precharged = True
                    if not precharged:
                        self.budget.reserve(key, quota)
                        self.budget.commit(key, quota)
                    if sent_messages is not None:
                        delivery.dispatch(sent_messages)
                    binding["sdk_body_sha256"] = sha256(request.content).hexdigest()
                    actual_messages = sent_messages if sent_messages is not None else messages
                    measured = actual_messages
                    if active_delivery is not None and active_delivery.explicit_native:
                        measured = [*active_delivery.current_wire_results(actual_messages), actual_messages[-1]]
                    current_input, paired_results = request_material(measured, current_tool_ids=None)
                    current_feedback_bytes, current_raw_bytes = _wire_material_sizes(
                        (current_input, *paired_results),
                    )
                    evidence_feedback_bytes, raw_bytes = current_feedback_bytes, current_raw_bytes
                    native_sizes: dict[str, JsonValue] = {}
                    if active_delivery is not None and active_delivery.explicit_native:
                        users, history_results = disclosed_materials(actual_messages)
                        evidence_feedback_bytes, raw_bytes = _wire_material_sizes((*users, *history_results))
                        native_sizes = {
                            "native_history": len(to_json([
                                msg for msg in actual_messages if msg.get("role") in {"assistant", "tool"}
                            ])),
                            "current_evidence_feedback": current_feedback_bytes,
                            "historical_evidence_feedback": evidence_feedback_bytes - current_feedback_bytes,
                            "current_model_raw_bytes": current_raw_bytes,
                            "historical_model_raw_bytes": raw_bytes - current_raw_bytes,
                            "disclosed_tool_results": len(history_results),
                            "current_tool_results": len(paired_results),
                        }
                    admission_correction = {
                        name: current_input[name] for name in (
                            "admission_feedback", "admission_correction", "admission_correction_history"
                        ) if current_input.get(name)
                    } if role == "diagnosis.general" else {}
                    paired_rejections = [
                        row for row in paired_results if row.get("status") == "REJECTED"
                    ]
                    corrections = (
                        len(to_json(admission_correction)) if admission_correction else 0
                    ) + (len(to_json(paired_rejections)) if paired_rejections else 0)
                    sizes: dict[str, JsonValue] = {
                        "system": len(system_bytes), "instructions": len(instructions.encode()),
                        "schema": len(schema_json.encode()), "payload": len(content),
                        "correction": corrections + (call.correction_bytes if call else 0),
                        "evidence_feedback": evidence_feedback_bytes,
                        "model_raw_bytes": raw_bytes,
                        **native_sizes,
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
                        "application_limit_bytes": input_cap,
                        "application_measured_bytes": len(system_bytes) + len(tool_bytes) + len(content),
                        "provider_context_tokens": self._context_limit_tokens,
                        "provider_preflight": (
                            "TRUSTED_COUNTER" if self._provider_input_token_count is not None
                            and self._context_limit_tokens is not None else "UNKNOWN"
                        ),
                        **({
                            "historical_invocations": [
                                batch.invocation for batch in active_delivery.sent_history(actual_messages)
                            ],
                        } if active_delivery is not None and active_delivery.history is not None else {}),
                        **({"tool_schema_bytes": {
                            tool["function"]["name"]: len(json.dumps(tool, separators=(",", ":")).encode())
                            for tool in tools
                        }} if tools is not None else {}),
                        "precharged": precharged,
                        "max_output_tokens": max_output_tokens,
                        "response_format": "json_object" if schema else "tools",
                        "tool_call_policy": (
                            "HOST_ORDERED_VERIFICATION_BATCH" if allow_verification_batch
                            else "HOST_ORDERED_POOL_BATCH" if allow_pool_batch
                            else "PROVIDER_AND_HOST_SINGLE_ACTION" if provider_single_action
                            else "HOST_SINGLE_ACTION" if single_action
                            else "ROLE_BATCH" if tools is not None else None
                        ),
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

                client._client.event_hooks["request"].append(authorize_http)
                completion = await client.chat.completions.create(
                    model=definition.model,
                    messages=wire_messages,
                    response_format={"type": "json_object"} if schema else NOT_GIVEN,
                    tools=tools if tools is not None else NOT_GIVEN,
                    # The role's Host checks the permitted combinations on every endpoint.
                    parallel_tool_calls=False if provider_single_action else NOT_GIVEN,
                    tool_choice="required" if provider_requires_terminal_tool else NOT_GIVEN,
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
                    dispatched and sent_messages is not None
                    and isinstance(choices, list) and len(choices) == 1
                    and getattr(choice, "index", None) == 0
                    and isinstance(completion_id, str) and bool(completion_id.strip())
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
                if delivery.on_response is not None:
                    delivery.record_response(message.model_dump(exclude_unset=True))
                # Persist the successful attempt before any content-specific receipts
                # or actions. A crash during confirmation leaves only committed facts.
                self._trace.append("model_response_acknowledged", {
                    **binding, "role": role, "request_id_sha256": request_id,
                    "response_id_sha256": response_id, "finish_reason": finish_reason,
                    "reference_identities": delivered_reference_identities(
                        sent_messages, explicit_native=delivery.explicit_native,
                    ),
                })
                delivery.acknowledge(sent_messages, projected=wire_messages)
                confirming = False
            if completion_usage := getattr(completion, "usage", None):
                usage = _usage_tokens(completion_usage)
            raw = getattr(message, "content", None)
            if tools is not None:
                if finish_reason == "length" and not getattr(choice.message, "refusal", None):
                    raise ModelCallFailed(
                        "MODEL_TOOL_RESPONSE_TRUNCATED", code="MODEL_TOOL_RESPONSE_TRUNCATED",
                        stage="TOOL_PROTOCOL",
                    )
                if choice is None or getattr(choice.message, "refusal", None) or finish_reason == "content_filter":
                    raise ModelCallFailed(
                        "MODEL_TOOL_RESPONSE_INCOMPLETE",
                        code="MODEL_TOOL_RESPONSE_INCOMPLETE", stage="TOOL_PROTOCOL",
                    )
                if isinstance(calls := getattr(message, "tool_calls", None), list) and len(calls) == 1:
                    function = getattr(calls[0], "function", None)
                    known = {tool["function"]["name"] for tool in tools}
                    if getattr(function, "name", None) in known:
                        action_kind = function.name
                        raw = function.arguments
                outcome = "RECEIVED"
                return choice.message.model_dump(exclude_unset=True, exclude_none=True)
            if finish_reason != "stop" or not raw or getattr(choice.message, "refusal", None):
                raise ModelCallFailed(
                    "INCOMPLETE_MODEL_RESPONSE", stage="MODEL_TRANSPORT",
                    retryable=finish_reason in {None, "stop"},
                )
            parsed_raw, json_repair_kind = _parse_model_json(raw)
            result = schema.model_validate(json.loads(parsed_raw))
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
            if wire_block is not None:
                raise wire_block from None
            status = exc.status_code if isinstance(exc, APIStatusError) else None
            provider_http_status = status
            provider_context_rejection = status in {400, 413, 422} and getattr(exc, "code", None) in {
                "context_length_exceeded", "max_context_length_exceeded",
            }
            # A definite service refusal confirms no delivery. Return only this
            # attempt's raw lease before the next request is prepared; a timeout
            # or disconnect is not proof of refusal. The LLM debit is unchanged.
            if (
                dispatched and not confirming and (status in {429, 503} or provider_context_rejection)
                and delivery is not None and delivery.role == role
                and delivery.on_transport_rejection is not None
            ):
                delivery.on_transport_rejection(delivery.invocation)
            retryable = dispatched and (
                isinstance(exc, (APIConnectionError, TimeoutError))
                or status in {408, 429} or (status is not None and 500 <= status < 600)
            ) and self.remaining_seconds() != 0
            if isinstance(exc, TimeoutError) and not retryable:
                code = "LLM_CASE_DEADLINE"
            elif status == 401 or not isinstance(exc, (APIError, TimeoutError)):
                code = "MODEL_AUTHENTICATION_FAILED"
            elif status == 403:
                code = "MODEL_PERMISSION_DENIED"
            elif provider_context_rejection:
                code = "PROVIDER_CONTEXT_LIMIT"
            elif status == 402:
                code = "MODEL_BILLING_LIMIT"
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
                        failure.detail if failure is not None else (),
                    )}
                self._trace.append("llm_finished", {
                    **binding,
                    "outcome": str(failure) if failure is not None else outcome,
                    "stage": failure.stage if failure is not None else None,
                    "code": failure.code if failure is not None else None,
                    "retryable": failure.retryable if failure is not None else False,
                    **({"provider_http_status": provider_http_status} if provider_http_status is not None else {}),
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
                    "remaining_calls": wire_balance(self.remaining_calls()),
                    **({"detail": list(failure.detail)} if failure and failure.detail else {}),
                    **debug,
                })


def _wire_material_sizes(payloads: tuple[dict, ...]) -> tuple[int, int]:
    evidence_feedback = [
        feedback for item in payloads
        for node in (item, item.get("context_pack") or item.get("context") or {})
        if isinstance(feedback := node.get("evidence_access_feedback"), dict)
    ]
    from anthill.diagnosis.agents.workbench import material_ranges

    raw_bytes = sum(EvidenceAccess.raw_bytes(row) for row in evidence_feedback)
    raw_bytes += sum(len(r["text"].encode()) for p in payloads for r in material_ranges(p))
    return sum(len(to_json(row)) for row in evidence_feedback), raw_bytes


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
        if group == "prompt_tokens_details" and "cached_tokens" not in reported:
            if type(cached := getattr(usage, "prompt_cache_hit_tokens", None)) is int:
                reported["cached_tokens"] = cached
        if reported:
            counters[group] = reported
    return counters
