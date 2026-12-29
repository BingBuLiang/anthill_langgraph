"""One Chat Completions boundary for authorized Runtime input and native tool output."""

import asyncio
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from hashlib import sha256
from json import dumps, loads
from re import match
from sqlite3 import DatabaseError
from time import monotonic, time
from typing import Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ValidationError

from anthill.agents.models import AgentBlueprint
from anthill.agents.registry import AgentRoleRegistry
from anthill.context.capacity import MAX_INPUT_BYTES, check_wire_size, measure_request
from anthill.context.cognition_projection import cognition_tree
from anthill.context.decision_source import decision_manifest
from anthill.context.feedback import user_message_context
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.exceptions import AgentBackendUnavailable, ModelCallFailed, ProviderError
from anthill.host.inference import current_attempt
from anthill.host.tools import native_actions
from anthill.host.validation import compact_schema

MAX_OUTPUT_TOKENS = 6000
THINKING_MAX_OUTPUT_TOKENS = 16000
CONNECT_TIMEOUT_SECONDS = 20.0


def _unsupported_outputs(message: BaseModel) -> set[str]:
    """Ignore only the exact empty defaults emitted by compatible gateways."""
    fields = message.model_dump(
        mode="json", include={"function_call", "refusal", "audio"}, exclude_unset=True,
    )
    unsupported = {key for key, value in fields.items() if value is not None}
    if fields.get("refusal") == "":
        unsupported.discard("refusal")
    if fields.get("function_call") == {"name": "", "arguments": ""}:
        unsupported.discard("function_call")
    audio = fields.get("audio")
    if (audio == {"id": "", "data": "", "expires_at": 0, "transcript": ""}
            and type(audio["expires_at"]) is int):
        unsupported.discard("audio")
    return unsupported


def _provider_error(error, started):
    import httpx

    status = getattr(error, "status_code", None)
    delay = 0
    if status is not None:
        kind = f"HTTP_{status}"
        retryable = status in {408, 429, 500, 502, 503, 504}
        quota_errors = ("insufficient_quota", "billing_hard_limit_reached", "insufficient_balance")
        if status == 429 and (error.code in quota_errors or error.type in quota_errors):
            retryable = False
        value = error.response.headers.get("retry-after")
        if value:
            try:
                delay = (int(value) if value.isdecimal()
                         else parsedate_to_datetime(value).timestamp() - time())
            except (ValueError, OverflowError, TypeError):
                pass
    else:
        kinds = {
            httpx.ConnectTimeout: "CONNECT_TIMEOUT", httpx.ReadTimeout: "READ_TIMEOUT",
            httpx.NetworkError: "NETWORK_ERROR", httpx.RemoteProtocolError: "REMOTE_PROTOCOL_ERROR",
        }
        kind = next((label for cls, label in kinds.items()
                     if isinstance(error.__cause__, cls)), "UNKNOWN")
        retryable = kind != "UNKNOWN"
    return ProviderError(kind, retryable, status, int((monotonic() - started) * 1000), delay)


def _context_rejected(error) -> bool:
    """Only explicit context-window rejections, never transport or quota failures."""
    if getattr(error, "status_code", None) not in (400, 422):
        return False
    limits = ("context_length_exceeded", "context_window_exceeded")
    if error.code in limits or error.type in limits:
        return True
    if error.code not in (None, "invalid_request_error", "invalid_request"):
        return False
    body = error.body
    message = body.get("message") if isinstance(body, dict) else None
    return isinstance(message, str) and bool(match(
        r"this model's maximum context length is [\d,]+ tokens[.]? "
        r"however, (?:you requested|your messages resulted in) [\d,]+ tokens\b",
        message.strip().lower(),
    ))


def _unsent(code: str) -> ModelCallFailed:
    """The SDK transport has not received this rejected request."""
    return ModelCallFailed(code, code=code, stage="BEFORE_DISPATCH")


