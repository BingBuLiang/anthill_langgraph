"""Shared validation and replay for provider-native function calls."""

from collections.abc import Callable
from hashlib import sha256
from json import JSONDecodeError, loads
from math import isfinite
from re import fullmatch

from pydantic_core import to_json

from anthill.communication.messages import PARAMETERS, FORMAL_REPORT, validate_action
from anthill.evidence.material_names import CaseReferences, map_material_refs, short_name
from anthill.host.exceptions import ModelCallFailed
from anthill.host.validation import schema_issue
from typing import Any
from anthill.evidence.material_names import material_ranges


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
            item if not named_members and key in {"default", "const", "enum"}
            else compact_schema(
                item, description_limit=description_limit,
                named_members=not named_members and key in {
                    "properties", "patternProperties", "$defs", "definitions", "dependentSchemas",
                },
            )
        )
        for key, item in value.items()
        if named_members or (
            key not in {"title", "examples"}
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
                "ref" if key in {"observation_ids", "reference_cues", "source"} else "evidence_ref"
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
        elif (
            char == ","
            and next((c for c in reversed(result) if not c.isspace()), "")
            not in {"", "{", "[", ",", ":"}
            and raw[index + 1 :].lstrip().startswith(("}", "]"))
        ):
            continue
        else:
            result.append(char)
    return "".join(result)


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
    allow_trailing_comma: bool = True,
) -> tuple[str, dict]:
    function = call["function"]
    name = function["name"]
    require_exposed((name,), exposed)
    raw = function["arguments"]
    original = raw.encode(errors="surrogatepass")
    repair_attempted = False
    repaired: bytes | None = None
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
            arguments = None
            repair_attempted = allow_trailing_comma
            candidate = _remove_json_trailing_commas(raw) if repair_attempted else raw
            if candidate != raw:
                try:
                    arguments = _parse_arguments(candidate)
                except JSONDecodeError:
                    pass
                else:
                    repaired = candidate.encode(errors="surrogatepass")
            if repaired is None:
                raise tool_failure(
                    "json_invalid",
                    "$",
                    f"Invalid JSON at line {exc.lineno}, column {exc.colno}. "
                    "The action was not executed. Resend a complete JSON object matching the "
                    "exposed tool or choose another available action.",
                    stage="TOOL_ARGUMENT_VALIDATION",
                ) from None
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
                    "repair_attempted": repair_attempted,
                    "repair_kind": "TRAILING_COMMA" if repaired is not None else None,
                    "repaired_argument_bytes": len(repaired) if repaired is not None else None,
                    "repaired_argument_sha256": sha256(repaired).hexdigest()
                    if repaired is not None
                    else None,
                }
            )
    return name, arguments


def tool_result(call_id: str, result: dict) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": to_json(result).decode()}


def communication_tools(*, capability=None) -> list[dict]:
    """Communication schemas. FINISH requires explicit Result references."""
    from anthill.host.report_authority import GENERAL, VERIFIER

    formal = capability in (None, VERIFIER)
    assign = capability in (None, GENERAL)

    def parameter(name, key):
        if key == "targets":
            return {"type": "array", "items": {"type": "string", "pattern": "^(hyp|claim):.+@[1-9][0-9]*$"}}
        if key == "reviews":
            schema = FORMAL_REPORT.json_schema()
            return {"type": "array", "minItems": 1,
                    "items": {**schema["$defs"]["ReviewFields"], "additionalProperties": False}}
        if key != "references":
            return {"type": "string"}
        if name == "finish":
            return {
                "type": "array", "minItems": 1,
                "items": {"type": "string", "pattern": "^result:.+"},
            }
        return {"type": "array", "items": {"type": "string"}}

    descriptions = {
        "finish": (
            "After coverage feedback select saved Result IDs only. Host rechecks reports. "
            "To revise report choices, basis or anchors, use propose_result and select the new ID."
        ),
        "request": (
            "Ask another role to investigate. An identical open REQUEST returns its existing ID "
            "and delivery status without resending. Give the question, purpose and boundaries in "
            "content. References are background only."
        ),
        "handoff": "Transfer ownership. Separate observations, inferences and important unknowns. "
                   "Cite existing structure and sources without retelling the investigation or choosing an RCA.",
        "inform": "One-way notice only. It neither delegates work nor answers or closes a request.",
        "report": (
            "Answer one delivered open request. Ordinary: content and optional references. "
            "Formal verification: reviews only, one per requested exact version. Give a concise "
            "reason and cite delivered evidence or grounded Claims for each directional verdict."
        ),
    }
    if assign:
        descriptions["request"] += (
            " For formal HVA verification list exact Hypothesis or Claim versions once in targets. "
            "Each requires its own review. Leave the verdict open."
        )
    if not formal:
        descriptions["report"] = "Answer one delivered open request with content and optional references."
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                **({"description": descriptions[name]} if name in descriptions else {}),
                "parameters": {
                    "type": "object",
                    "properties": {
                        key: parameter(name, key) for key in fields
                        if (formal or key != "reviews") and (assign or key != "targets")
                    },
                    "required": ["request_id"] if name == "report" and formal else [
                        key for key in fields if key not in {"references", "reviews", "targets"} or name == "finish"
                    ],
                    "additionalProperties": False,
                },
            },
        }
        for name, fields in PARAMETERS.items()
    ]


def native_actions(message: dict, finish_reason: str) -> list[dict]:
    """Fail closed on an incomplete or unbindable batch before any action is applied."""
    if (
        not isinstance(message, dict) or message.get("role") != "assistant"
        or any(key in message for key in ("function_call", "refusal", "audio"))
        or (message.get("content") is not None and not isinstance(message["content"], str))
    ):
        raise tool_failure("INVALID_TOOL_ENVELOPE", "message", "Invalid assistant response.")
    if finish_reason == "stop" and message.get("tool_calls", []) == []:
        return []
    if finish_reason != "tool_calls":
        raise tool_failure("INCOMPLETE_RESPONSE", "finish_reason", "No complete action batch.")
    return tool_calls(message)


def native_action(call: dict, tools) -> tuple[str, dict]:
    name, arguments = tool_arguments(
        call,
        set(PARAMETERS).union(tools),
        allow_trailing_comma=False,
    )
    return name, validate_action(name, arguments) if name in PARAMETERS else arguments
