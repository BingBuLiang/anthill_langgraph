"""Expose and validate native GDA functions as concrete domain actions."""

from __future__ import annotations

from anthill.contracts.evidence_access import EvidenceAction, QueryTopologyAction
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.native_tools import (
    exposed_tools,
    function_tool,
    tool_arguments,
    tool_calls,
    tool_failure,
    validate_arguments,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisAction,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    ReassessAction,
    ReviseScopeAction,
    UpdateCriticalUnknownsAction,
    UpdateHypothesesAction,
    UpdateInterpretationsAction,
    UpdateQuestionDispositionsAction,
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
    "update_hypotheses": UpdateHypothesesAction,
    "update_critical_unknowns": UpdateCriticalUnknownsAction,
    "update_interpretations": UpdateInterpretationsAction,
    "update_question_dispositions": UpdateQuestionDispositionsAction,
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
    operations = payload.get("context_pack", {}).get("task_constraints", {}).get("allowed_operations", ())
    if READ_CLI not in operations:
        names.discard("read_cli")
    if availability.get("network_read_unavailable_reason"):
        names.difference_update({"read_network", "read_cli"})
    result = []
    if not payload.get("final_turn"):
        if payload.get("context_pack", {}).get("evidence_access_options", {}).get("available"):
            result.append(function_tool("query_topology", QueryTopologyAction, QueryTopologyAction.__doc__, "operation"))
    for name, model in _ACTIONS.items():
        if name not in names:
            continue
        description = model.__doc__ or f"Submit {name.replace('_', ' ')} for Host review."
        action_schema = function_tool(name, model, description, "kind")["function"]["parameters"]
        if field := _UPDATES.get(name):
            action_schema["required"] = [field]
            action_schema["properties"][field]["minItems"] = 1
            action_schema["properties"][field].pop("default", None)
        definitions = action_schema.pop("$defs", {})
        action_schema["$defs"] = _referenced_definitions(action_schema, definitions)
        parameters = _strip_descriptions(_compact_schema(action_schema))
        if name == "update_hypotheses":
            rationale = parameters["$defs"]["HypothesisUpdate"]["properties"]["rationale"]
            rationale["description"] = (
                "Required with mechanism for a new hypothesis; omit to retain the existing rationale when revising. Null is invalid."
            )
            rationale["anyOf"] = [item for item in rationale["anyOf"] if item.get("type") != "null"]
            rationale.pop("default", None)
            description += (
                " Rivals must name other committed or same-batch hypotheses. "
                "Competition does not imply mutual exclusion; assess each hypothesis "
                "and its evidence applicability independently."
            )
        result.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": parameters,
        }})
    return result


def diagnosis_native_action(message: dict, tools: list[dict]) -> DiagnosisAction:
    """Parse one action for Host admission."""
    calls = tool_calls(message)
    if len(calls) != 1:
        raise tool_failure("SINGLE_ACTION_REQUIRED", "tool_calls", "Choose exactly one diagnosis tool.")
    name, args = tool_arguments(calls[0], exposed_tools(tools))
    if name == "query_topology":
        request = validate_arguments(QueryTopologyAction, args, operation=name)
        return InspectEvidenceDiagnosisAction(request=EvidenceAction(request))
    action = validate_arguments(_ACTIONS[name], args, kind=name.upper())
    if field := _UPDATES.get(name):
        rows = getattr(action, field)
        if not rows:
            raise tool_failure(
                "INVALID_TOOL_ARGUMENTS", field, "Supply a non-empty array for this update.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
        if field != "question_dispositions" and len({item.ref for item in rows}) != len(rows):
            raise tool_failure(
                "diagnosis_duplicate_ref", field, "Use unique refs in this collection.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
    return action
