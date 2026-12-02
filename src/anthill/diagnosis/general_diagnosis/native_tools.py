"""Native GDA tool definitions translated into the existing Host proposal contract."""

from __future__ import annotations

import json

from pydantic import ValidationError

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.validation import bounded_issues, invalid_output, schema_issue, schema_vocabulary
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisProposal,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadNetworkDiagnosisAction,
    ReassessAction,
    ReviseScopeAction,
    VerifyFormalAction,
    VerifyOpenAction,
)
from anthill.diagnosis.scoping.native_tools import _compact_schema

_UPDATES = {
    "update_hypotheses": "hypotheses",
    "update_critical_unknowns": "critical_unknowns",
    "update_interpretations": "candidate_interpretations",
    "update_question_dispositions": "question_dispositions",
}

_ACTIONS = {
    "read_network": ReadNetworkDiagnosisAction,
    "inspect_evidence": InspectEvidenceDiagnosisAction,
    "load_skill": LoadSkillDiagnosisAction,
    "delegate_scoping": DelegateScopingAction,
    "revise_scope": ReviseScopeAction,
    "verify_open": VerifyOpenAction,
    "verify_formal": VerifyFormalAction,
    "reassess": ReassessAction,
    "conclude": ConcludeAction,
    "abstain": AbstainAction,
}


def _strip_descriptions(value: object) -> object:
    if isinstance(value, dict):
        return {key: _strip_descriptions(item) for key, item in value.items()
                if key != "description"}
    if isinstance(value, list):
        return [_strip_descriptions(item) for item in value]
    return value


def _referenced_definitions(schema: dict, definitions: dict) -> dict:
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


def diagnosis_native_tools(payload: dict) -> list[dict]:
    """Build an exposure snapshot; Host admission remains authoritative."""
    decision = payload.get("decision_input") or {}
    availability = decision.get("action_availability") or {}
    names = set(_ACTIONS)
    if payload.get("final_turn"):
        names &= {"conclude", "abstain"}
    if not payload.get("formal_verification_operations"):
        names.discard("verify_formal")
    if availability.get("VERIFY_OPEN", {}).get("available") is False:
        names.discard("verify_open")
    if availability.get("network_read_unavailable_reason"):
        names.discard("read_network")
    proposal_schema = DiagnosisProposal.model_json_schema()
    result = []
    if not payload.get("final_turn"):
        for name, field in _UPDATES.items():
            semantic_schema = {
                "type": "object", "additionalProperties": False,
                "properties": {field: proposal_schema["properties"][field]},
                "required": [field],
            }
            semantic_schema["properties"][field]["minItems"] = 1
            semantic_schema["$defs"] = _referenced_definitions(
                semantic_schema, proposal_schema.get("$defs", {}),
            )
            parameters = _strip_descriptions(_compact_schema(semantic_schema))
            if field == "hypotheses":
                rationale = parameters["$defs"]["HypothesisUpdate"]["properties"]["rationale"]
                rationale["description"] = (
                    "Required with mechanism for a new hypothesis; omit to retain the existing rationale when revising. Null is invalid."
                )
                rationale["anyOf"] = [item for item in rationale["anyOf"] if item.get("type") != "null"]
                rationale.pop("default", None)
            description = f"Submit {field.replace('_', ' ')} for Host review and commit."
            if field == "hypotheses":
                description += (
                    " Rivals must name other committed or same-batch hypotheses. "
                    "Competition does not imply mutual exclusion; assess each hypothesis "
                    "and its evidence applicability independently."
                )
            result.append({"type": "function", "function": {
                "name": name, "description": description,
                "parameters": parameters,
            }})
    for name, model in _ACTIONS.items():
        if name not in names:
            continue
        action_schema = model.model_json_schema()
        action_schema["properties"].pop("kind", None)
        action_schema["required"] = [
            field for field in action_schema.get("required", []) if field != "kind"
        ]
        definitions = action_schema.pop("$defs", {})
        parameters = action_schema
        parameters["$defs"] = _referenced_definitions(parameters, definitions)
        result.append({"type": "function", "function": {"name": name,
            "description": model.__doc__ or f"Propose {name.replace('_', ' ')} to the Host.",
            "parameters": _strip_descriptions(_compact_schema(parameters))}})
    return result


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate argument key")
    return result


