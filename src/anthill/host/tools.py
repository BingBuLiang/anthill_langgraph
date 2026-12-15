"""Shared validation and replay for provider-native function calls."""

from collections.abc import Callable
from hashlib import sha256
from json import JSONDecodeError, loads
from math import isfinite
from re import fullmatch

from pydantic import BaseModel, TypeAdapter
from pydantic_core import to_json

from anthill.communication.tools import ACTION_NAMES, communication_action
from anthill.host.exceptions import ModelCallFailed
from anthill.host.validation import compact_schema, schema_issue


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


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise tool_failure(
            "duplicate_json_key",
            "$",
            "Use each argument key only once.",
            stage="TOOL_ARGUMENT_VALIDATION",
        )
    return result


def _finite_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("non-finite number")
    return number


_MAX_ARGUMENT_BYTES = 65_536

def _parse_arguments(raw: str) -> object:
    return loads(
        raw,
        object_pairs_hook=_unique_object,
        parse_constant=_finite_number,
        parse_float=_finite_number,
    )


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
            arguments = _parse_arguments(raw)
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


def native_action(call: dict, tools, *, capability=None, bindings=None) -> tuple[str, dict]:
    name, arguments = tool_arguments(
        call,
        ACTION_NAMES.keys() | set(tools),
    )
    if name not in ACTION_NAMES:
        return name, arguments
    return communication_action(name, arguments, capability, bindings)


def register_tool(name: str, model: type[BaseModel], callback: Callable, *, external: bool = False) -> tuple:
    """Build one explicit registration from the same model used to parse calls."""
    parser = TypeAdapter(model)

    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))

    schema = parser.json_schema()
    wire = {"type": "function", "function": {
        "name": name, "description": schema.pop("description"), "parameters": compact_schema(schema),
    }}
    entry = (wire, bind, "external") if external else (wire, bind)
    return name, entry
