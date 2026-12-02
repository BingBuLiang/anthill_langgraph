"""Shared validation and replay for provider-native function calls."""

from json import loads
from math import isfinite
from re import fullmatch

from pydantic import BaseModel, ValidationError
from pydantic_core import to_json

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.validation import schema_issue, validation_detail


def tool_failure(code: str, path: str, message: str, *, stage: str = "TOOL_PROTOCOL") -> ModelCallFailed:
    issue = {**schema_issue(code, path, message), "stage": stage}
    return ModelCallFailed(
        f"INVALID_MODEL_OUTPUT: {message}", code=code, stage=stage,
        retryable=True, detail=(issue,),
    )


def tool_calls(message: dict) -> list[dict]:
    """Validate replay-critical fields before executing any member of a batch."""
    calls = message.get("tool_calls") if isinstance(message, dict) else None
    if not isinstance(calls, list) or not calls:
        raise tool_failure("TOOL_CALL_REQUIRED", "tool_calls", "Choose an exposed tool.")
    seen = set()
    for index, call in enumerate(calls):
        path = f"tool_calls[{index}]"
        if not isinstance(call, dict) or call.get("type") != "function":
            raise tool_failure("INVALID_TOOL_CALL", path, "Submit a function tool call.")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
            raise tool_failure("INVALID_TOOL_CALL_ID", path + ".id", "Calls require unique provider IDs.")
        seen.add(call_id)
        function = call.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str) or not fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise tool_failure("INVALID_TOOL_NAME", path + ".function.name", "Choose an exposed function name.")
        if not isinstance(function.get("arguments"), str):
            raise tool_failure("INVALID_TOOL_CALL", path + ".function.arguments", "Supply arguments as JSON.")
    return calls


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise tool_failure("duplicate_json_key", "$", "Use each argument key only once.",
                           stage="TOOL_ARGUMENT_VALIDATION")
    return result


def _finite_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("non-finite number")
    return number


def tool_arguments(call: dict, exposed: set[str]) -> tuple[str, dict]:
    function = call["function"]
    name = function["name"]
    if name not in exposed:
        raise tool_failure("TOOL_NOT_EXPOSED", "function.name", "The tool is unavailable for this turn. Choose an exposed tool.")
    try:
        arguments = loads(function["arguments"], object_pairs_hook=_unique_object,
                          parse_constant=_finite_number, parse_float=_finite_number)
    except ModelCallFailed:
        raise
    except (ValueError, RecursionError):
        raise tool_failure("json_invalid", "$", "Supply valid JSON with finite numbers.",
                           stage="TOOL_ARGUMENT_VALIDATION") from None
    if not isinstance(arguments, dict):
        raise tool_failure("ARGUMENT_OBJECT_REQUIRED", "$", "Supply an argument object.",
                           stage="TOOL_ARGUMENT_VALIDATION")
    return name, arguments


def exposed_tools(tools: list[dict]) -> set[str]:
    return {tool["function"]["name"] for tool in tools}


def validate_arguments[T: BaseModel](model: type[T], arguments: dict, **bound: str) -> T:
    for field in bound.keys() & arguments.keys():
        raise tool_failure("HOST_BOUND_FIELD", field, "Omit the field supplied by the Host.",
                           stage="TOOL_ARGUMENT_VALIDATION")
    try:
        return model.model_validate({**arguments, **bound})
    except ValidationError as exc:
        raise argument_failure(exc, model.model_json_schema()) from None


def argument_failure(exc: ValidationError, schema: dict) -> ModelCallFailed:
    stage = "TOOL_ARGUMENT_VALIDATION"
    return ModelCallFailed(
        "INVALID_MODEL_OUTPUT: Correct the function arguments.",
        code="INVALID_TOOL_ARGUMENTS", stage=stage, retryable=True,
        detail=tuple({**issue, "stage": stage} for issue in validation_detail(exc, schema, redact_unknown=True)),
    )


def referenced_definitions(schema: dict, definitions: dict) -> dict:
    required: set[str] = set()

    def visit(value: object) -> None:
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name not in required:
                    required.add(name)
                    visit(definitions[name])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(schema)
    return {name: definitions[name] for name in sorted(required)}


def function_tool(name: str, model: type[BaseModel], description: str, *bound_fields: str) -> dict:
    schema = model.model_json_schema()
    if name == "inspect_evidence":
        definitions = schema.pop("$defs")
        request = definitions["EvidenceAction"]
        variant = request["discriminator"]["mapping"].pop("query_topology")
        request["oneOf"] = [row for row in request["oneOf"] if row.get("$ref") != variant]
        schema["$defs"] = referenced_definitions(schema, definitions)
    for field in bound_fields:
        schema["properties"].pop(field, None)
    schema["required"] = [field for field in schema.get("required", ()) if field not in bound_fields]
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": schema,
    }}


def tool_result(call_id: str, result: dict) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": to_json(result).decode()}


def error_result(exc: ModelCallFailed) -> dict:
    return {"status": "REJECTED", "code": exc.code, "stage": exc.stage,
            "retryable": exc.retryable, "detail": list(exc.detail)}



def validate_tool_history(messages: list[dict]) -> None:
    """Check pairing before a request reaches the provider."""
    pending = set()
    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str) and call_id in pending:
                pending.remove(call_id)
                continue
            break
        if pending:
            break
        if role == "assistant" and message.get("tool_calls"):
            pending = {call["id"] for call in tool_calls(message)}
    else:
        if not pending:
            return
    raise ModelCallFailed(
        "TOOL_RESULT_CORRELATION_INVALID", code="TOOL_RESULT_CORRELATION_INVALID",
        stage="HOST_DISPATCH",
    )