def _wire_history(history) -> tuple[list[dict], list[int]]:
    """Project native turns for Chat Completions and track omitted no-action markers."""
    if not isinstance(history, (list, tuple)):
        raise _unsent("INVALID_NATIVE_HISTORY")
    messages, omitted = [], []
    pending: set[str] = set()
    for index, original in enumerate(history):
        if not isinstance(original, dict):
            raise _unsent("INVALID_NATIVE_HISTORY")
        message = original.copy()
        messages.append(message)
        role = message.get("role")
        if role == "assistant" and not pending:
            # Reuse the Host's envelope checks without interpreting function arguments.
            finish = "stop" if message.get("tool_calls", []) == [] else "tool_calls"
            try:
                calls = native_actions(message, finish)
            except ModelCallFailed:
                raise _unsent("INVALID_NATIVE_HISTORY") from None
            if calls:
                pending = {call["id"] for call in calls}
            elif not isinstance(message.get("content"), str):
                raise _unsent("INVALID_NATIVE_HISTORY")
            elif "tool_calls" in message:
                omitted.append(index)
                del message["tool_calls"]
            continue
        if "tool_calls" in message or not isinstance(message.get("content"), str):
            raise _unsent("INVALID_NATIVE_HISTORY")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise _unsent("INVALID_NATIVE_HISTORY")
            pending.remove(call_id)
        elif role != "user" or pending:
            raise _unsent("INVALID_NATIVE_HISTORY")
    if pending:
        raise _unsent("INVALID_NATIVE_HISTORY")
    return messages, omitted


def is_deepseek_endpoint(base_url: str | None) -> bool:
    return urlsplit(base_url or "").hostname == "api.deepseek.com"


class ModelTrace(Protocol):
    case_id: str

    def append(self, kind: str, payload: dict) -> None: ...


