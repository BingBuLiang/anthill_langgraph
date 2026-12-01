"""Native GDA tool definitions translated into the existing Host proposal contract."""

from __future__ import annotations

import json

from pydantic import ValidationError

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisProposal,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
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
    "read_cli": ReadCliDiagnosisAction,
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
        names.discard("read_cli")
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


def diagnosis_native_proposal(message: dict, tools: list[dict]) -> DiagnosisProposal:
    """Parse one independently reviewed Host action."""
    try:
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1:
            raise ValueError("submit exactly one action")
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
    except (ValueError, TypeError, ValidationError) as exc:
        raise ModelCallFailed(f"INVALID_MODEL_OUTPUT: {exc}") from None
