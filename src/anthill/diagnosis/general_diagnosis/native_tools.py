"""Expose and validate native GDA functions as concrete domain actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from anthill.contracts.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.contracts.evidence_access import QueryTopologyAction
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.native_tools import (
    base_native_request,
    base_native_tool,
    compact_schema,
    exposed_tools,
    function_tool,
    referenced_definitions,
    tool_calls,
    tool_failure,
    validate_arguments,
    validate_native_actions,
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
    ReviseScopeAction,
    SubmitReasoningUpdate,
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


_ACTIONS = {
    "propose_hypotheses": ProposeHypotheses,
    "revise_hypothesis": ReviseHypothesis,
    "submit_claims": SubmitClaims,
    "submit_reasoning_update": SubmitReasoningUpdate,
    "read_network": ReadNetworkDiagnosisAction,
    "read_cli": ReadCliDiagnosisAction,
    "inspect_evidence": InspectEvidenceDiagnosisAction,
    "load_skill": LoadSkillDiagnosisAction,
    "delegate_scoping": DelegateScopingAction,
    "revise_scope": ReviseScopeAction,
    "verify_open": VerifyOpenAction,
    "verify_formal": VerifyFormalAction,
    "conclude": ConcludeAction,
    "abstain": AbstainAction,
}
_GRAPH_TOOLS = {"propose_hypotheses", "revise_hypothesis", "submit_claims"}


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
    pool = payload.get("context_pack", {}).get("evidence_access_options", {})
    pool_exhausted = (pool.get("remaining") or {}).get("EVIDENCE_ACCESS") == 0
    if READ_CLI not in operations:
        names.discard("read_cli")
    if pool_exhausted:
        names.discard("inspect_evidence")
    if availability.get("network_read_unavailable_reason"):
        names.difference_update({"read_network", "read_cli"})
    if (authorized := availability.get("authorized_network_operations")) is not None:
        if READ_CLI not in authorized:
            names.discard("read_cli")
        if not set(authorized) - {READ_CLI}:
            names.discard("read_network")
    result = []
    if not payload.get("final_turn"):
        if pool.get("available") and not pool_exhausted:
            result.append(base_native_tool("query_topology"))
    for name, model in _ACTIONS.items():
        if name not in names:
            continue
        if name in {"read_network", "load_skill", "inspect_evidence"}:
            result.append(base_native_tool(name))
            continue
        description = model.__doc__ or f"Submit {name.replace('_', ' ')} for Host review."
        bound = () if model in (SubmitReasoningUpdate, ProposeHypotheses, ReviseHypothesis) else ("kind",)
        action_schema = function_tool(name, model, description, *bound)["function"]["parameters"]
        definitions = action_schema.pop("$defs", {})
        action_schema["$defs"] = referenced_definitions(action_schema, definitions)
        parameters = compact_schema(action_schema, description_limit=0)
        if model is AbstainAction and payload.get("final_turn") and not (
            decision.get("investigation_focus", {}).get("open_question_refs")
        ):
            parameters["properties"].pop("blocking_unknown_refs", None)
        if model is SubmitReasoningUpdate:
            parameters["anyOf"] = [
                {"required": [field], "properties": {field: {"minItems": 1}}}
                for field in model.model_fields
            ]
            for field, hint in {
                "rationale": "Required with mechanism for new hypotheses. Omit to retain.",
                "basis_refs": "Neutral delivered sources; omit to retain or [] to clear.",
                "supports": "Directional support with reasons and delivered basis IDs; omit to retain or [] to clear.",
                "conflicts": "Directional counterevidence with reasons and delivered basis IDs; omit to retain or [] to clear.",
                "necessary_question_refs": "Questions explicitly required to conclude this hypothesis.",
            }.items():
                parameters["$defs"]["HypothesisUpdate"]["properties"][field]["description"] = hint
        result.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": parameters,
        }})
    return result


NativeDiagnosisCall = DiagnosisAction | SubmitReasoningUpdate | ProposeHypotheses | ReviseHypothesis | SubmitClaims


def _check_reasoning_batch(
    actions: tuple[NativeDiagnosisCall, ...], *, allow_pool_queries: bool,
) -> None:
    cognition = [
        action for action in actions
        if isinstance(action, (SubmitReasoningUpdate, ProposeHypotheses, ReviseHypothesis, SubmitClaims))
    ]
    companions = [action for action in actions if not isinstance(action, SubmitReasoningUpdate)]
    if len(cognition) == 1:
        if len(companions) == 1 and isinstance(companions[0], (ConcludeAction, AbstainAction)):
            return
        if allow_pool_queries and 1 <= len(companions) <= POOL_BATCH_LIMIT and all(
            independent_pool_query(action) for action in companions
        ):
            for action in companions:
                request = action.request.root
                selectors = (
                    *getattr(request, "observation_ids", ()), *getattr(request, "refs", ()),
                    getattr(request, "cursor", None), getattr(request, "relation_ref", None),
                    getattr(request, "ref", None),
                )
                if any(ref and ref.startswith("local:") for ref in selectors):
                    raise tool_failure(
                        "POOL_BATCH_LOCAL_REFERENCE", "tool_calls",
                        "Pool queries must use selectors available before the response.",
                    )
            return
    raise tool_failure(
        "SINGLE_ACTION_REQUIRED", "tool_calls",
        "Combine one reasoning update with independent Pool queries or one terminal decision.",
    )


def diagnosis_native_actions(
    calls: list[dict], tools: list[dict], *, audit: Callable[[dict], None] | None = None,
    first_action: bool = False, case_id: str | None = None,
    capabilities: CapabilityRegistry | None = None, allow_pool_queries: bool = False,
) -> tuple[NativeDiagnosisCall, ...]:
    special = {"submit_reasoning_update", "conclude", "abstain", *_GRAPH_TOOLS}
    return validate_native_actions(
        calls, exposed_tools(tools), bind_diagnosis_action,
        first_action=first_action, role="diagnosis", audit=audit,
        case_id=case_id, capabilities=capabilities,
        check_batch=(
            lambda actions: _check_reasoning_batch(actions, allow_pool_queries=allow_pool_queries)
        ) if first_action and any(call["function"]["name"] in special for call in calls) else None,
    )


def diagnosis_native_action(
    message: dict, tools: list[dict], *, audit: Callable[[dict], None] | None = None,
) -> NativeDiagnosisCall:
    """Bind a single GDA function."""
    return diagnosis_native_actions(tool_calls(message), tools, audit=audit)[0]


def bind_diagnosis_action(name: str, args: dict) -> NativeDiagnosisCall:
    if name == "query_topology":
        return InspectEvidenceDiagnosisAction(request=base_native_request(name, args))
    if name in {"read_network", "load_skill", "inspect_evidence"}:
        return _ACTIONS[name](request=base_native_request(name, args))
    if name in {"submit_reasoning_update", "propose_hypotheses", "revise_hypothesis"}:
        return validate_arguments(_ACTIONS[name], args)
    return validate_arguments(_ACTIONS[name], args, kind=name.upper())
