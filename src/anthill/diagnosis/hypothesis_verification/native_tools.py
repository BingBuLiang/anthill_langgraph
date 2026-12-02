"""Native functions for one authorized verification assignment."""

from anthill.case.orchestration.verification_admission import policy_binding_discovery
from anthill.contracts.evidence_access import EvidenceAction, QueryTopologyAction
from anthill.contracts.goals import (
    DiscoverBindingAction,
    EvaluateAction,
    InspectEvidenceAction,
    InterpretGoalAction,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    RequestDiscoveryAction,
    RetryObligationAction,
    StopAction,
    VerificationAssignment,
)
from anthill.diagnosis.agents.native_tools import function_tool, tool_failure, validate_arguments
from anthill.diagnosis.scoping.native_tools import _compact_schema

_ACTIONS = {
    "read_network": (ReadNetworkAction, "Acquire an authorized structured observation."),
    "read_cli": (ReadCliAction, "Acquire an authorized read-only CLI observation."),
    "inspect_evidence": (InspectEvidenceAction, "Find material, inspect an Evidence, Observation, Span or Assessment ref, or read a raw archive range."),
    "load_skill": (LoadSkillAction, "Discover or load a relevant skill."),
    "evaluate": (EvaluateAction, "Submit claims, assessments, necessary conditions and evidence polarity."),
    "interpret_goal": (InterpretGoalAction, "Record the scope and interpretation of the assigned proposition."),
    "discover_binding": (DiscoverBindingAction, "Resolve an authorized policy binding."),
    "retry_obligation": (RetryObligationAction, "Retry an eligible formal obligation."),
    "request_discovery": (RequestDiscoveryAction, "Request Scoping to discover missing structure within this assignment."),
    "report": (StopAction, "Return the verification report and any final evaluation."),
}


def verification_native_tools(
    assignment: VerificationAssignment, *, formal: bool, discovery: bool, evidence: bool,
    closing: bool = False, interpreted: bool = False,
) -> list[dict]:
    if closing:
        model, description = _ACTIONS["report"]
        tool = function_tool("report", model, description, "kind")
        tool["function"]["parameters"] = _compact_schema(tool["function"]["parameters"])
        return [tool]
    names = set(_ACTIONS)
    if not assignment.observation_operations - {"READ_CLI"}:
        names.discard("read_network")
    if "READ_CLI" not in assignment.observation_operations:
        names.discard("read_cli")
    if not discovery:
        names.discard("request_discovery")
    if not formal:
        names.discard("retry_obligation")
    if not policy_binding_discovery(assignment):
        names.discard("discover_binding")
    if not evidence:
        names.discard("inspect_evidence")
    bound_goal_fields = tuple(
        name for name in ("assessment_scope", "causal_scope")
        if getattr(assignment.goal, name) is not None
    )
    if interpreted or len(bound_goal_fields) == 2:
        names.discard("interpret_goal")
    tools = [
        function_tool(name, model, description, "kind", *(
            bound_goal_fields if name == "interpret_goal" else ()
        ))
        for name, (model, description) in _ACTIONS.items() if name in names
    ]
    if evidence:
        tools.append(function_tool("query_topology", QueryTopologyAction, QueryTopologyAction.__doc__, "operation"))
    for tool in tools:
        function = tool["function"]
        function["parameters"] = _compact_schema(function["parameters"])
    return tools


def verification_native_action(name: str, arguments: dict):
    if name == "query_topology":
        request = validate_arguments(QueryTopologyAction, arguments, operation=name)
        return InspectEvidenceAction(kind="INSPECT_EVIDENCE", request=EvidenceAction(request))
    request = arguments.get("request")
    if name == "inspect_evidence" and isinstance(request, dict) and request.get("operation") == "query_topology":
        raise tool_failure("USE_TOPOLOGY_TOOL", "request.operation", "Call query_topology directly.")
    model, _ = _ACTIONS[name]
    return validate_arguments(model, arguments, kind="STOP" if name == "report" else name.upper())
