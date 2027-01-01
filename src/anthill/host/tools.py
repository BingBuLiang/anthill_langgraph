"""Shared validation and replay for provider-native function calls."""

from collections.abc import Callable
from hashlib import sha256
from json import JSONDecodeError
from re import compile as pattern
from re import fullmatch

from pydantic import ValidationError
from pydantic_core import to_json

from anthill.communication.tools import MESSAGE_TOOLS
from anthill.contracts.base import DuplicateJSONKey, StrictModel, strict_json
from anthill.host.exceptions import ModelCallFailed
from anthill.host.history import GENERAL, SCOPING, VERIFIER
from anthill.host.validation import compact_schema, schema_issue, validation_detail


def tool_failure(
    code: str, path: str, message: str, *, stage: str = "TOOL_PROTOCOL"
) -> ModelCallFailed:
    issue = {**schema_issue(code, path, message), "stage": stage}
    return ModelCallFailed(
        f"INVALID_MODEL_OUTPUT: {message}",
        code=code,
        stage=stage,
        retryable=True,
        detail=(issue,),
    )


def tool_calls(message: dict) -> list[dict]:
    """Validate replay-critical fields before executing any member of a batch."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise tool_failure(
            "INVALID_TOOL_ENVELOPE", "role", "Return an assistant function-call message."
        )
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        raise tool_failure("TOOL_CALL_REQUIRED", "tool_calls", "Choose an exposed tool.")
    seen = set()
    for index, call in enumerate(calls):
        path = f"tool_calls[{index}]"
        if not isinstance(call, dict) or call.get("type") != "function":
            raise tool_failure("INVALID_TOOL_CALL", path, "Submit a function tool call.")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
            raise tool_failure(
                "INVALID_TOOL_CALL_ID", path + ".id", "Calls require unique provider IDs."
            )
        seen.add(call_id)
        function = call.get("function")
        if (
            not isinstance(function, dict)
            or not isinstance(name := function.get("name"), str)
            or not fullmatch(
                r"[A-Za-z0-9_-]{1,64}",
                name,
            )
        ):
            raise tool_failure(
                "INVALID_TOOL_NAME", path + ".function.name", "Choose an exposed function name."
            )
        if not isinstance(function.get("arguments"), str):
            raise tool_failure(
                "INVALID_TOOL_CALL", path + ".function.arguments", "Supply arguments as JSON."
            )
    return calls


_MAX_ARGUMENT_BYTES = 65_536


def require_exposed(names: tuple[str, ...], exposed: set[str]) -> None:
    if any(name not in exposed for name in names):
        raise tool_failure(
            "TOOL_NOT_EXPOSED",
            "function.name",
            "The requested function is unavailable. Choose a tool declared in this turn.",
        )


def tool_arguments(
    call: dict,
    exposed: set[str],
    *,
    audit: Callable[[dict], None] | None = None,
    resolve_material: Callable[[dict], dict] | None = None,
) -> tuple[str, dict]:
    function = call["function"]
    name = function["name"]
    require_exposed((name,), exposed)
    raw = function["arguments"]
    original = raw.encode(errors="surrogatepass")
    outcome = "PARSED"
    try:
        if len(original) > _MAX_ARGUMENT_BYTES:
            raise tool_failure(
                "TOOL_ARGUMENTS_TOO_LARGE",
                "$",
                "Submit a smaller tool payload.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
        try:
            arguments = strict_json(raw)
        except DuplicateJSONKey:
            raise tool_failure(
                "duplicate_json_key", "$", "Use each argument key only once.",
                stage="TOOL_ARGUMENT_VALIDATION",
            ) from None
        except JSONDecodeError as exc:
            failure = tool_failure(
                "json_invalid", "$",
                f"Invalid JSON at line {exc.lineno}, column {exc.colno}. "
                "Not executed. Resend one complete JSON object.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
            failure.detail[0].update(line=exc.lineno, column=exc.colno)
            raise failure from None
        if not isinstance(arguments, dict):
            raise tool_failure(
                "ARGUMENT_OBJECT_REQUIRED",
                "$",
                "Supply an argument object.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
        if resolve_material is not None:
            arguments = resolve_material(arguments)
    except ModelCallFailed as exc:
        outcome = exc.code
        raise
    except (ValueError, RecursionError):
        outcome = "json_invalid"
        raise tool_failure(
            outcome,
            "$",
            "Supply a JSON object with finite numbers and bounded nesting. "
            "The action was not executed. Correct the arguments or choose an available action.",
            stage="TOOL_ARGUMENT_VALIDATION",
        ) from None
    finally:
        if audit is not None:
            audit(
                {
                    "tool": name,
                    "call_id": call["id"],
                    "parse_outcome": outcome,
                    "argument_bytes": len(original),
                    "argument_sha256": sha256(original).hexdigest(),
                }
            )
    return name, arguments


def tool_result(call_id: str, result: dict) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": to_json(result).decode()}


def native_actions(message: dict, finish_reason: str) -> list[dict]:
    """Fail closed on an incomplete or unbindable batch before any action is applied."""
    if (
        not isinstance(message, dict)
        or message.get("role") != "assistant"
        or any(key in message for key in ("function_call", "refusal", "audio"))
        or (message.get("content") is not None and not isinstance(message["content"], str))
    ):
        raise tool_failure("INVALID_TOOL_ENVELOPE", "message", "Invalid assistant response.")
    if finish_reason == "stop" and message.get("tool_calls", []) == []:
        return []
    if finish_reason != "tool_calls":
        raise tool_failure("INCOMPLETE_RESPONSE", "finish_reason", "No complete action batch.")
    return tool_calls(message)


TOOL_CALL_IN_CONTENT = "TOOL_CALL_IN_CONTENT"
_CALL = pattern(r'(?:^|\n)[ \t]*<([a-zA-Z_][\w.-]*)"?>\s*(?=<parameter name=")')
_PARAMETER = pattern(r'<parameter name="([^"]+)">')
_END_PARAMETER = pattern(r'</(｜｜DSML｜｜ )?parameter>\s*')


def detect_tool_call_in_content(message, finish_reason, *, menu) -> str | None:
    """Return only the offered name. Never reconstruct arguments from assistant text."""
    if finish_reason != "stop" or message.get("tool_calls"):
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    text = content.strip()
    block = _CALL.search(text)
    if not block:
        return None
    prefix = text[:block.start()].strip()
    if prefix:
        # Decision history itself imports native_actions during initialization.
        from anthill.context.decision_selection import classify

        if not prefix.startswith(("<assessment>", "<gap>", "<plan>")) or not classify(prefix):
            return None
    name = block[1]
    fields = next((tool["function"]["parameters"].get("properties", {}) for tool in menu
                   if tool["function"]["name"] == name), {})
    seen = set()
    pos = block.end()
    while opening := _PARAMETER.match(text, pos):
        if opening[1] not in fields or opening[1] in seen:
            return None
        seen.add(opening[1])
        end = _END_PARAMETER.search(text, opening.end())
        if not end or "<" in text[opening.end():end.start()]:
            return None
        pos = end.end()
        if pos + len(name) + 3 == len(text) and text.endswith(f"</{name}>"):
            return name
        if end[1] and pos == len(text):  # Provider left a DSML terminator without the outer close.
            return name
    return None


def protocol_feedback(name):
    return {
        "cause_code": TOOL_CALL_IN_CONTENT, "tool_name": name,
        "guidance": f"Your previous response placed a call to '{name}' in assistant text. "
                    "No native tool call was received. The tool was not executed. "
                    "Use the native tool-calling interface in the current request and supply "
                    "arguments through its defined parameters. Do not write tool calls or "
                    "parameter markup in assistant text.",
    }


class Wait(StrictModel):
    """Request suspension after this batch until new input arrives. Open requests stay
    active. Pending input or a correctable report rejection can keep you runnable."""


ACTIONS = {**MESSAGE_TOOLS, "wait": Wait}


def _declare_action_metadata():
    from anthill.tools.registry import declare_metadata

    for name in ACTIONS:
        declare_metadata(name, {"foldable": True})


_declare_action_metadata()


def enabled_actions(tool_tags):
    return MESSAGE_TOOLS.keys() | (ACTIONS.keys() & set(tool_tags))


def hidden_actions(tool_tags, capability, *, owner, inbound, outbound):
    """Shared Host menu constraints for an active assignment."""
    hidden = ACTIONS.keys() - enabled_actions(tool_tags)
    if capability == SCOPING:
        hidden.add("request")
    if capability in {SCOPING, GENERAL}:
        hidden.add("inform")
    if capability in {GENERAL, VERIFIER}:
        hidden.add("handoff")
    if not inbound:
        hidden.add("report")
    if not outbound:
        hidden.add("cancel_request")
    if not owner:
        hidden.update(("handoff", "save_diagnosis", "finish_diagnosis"))
    return hidden


def action_tools(capability=None):
    tools = []
    for name, model in ACTIONS.items():
        schema = model.model_json_schema()
        if name == "request" and capability == VERIFIER:
            schema["description"] = (
                "Request physical topology exploration from Scoping when gaps or uncertainty "
                "affect your investigation. "
                "Provide targets or instruction. Returns an open request ID and delivery status."
            )
            fields = schema["properties"]
            fields["receiver"]["description"] = "Only diagnosis.scoping is available."
            fields["hypothesis"]["description"] = "Omit for Scoping."
            fields["instruction"]["description"] = "Describe the physical topology question."
        tools.append({"type": "function", "function": {
            "name": name, "description": schema.pop("description"), "parameters": compact_schema(schema),
        }})
    return tools


def native_action(call: dict, tools) -> tuple[str, dict]:
    name, arguments = tool_arguments(call, ACTIONS.keys() | set(tools))
    return name, validate_action(name, arguments)


def validate_action(name, arguments):
    if name not in ACTIONS:
        return arguments
    model = ACTIONS[name]
    try:
        parsed = model.model_validate(arguments, strict=True)
    except ValidationError as error:
        raise ModelCallFailed(
            "INVALID_ACTION", code="INVALID_ACTION", stage="TOOL_ARGUMENT_VALIDATION",
            detail=validation_detail(error, model.model_json_schema(), redact_unknown=True),
        ) from None
    return parsed.model_dump(exclude_none=True)
