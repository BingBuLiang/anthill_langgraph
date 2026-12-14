"""Shared validation and replay for provider-native function calls."""

from collections.abc import Callable
from hashlib import sha256
from json import JSONDecodeError, loads
from math import isfinite
from re import fullmatch
from typing import Any

from pydantic import ValidationError
from pydantic_core import to_json

from anthill.communication.messages import ACTIONS, action_schema, validate_action
from anthill.reasoning.result_proposals import Finish as FinishProposal
from anthill.evidence.material_names import (
    CaseReferences,
    map_material_refs,
    material_ranges,
    short_name,
)
from anthill.host.exceptions import ModelCallFailed
from anthill.host.report_authority import GENERAL, VERIFIER
from anthill.host.validation import schema_issue, validation_detail


def compact_schema(
    value: object, *, named_members: bool = False, description_limit: int | None = None,
) -> Any:
    """Trim presentation text while preserving schema constraints and field names."""
    if isinstance(value, list):
        return [compact_schema(item, description_limit=description_limit) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: (
            item if not named_members and key in {"const", "enum"}
            else compact_schema(
                item, description_limit=description_limit,
                named_members=not named_members and key in {
                    "properties", "patternProperties", "$defs", "definitions", "dependentSchemas",
                },
            )
        )
        for key, item in value.items()
        if named_members or (
            key not in {"title", "examples", "default"}
            and not (key == "description" and description_limit is not None
                     and isinstance(item, str) and len(item) > description_limit)
        )
    }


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


def project_material_arguments(
    names: CaseReferences,
    messages: list[dict],
) -> tuple[list[dict], Callable[[dict], dict]]:
    """Bind native arguments to this wire; suggest only material in the authorized projection."""
    projected, candidates = names.shorten(messages, preview=False)
    # Prefer the latest workbench. Never look up a description outside it.

    descriptions = {}
    if projected and projected[-1].get("role") == "user":
        try:
            current = loads(projected[-1]["content"])
        except (TypeError, ValueError):
            current = None
        if isinstance(current, dict):
            for row in material_ranges(current):
                label = " · ".join(
                    str(v)
                    for v in (row.get("device"), row.get("command") or row.get("operation"))
                    if v
                )
                for field in ("evidence_ref", "source_ref", "ref"):
                    if (ref := row.get(field)) in names.index:
                        candidates[ref] = field
                        if label:
                            descriptions[ref] = label[:120]

    def resolve(arguments: dict) -> dict:
        def expand(key, value):
            name = short_name(value)
            if not name:
                return value
            if name in names.index:
                return names.index[name]
            if key == "sources":
                return value  # Reject this operation independently during source validation.

            # Suggestions come only from this authorized request, never a Case search.
            preferred = (
                "ref" if key in {"observation", "observations", "observation_id", "observation_ids", "reference_cues", "source"} else "evidence_ref"
            )
            options = sorted(
                candidates,
                key=lambda ref: (
                    ref not in descriptions,
                    candidates[ref] != preferred,
                    candidates[ref] != key,
                ),
            )[:4]
            hint = " Check visible references: " + ", ".join(options) + "." if options else ""
            failure = tool_failure(
                "REFERENCE_NOT_FOUND",
                key,
                f"Unknown material reference {name[:24]}." + hint,
                stage="TOOL_ARGUMENT_VALIDATION",
            )
            failure.detail[0].update(
                submitted=name[:24],
                candidates=[
                    {
                        "ref": option,
                        "field": candidates[option],
                        **({"description": descriptions[option]} if option in descriptions else {}),
                    }
                    for option in options
                ],
            )
            raise failure

        return map_material_refs(arguments, expand)

    return projected, resolve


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


def _communication_options(capability):
    return {
        "allow_targets": capability in (None, GENERAL),
        "allow_reviews": capability in (None, VERIFIER),
    }


def communication_tools(*, capability=None, bindings=None, report_assignments=None) -> list[dict]:
    tools = []
    for name in ACTIONS:
        exposed_name = "cancel_request" if name == "cancel" else name
        schema = (FinishProposal.model_json_schema() if name == "finish"
                  else action_schema(name, report_assignments=report_assignments,
                                     **_communication_options(capability)))
        if name == "request" and capability == GENERAL:
            schema["required"].remove("receiver")
            schema["anyOf"] = [{"required": ["receiver"]}, {
                "required": ["targets"], "properties": {"targets": {"minItems": 1}},
            }]
            schema["properties"]["receiver"]["description"] = "Defaults to HVA for verification targets."
        if bindings and exposed_name in bindings:
            for branch in (schema, schema.get("then", {}), schema.get("else", {})):
                if "request_id" in branch.get("required", ()):
                    branch["required"].remove("request_id")
            if name == "report" and "target" in bindings and "reviews" in schema["properties"]:
                schema["properties"]["reviews"]["items"]["required"].remove("target_ref")
            schema["properties"]["request_id"]["description"] = "Defaults to the sole open request."
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": exposed_name,
                    "description": schema.pop("description"),
                    "parameters": compact_schema(schema),
                },
            }
        )
    return tools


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
        (ACTIONS.keys() - {"cancel"}) | {"cancel_request"} | set(tools),
    )
    if name not in ACTIONS and name != "cancel_request":
        return name, arguments
    if name == "request" and capability == GENERAL and arguments.get("targets"):
        arguments.setdefault("receiver", VERIFIER)
    if bindings and name in bindings:
        arguments.setdefault("request_id", bindings[name])
        if (name == "report" and "target" in bindings
                and arguments["request_id"] == bindings[name]
                and isinstance(arguments.get("reviews"), list)):
            for review in arguments["reviews"]:
                if isinstance(review, dict):
                    review.setdefault("target_ref", bindings["target"])
    try:
        if name == "finish":
            return name, FinishProposal.model_validate(arguments, strict=True).internal()
        return name, validate_action("cancel" if name == "cancel_request" else name,
                                     arguments, **_communication_options(capability))
    except ValidationError as error:
        schema = (FinishProposal.model_json_schema() if name == "finish"
                  else action_schema("cancel" if name == "cancel_request" else name,
                                     report_assignments=None, **_communication_options(capability)))
        if name == "report" and "reviews" in arguments and "then" in schema:
            # Use only the selected branch for allowed fields. Keep the conditional
            # vocabulary so redaction can still point at content and references.
            for field, allowed in schema["then"]["properties"].items():
                if allowed is False:
                    del schema["properties"][field]
        raise ModelCallFailed(
            "INVALID_ACTION", code="INVALID_ACTION", stage="TOOL_ARGUMENT_VALIDATION",
            detail=validation_detail(error, schema, redact_unknown=True),
        ) from None
