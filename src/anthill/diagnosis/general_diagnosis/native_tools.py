"""Expose and validate native GDA functions as concrete domain actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from anthill.contracts.evidence_access import QueryTopologyAction
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.native_tools import (
    base_native_request,
    base_native_tool,
    compact_schema,
    exposed_tools,
    function_tool,
    referenced_definitions,
    select_native_action,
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

if TYPE_CHECKING:
    from anthill.network.capabilities import CapabilityRegistry

POOL_BATCH_LIMIT = 4
_POOL_EVIDENCE_OPERATIONS = {"inspect", "list_observations", "search", "read", "get_reasoning_graph"}
_POOL_TOPOLOGY_MODES = {
    "LIST_DEVICES", "GET_RELATIONS", "GET_NEIGHBORS", "GET_DEPENDENCIES", "GET_RELATION_DETAIL",
}


def independent_pool_query(action: DiagnosisAction) -> bool:
    if not isinstance(action, InspectEvidenceDiagnosisAction):
        return False
    request = action.request.root
    if isinstance(request, QueryTopologyAction):
        return request.mode in _POOL_TOPOLOGY_MODES
    return request.operation in _POOL_EVIDENCE_OPERATIONS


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


def diagnosis_native_tools(payload: dict) -> list[dict]:
    """Build an exposure snapshot; Host admission remains authoritative."""
    decision = payload.get("decision_input") or {}
    availability = decision.get("action_availability") or {}
    names = set(_ACTIONS)
    if payload.get("final_turn"):
        names &= {"conclude", "abstain"}
        readiness = decision.get("conclusion_readiness")
        if readiness is not None and not any(
            row.get("e_gate") == "SATISFIED" and not row.get("unresolved_necessary_conditions")
            for row in readiness.values()
        ):
            names.discard("conclude")
    if not payload.get("formal_verification_operations"):
        names.discard("verify_formal")
    if availability.get("VERIFY_OPEN", {}).get("available") is False:
        names.difference_update({"verify_open", "verify_formal"})
    operations = payload.get("context_pack", {}).get("task_constraints", {}).get("allowed_operations", ())
    if READ_CLI not in operations:
        names.discard("read_cli")
    if availability.get("network_read_unavailable_reason"):
        names.difference_update({"read_network", "read_cli"})
    result = []
    if not payload.get("final_turn"):
        if payload.get("context_pack", {}).get("evidence_access_options", {}).get("available"):
            result.append(base_native_tool("query_topology"))
    for name, model in _ACTIONS.items():
        if name not in names:
            continue
        if name in {"read_network", "load_skill", "inspect_evidence"}:
            result.append(base_native_tool(name))
            continue
        description = model.__doc__ or f"Submit {name.replace('_', ' ')} for Host review."
        action_schema = function_tool(name, model, description, "kind")["function"]["parameters"]
        if field := _UPDATES.get(name):
            action_schema["required"] = [field]
            action_schema["properties"][field]["minItems"] = 1
            action_schema["properties"][field].pop("default", None)
        definitions = action_schema.pop("$defs", {})
        action_schema["$defs"] = referenced_definitions(action_schema, definitions)
        parameters = _strip_descriptions(compact_schema(action_schema))
        if name == "update_hypotheses":
            rationale = parameters["$defs"]["HypothesisUpdate"]["properties"]["rationale"]
            rationale["description"] = (
                "Required with mechanism for a new hypothesis; omit to retain the existing rationale when revising. Null is invalid."
            )
            rationale["anyOf"] = [item for item in rationale["anyOf"] if item.get("type") != "null"]
            rationale.pop("default", None)
            description += (
                " Submit up to four additions or revisions per call. Omitted hypotheses remain "
                "in the Case. Rivals must name other committed or same-batch hypotheses. "
                "Competition does not imply mutual exclusion; assess each hypothesis "
                "and its evidence applicability independently."
            )
        result.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": parameters,
        }})
    return result


def diagnosis_native_action(
    message: dict, tools: list[dict], *, audit: Callable[[dict], None] | None = None,
    first_action: bool = False,
    case_id: str | None = None, capabilities: CapabilityRegistry | None = None,
) -> DiagnosisAction:
    """Select at most one action for Host admission."""
    return select_native_action(
        tool_calls(message), exposed_tools(tools), bind_diagnosis_action,
        first_action=first_action, role="diagnosis", audit=audit,
        case_id=case_id, capabilities=capabilities,
    )


def bind_diagnosis_action(name: str, args: dict) -> DiagnosisAction:
    if name == "query_topology":
        return InspectEvidenceDiagnosisAction(request=base_native_request(name, args))
    if name in {"read_network", "load_skill", "inspect_evidence"}:
        return _ACTIONS[name](request=base_native_request(name, args))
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