class OpenAIStructuredModel:
    """Metered by the caller; never retries behind the execution ledger."""

    allows_absent_content = True

    def __init__(
        self, trace: ModelTrace, *, api_key: str | None, base_url: str | None,
        model: str | None, roles: AgentRoleRegistry, deepseek_thinking: bool = True,
        context_limit_tokens: int | None = None, provider_context_tokens: int | None = None,
        max_input_bytes: int | None = None, max_output_tokens: int | None = None,
        reasoning_effort: str | None = None,
        provider_input_token_count: Callable[[list[dict], list[dict]], int] | None = None,
        validate_input: Callable[[dict], None] | None = None,
    ) -> None:
        for value in (context_limit_tokens, provider_context_tokens, max_input_bytes, max_output_tokens):
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError("provider limits must be positive integers")
        self._trace = trace
        self._api_key = api_key
        self._base_url = base_url
        self._model = model
        self._roles = roles
        self._reasoning_effort = reasoning_effort
        self._thinking = deepseek_thinking if is_deepseek_endpoint(base_url) else None
        default_output = THINKING_MAX_OUTPUT_TOKENS if self._thinking else MAX_OUTPUT_TOKENS
        self._max_output = max_output_tokens if max_output_tokens is not None else default_output
        self._input_limit = max_input_bytes or MAX_INPUT_BYTES
        self._context_limit = min((v for v in (context_limit_tokens, provider_context_tokens)
                                   if v is not None), default=None)
        self._count_input = provider_input_token_count
        self.validate_input = validate_input

    @property
    def token_bound(self) -> int | None:
        """A trusted deployed provider context ceiling, not an estimate from input bytes."""
        return self._context_limit

    async def invoke(
        self, definition: AgentBlueprint, context: dict, tools: list[dict], bound: int,
    ):
        """Return actual input acknowledgments only after the matching SDK response."""
        choice, tokens, submitted = await self._call(
            definition, definition.instructions, context, tools, bound,
        )
        # Keep public prose and actual calls; never replay provider-private reasoning.
        actual = choice.message.model_dump(mode="json", exclude_none=True)
        message = {k: actual[k] for k in ("role", "content", "tool_calls") if k in actual}
        # Preserve the fact of an unsupported output for native validation, without
        # forwarding an unsupported payload (for instance an audio body).
        for key in _unsupported_outputs(choice.message):
            message[key] = None
        if choice.finish_reason == "stop":
            message.setdefault("tool_calls", [])
        accepted = tuple(event["sequence"] for event in submitted.get("events", ()))
        references = tuple(submitted.get("projection", {}).get("material_refs", ()))
        return message, choice.finish_reason, tokens, accepted, references

    async def invoke_proposal[T: BaseModel](
        self, role: str, instructions: str, context: dict, schema: type[T], *, max_tokens: int,
    ) -> tuple[T | None, int | None]:
        """Pre-Case interpretation; callers reserve and settle against the Case budget."""
        name = "interpret_task"
        definition = self._roles.get(role)
        parameters = schema.model_json_schema()
        tool = {"type": "function", "function": {
            "name": name,
            "description": parameters.pop("description"),
            "parameters": compact_schema(parameters),
        }}
        choice, tokens, _ = await self._call(
            definition, instructions, context, [tool], max_tokens, intake=True,
        )
        message = choice.message
        calls = message.tool_calls or ()
        if (message.role != "assistant" or choice.finish_reason != "tool_calls"
                or _unsupported_outputs(message) or not isinstance(calls, list) or len(calls) != 1
                or calls[0].type != "function" or calls[0].function.name != name):
            return None, tokens
        try:
            values = strict_json(calls[0].function.arguments)
            proposal = schema.model_validate(values)
        except (ValidationError, ValueError, RecursionError):
            return None, tokens
        return proposal, tokens

    def measure(self, definition, context, tools, bound):
        return self._render(definition, definition.instructions, context, tools, bound)[0]

    def _render(self, definition, instructions, context, tools, bound, *, intake=False):
        projection = context.get("projection", {})
        history, omitted = _wire_history(projection.get("native_history", ()))
        # The Host checks this revision at dispatch. It is not Agent-visible material.
        revision = projection.get("source_revision")
        memory = []
        if history or revision is not None or "investigation_memory" in projection:
            current = dict(projection)
            if records := current.pop("investigation_memory", None):
                payload = {
                    "notice": current.pop("investigation_guidance"),
                    "investigation_memory": records,
                }
                content = dumps(payload, ensure_ascii=False, allow_nan=False)
                memory.append({"role": "user", "content": content})
            current.pop("source_revision", None)
            if "material_refs" in current:
                current["material_refs"] = [pin for pin in current["material_refs"]
                                            if not pin.startswith("window:")]
            if history:
                current.pop("native_history")
            context = {**context, "projection": current}
        if not intake:
            if "cognition" in projection:
                tree = cognition_tree(context)
                context = {**context, "projection": {**context["projection"], "cognition": tree}}
            context = user_message_context(context)
        messages = [
            {"role": "system", "content": instructions},
            *memory,
            *history,
            {"role": "user", "content": dumps(context, ensure_ascii=False, allow_nan=False)},
        ]
        model = self._model or definition.model
        astra = model.removeprefix("openai/").split(":", 1)[0] == "gpt-6.3-astra"
        routed = astra and urlsplit(self._base_url or "").hostname == "openrouter.ai"
        limit_key = "max_completion_tokens" if astra and not routed else "max_tokens"
        expected = {
            "messages": messages, "tools": tools, limit_key: self._max_output,
            "model": model, "tool_choice": "required" if intake and not self._thinking else "auto",
        }
        settings = {}
        if routed and self._reasoning_effort is not None:
            expected["reasoning"] = {"effort": self._reasoning_effort}
            settings["extra_body"] = {"reasoning": expected["reasoning"]}
        elif self._reasoning_effort is not None:
            settings["reasoning_effort"] = expected["reasoning_effort"] = self._reasoning_effort
        if self._thinking is not None:
            expected["thinking"] = {"type": "enabled" if self._thinking else "disabled"}
            settings["extra_body"] = {"thinking": expected["thinking"]}
        if not self._thinking and not astra:
            settings["temperature"] = expected["temperature"] = 0
        cost = measure_request(
            expected, min(bound, self.token_bound or bound), self._max_output,
            self._input_limit, self._count_input, planning=bool(revision) and not intake,
        )
        settings[limit_key] = expected[limit_key]
        return cost, loads(dumps(expected, allow_nan=False)), settings, history, omitted, revision

    async def _call(self, definition, instructions, context, tools, bound, *, intake=False):
        attempt = None if intake else current_attempt.get()
        binding = {"actor": context.get("instance_handle"), "role": definition.definition_id}
        if attempt is not None:
            if attempt.authorized is not None:
                raise _unsent("DUPLICATE_MODEL_ATTEMPT")
            attempt.authorized = False
            binding.update(turn=attempt.turn, attempt=attempt.number, reservation=attempt.reservation)
            attempt.binding = binding
        try:
            from httpx import AsyncClient, Timeout
            from openai import APIError, AsyncOpenAI
        except ImportError as exc:
            raise AgentBackendUnavailable("Install the agents extra for the provider") from exc
        if not self._api_key:
            raise _unsent("PROVIDER_CREDENTIAL_REQUIRED")
        if type(bound) is not int or bound < 1 or (
            self.token_bound is not None and bound < self.token_bound
        ):
            raise _unsent("COST_BOUND_UNAVAILABLE")
        cost, expected, settings, history, omitted, revision = self._render(
            definition, instructions, context, tools, bound, intake=intake,
        )
        if cost.blocked:
            raise _unsent("LLM_INPUT_LIMIT")
        messages, model = expected["messages"], expected["model"]
        max_tokens = expected.get("max_completion_tokens") or expected.get("max_tokens")
        submitted = None

        async def check_wire(request):
            nonlocal submitted
            if attempt is not None and attempt.launched is not None and (
                attempt.launched.cancelled() or asyncio.current_task().cancelling()
            ):
                raise asyncio.CancelledError
            if submitted is not None:
                raise ModelCallFailed("DUPLICATE_MODEL_DISPATCH")
            try:
                actual = strict_json(request.content)
            except (ValueError, RecursionError, TypeError):
                raise _unsent("SDK_WIRE_CONTENT_CHANGED") from None
            if actual != expected:
                raise _unsent("SDK_WIRE_CONTENT_CHANGED")
            check_wire_size(request.content, self._input_limit)
            if self._api_key.encode() in request.content:
                raise _unsent("MODEL_WIRE_CONTAINS_CREDENTIAL")
            wire_context = strict_json(actual["messages"][-1]["content"])
            # After exact wire verification, only inbox events participate in receipts.
            if not intake and "events" in wire_context:
                wire_context["events"] = [
                    event for event in wire_context["events"]
                    if event.get("type") != "DIAGNOSTIC_REVIEW"
                ]
            decision = None
            if self.validate_input is not None and wire_context.get("instance_handle"):
                try:
                    start = 1
                    if context["projection"].get("investigation_memory"):
                        memory = strict_json(actual["messages"][start]["content"])
                        wire_context["projection"].update(
                            investigation_memory=memory["investigation_memory"],
                            investigation_guidance=memory["notice"],
                        )
                        start += 1
                    if history:
                        # Restore only omitted markers after exact wire verification. The Host
                        # compares this history with a fresh projection for authorization.
                        replay = actual["messages"][start:-1]
                        for index in omitted:
                            replay[index] = {**replay[index], "tool_calls": []}
                        wire_context["projection"]["native_history"] = replay
                    if revision is not None:
                        wire_context["projection"]["source_revision"] = revision
                        # Restore private receipt identities only after exact SDK wire comparison.
                        refs = context["projection"]["material_refs"]
                        wire_context["projection"]["material_refs"] = refs
                    if not intake and "cognition" in context["projection"]:
                        # Bind the verified wire tree to the same flat view the Host revalidates.
                        if wire_context["projection"]["cognition"] != cognition_tree(context):
                            raise _unsent("SDK_WIRE_CONTENT_CHANGED")
                        wire_context["projection"]["cognition"] = context["projection"]["cognition"]
                    self.validate_input(wire_context)
                    if getattr(revision, "decisions", None) is not None:
                        decision = decision_manifest(revision, wire_context, actual["tools"])
                except DatabaseError:
                    raise _unsent("STORAGE_ERROR") from None
                except (ContractViolation, PermissionDenied) as exc:
                    raise ModelCallFailed.authority_changed(exc) from None
            binding["wire_sha256"] = sha256(request.content).hexdigest()
            manifest = {}
            if revision and "presentation" in revision:
                manifest = {
                    "presentation": {**revision["presentation"], "units": revision["units"],
                        "origins": revision["origins"],
                        "dependencies": revision.get("dependencies", []),
                        "delivery_cost": revision.get("delivery_cost", {}),
                        "native": [t for t, _ in revision["units"]
                                   if t not in revision["presentation"]["folded"]],
                        "refs": context["projection"]["material_refs"],
                        "events": [event["sequence"] for event in context["events"]],
                        "input_limit": cost.hard, "work_limit": cost.work, "byte_limit": cost.byte_limit,
                        "input_digest": cost.wire_digest,
                        "output_reserve": max_tokens, "safety_reserve": cost.safety,
                    }
                }
                if decision is not None:
                    manifest["presentation"]["decision"] = decision
            self._trace.append("provider_request", {
                **manifest,
                **binding, "request_bytes": len(request.content),
                "input_tokens": cost.tokens, "count_method": cost.method, "model": model,
                "message_content_bytes": sum(
                    len((message.get("content") or "").encode()) for message in actual["messages"]
                ),
            })
            # Synchronous launch boundary. No await between validation, audit and grant.
            submitted = wire_context
            if attempt is not None:
                attempt.authorized = True
                if attempt.launched is not None:
                    attempt.launched.set_result(None)

        started = monotonic()
        try:
            # The enclosing Case bounds the full call; the transport also bounds connect.
            async with AsyncOpenAI(
                api_key=self._api_key, base_url=self._base_url, max_retries=0,
                http_client=AsyncClient(
                    event_hooks={"request": [check_wire]},
                    timeout=Timeout(None, connect=CONNECT_TIMEOUT_SECONDS),
                    trust_env=False,
                ),
            ) as client:
                response = await client.chat.completions.create(
                    model=model, messages=messages, tools=tools,
                    tool_choice=expected["tool_choice"], **settings,
                )
                tokens = response.usage.total_tokens if response.usage is not None else None
                if attempt is not None:
                    # Client teardown and malformed choices can still fail after known usage.
                    attempt.tokens = tokens
                if submitted is None:
                    # A response without a grant is never proof of non-dispatch.
                    if attempt is not None:
                        attempt.authorized = None
                    raise ModelCallFailed("INVALID_MODEL_OUTPUT")
        except APIError as error:
            # The SDK wraps request-hook failures as connection errors.
            if isinstance(error.__cause__, (ModelCallFailed, DatabaseError)):
                raise error.__cause__ from None
            if submitted is not None and _context_rejected(error):
                if attempt is None:
                    self._trace.append("provider_failure", {**binding, "reason_code": "LLM_INPUT_LIMIT"})
                raise ModelCallFailed("LLM_INPUT_LIMIT", stage="PROVIDER_REJECTED") from None
            failure = _provider_error(error, started)
            if attempt is None:
                self._trace.append("provider_failure", {**binding, **failure.audit})
            raise failure from None
        if len(response.choices) != 1:
            raise ModelCallFailed("INVALID_MODEL_OUTPUT")
        choice = response.choices[0]
        audit = {**binding, "usage_tokens": tokens, "finish_reason": choice.finish_reason}
        if response.usage is not None:
            audit["prompt_tokens"] = response.usage.prompt_tokens
        acknowledged = [
            [item["turn"], item["ordinal"]]
            for item in submitted.get("projection", {}).get("feedback", ())
            if isinstance(item, dict) and isinstance(item.get("turn"), str)
            and type(item.get("ordinal")) is int
        ]
        if acknowledged:
            audit["acknowledged_feedback"] = acknowledged
        if attempt is None:
            self._trace.append("provider_response", audit)
        else:
            attempt.response = audit
        return choice, tokens, submitted