_CUSTOM_CONSTRAINTS = {
    "diagnosis_unique_fault_targets": "fault_targets must be unique.",
    "diagnosis_duplicate_ref": "Use unique refs in this collection.",
    "diagnosis_answered_requires_basis": "ANSWERED requires a non-empty answer and basis_refs.",
    "diagnosis_scope_revision_empty": "Supply at least one proposed_targets or candidate_domains entry.",
    "evidence_invalid_byte_range": "Use a non-empty byte range with 0 <= start < end.",
    "evidence_duplicate_observation_ids": "Use distinct observation_ids.",
    "evidence_query_too_long": "Keep the query within 256 UTF-8 bytes.",
    "evidence_read_window_conflict": "Supply either byte_range or line, not both.",
    "evidence_read_window_missing": "Supply either byte_range or line.",
    "evidence_read_context_requires_line": "Context lines require line.",
}


def _validation_issues(exc: ValidationError) -> tuple[dict, ...]:
    names, literals = schema_vocabulary(DiagnosisProposal.model_json_schema())
    issues = []
    for error in exc.errors(include_input=False, include_url=False):
        error_type = error["type"]
        context = error.get("ctx") or {}
        path = ""
        for part in error["loc"]:
            if isinstance(part, int):
                path += f"[{part}]"
            else:
                label = part if part in names or part in literals else "<field>"
                path += ("." if path else "") + label
        field = context.get("field")
        if error_type in _CUSTOM_CONSTRAINTS and isinstance(field, str) and field in names:
            path += ("." if path else "") + field
        message = {
            "missing": "Supply the required field.",
            "extra_forbidden": "Remove the undeclared field.",
            "string_type": "Supply a string.",
            "int_type": "Supply an integer.",
            "tuple_type": "Supply an array.",
            "list_type": "Supply an array.",
            "model_type": "Supply an object.",
            "literal_error": "Use an allowed value from the schema.",
            "enum": "Use an allowed value from the schema.",
        }.get(error_type, _CUSTOM_CONSTRAINTS.get(error_type, "Check the field against the output schema."))
        constraint = error_type
        for kind, key, direction, unit in (
            ("string_too_short", "min_length", "at least", "characters"),
            ("string_too_long", "max_length", "at most", "characters"),
            ("too_short", "min_length", "at least", "items"),
            ("too_long", "max_length", "at most", "items"),
            ("greater_than_equal", "ge", "at least", ""),
            ("less_than_equal", "le", "at most", ""),
            ("greater_than", "gt", "greater than", ""),
            ("less_than", "lt", "less than", ""),
        ):
            limit = context.get(key)
            if error_type == kind and type(limit) in (int, float):
                constraint = f"{key}={limit}"
                message = f"Supply {direction} {limit}{' ' + unit if unit else ''}."
                break
        issue = schema_issue(error_type, path or "$", message)
        issue["constraint"] = constraint
        issues.append(issue)
    return bounded_issues(tuple(issues))


def diagnosis_native_proposal(message: dict, tools: list[dict]) -> DiagnosisProposal:
    """Parse one independently reviewed Host action."""
    try:
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1:
            raise invalid_output((schema_issue(
                "single_action_required", "tool_calls",
                "Submit exactly one action per turn. Choose one available tool and submit it alone.",
            ),))
        ids = set()
        semantic = None
        action = None
        for call in calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                raise ValueError("invalid tool call")
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id or call_id in ids:
                raise ValueError("missing or duplicate tool call id")
            ids.add(call_id)
            function = call.get("function")
            if not isinstance(function, dict):
                raise ValueError("invalid function")
            name = function.get("name")
            available = {tool["function"]["name"] for tool in tools}
            if name not in available:
                raise ValueError(f"tool unavailable: {name!r}; available: {sorted(available)}")
            def reject_constant(value: str) -> None:
                raise ValueError(f"invalid JSON constant {value}")
            args = json.loads(function.get("arguments", ""), object_pairs_hook=_object,
                              parse_constant=reject_constant)
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
            if name in _UPDATES:
                field = _UPDATES[name]
                if set(args) != {field} or not isinstance(args[field], list) or not args[field]:
                    raise ValueError(f"{name} requires a non-empty {field} list")
                semantic = args
                action = {"kind": name.upper()}
            else:
                if "kind" in args:
                    raise ValueError("action kind is supplied by the Host")
                action = {**args, "kind": name.upper()}
        return DiagnosisProposal.model_validate({**(semantic or {}), "action": action})
    except ModelCallFailed:
        raise
    except ValidationError as exc:
        raise invalid_output(_validation_issues(exc)) from None
    except (ValueError, TypeError) as exc:
        raise ModelCallFailed(f"INVALID_MODEL_OUTPUT: {exc}") from None
