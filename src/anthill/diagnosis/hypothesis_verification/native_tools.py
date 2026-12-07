"""Provider functions for one authorized verification assignment."""

from collections.abc import Collection

from pydantic import Field

from anthill.case.orchestration.verification_admission import policy_binding_discovery
from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.goals import (
    ClaimProposal,
    DiscoverBindingAction,
    EvaluateAction,
    InspectEvidenceAction,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    ReportVerification,
    RequestDiscoveryAction,
    RequestVerificationRead,
    RetryObligationAction,
    SubmitVerificationUpdate,
    VerificationAction,
    VerificationAssignment,
)
from anthill.diagnosis.agents.native_tools import (
    base_native_request,
    base_native_tool,
    compact_schema,
    function_tool,
    tool_failure,
    validate_arguments,
)


class FormalChecks(StrictModel):
    claims: list[ClaimProposal] = Field(min_length=1, max_length=16)


_ACTIONS = {
    "submit_claims": (SubmitClaims, "Save shared local claims and evidence relations in one update."),
    "read_network": (ReadNetworkAction, "Batch up to four independent reads."),
    "read_cli": (ReadCliAction, "Read an authorized command from executable_read_targets. "
                               "Batch up to four independent reads."),
    "inspect_evidence": (InspectEvidenceAction, "See results for locators and evidence_working_set "
                         "for excerpts. Batch two to four independent archive queries by themselves."),
    "load_skill": (LoadSkillAction, "Call this tool alone."),
    "submit_verification_update": (
        SubmitVerificationUpdate,
        "Submit one incremental update per response, alone or with report or independent reads. "
        "Await any needed read or grant. Use unique local: aliases here and committed IDs across "
        "responses. Replace active records with supersedes or withdraw with retract_refs. "
        "Use exact target_objects grounded by the claim. For a directional comparison ground each "
        "goal.object_refs participant with structured evidence or a claim with that sole target. "
        "premise_conflict requires REFUTED and counterevidence from basis_refs. With SUPPORTED "
        "and new evidence on the same subject, reviewed_conflict_refs cites eligible prior conflicts.",
    ),
    "check_claims": (FormalChecks, "Run optional deterministic checks for authorized typed claims."),
    "discover_binding": (DiscoverBindingAction, "Resolve an authorized policy binding."),
    "retry_obligation": (RetryObligationAction, "Retry an eligible formal obligation."),
    "request_discovery": (RequestDiscoveryAction, "Request scoped discovery of missing structure."),
    "request_verification_read": (RequestVerificationRead, "Request one read-only CLI command. "
                                  "Wait for a grant before reading."),
    "report": (ReportVerification, "Close the assignment. Omit assessment_refs to select the sole "
               "applicable assigned-goal assessment. Otherwise select distinct current IDs or "
               "same-response aliases. An explicit [] selects none. GOAL_PREMISE_INVALID needs a "
               "Lead grounded by selected refutations."),
}
_KINDS = {"report": "REPORT_VERIFICATION"}


def _action_tool(name: str, model: type, description: str) -> dict:
    if name in {"read_network", "load_skill", "inspect_evidence"}:
        tool = base_native_tool(name)
        tool["function"]["description"] += " " + description
        return tool
    tool = function_tool(name, model, description, "kind")
    tool["function"]["parameters"] = compact_schema(
        tool["function"]["parameters"],
        description_limit=0 if name in {"request_discovery", "check_claims"} else None,
    )
    return tool


def verification_native_tools(
    assignment: VerificationAssignment,
    *,
    formal: bool,
    discovery: bool,
    evidence: bool,
    closing: bool = False,
    network_reads: bool = True,
    read_operations: Collection[str] | None = None,
    request_read: bool = False,
    symptom_count: int = 0,
) -> list[dict]:
    names = set(_ACTIONS)
    if closing:
        names = {"submit_verification_update", "report"}
    else:
        operations = assignment.observation_operations if read_operations is None else read_operations
        if not network_reads or not set(operations) - {"READ_CLI"}:
            names.discard("read_network")
        if not network_reads or "READ_CLI" not in operations:
            names.discard("read_cli")
        if not discovery:
            names.discard("request_discovery")
        if not network_reads or not request_read:
            names.discard("request_verification_read")
        if not formal:
            names.difference_update({"check_claims", "retry_obligation"})
        if not policy_binding_discovery(assignment):
            names.discard("discover_binding")
        if not evidence:
            names.discard("inspect_evidence")
    tools = [
        _action_tool(name, model, description)
        for name, (model, description) in _ACTIONS.items() if name in names
    ]
    schema = next(
        tool["function"]
        for tool in tools
        if tool["function"]["name"] == "submit_verification_update"
    )["parameters"]
    schema["anyOf"] = [
        {"required": [name], "properties": {name: {"minItems": 1}}}
        for name in schema["properties"]
    ]
    judgment = schema["$defs"]["VerificationJudgment"]
    schema["$defs"]["EvidenceQuote"]["description"] = (
        "Use the observation ID or delivered raw Evidence ID as source. Copy a unique exact "
        "stdout excerpt from a delivered window, up to 2048 UTF-8 bytes."
    )
    if symptom_count <= 1:
        judgment["properties"].pop("target_symptom_indices")
    schema["$defs"]["CurrentGoalJudgment"] = {
        **judgment,
        "properties": {field: judgment["properties"][field]
                       for field in ("judgment", "rationale", "basis_refs")},
    }
    schema["properties"]["assessments"]["items"] = {"anyOf": [
        {"$ref": "#/$defs/CurrentGoalJudgment"},
        {"$ref": "#/$defs/VerificationJudgment"},
    ]}
    if evidence and not closing:
        tools.append(base_native_tool("query_topology"))
    return tools


def verification_native_action(
    name: str, arguments: dict, *, symptom_count: int = 0,
) -> VerificationAction:
    if name == "query_topology":
        return InspectEvidenceAction(kind="INSPECT_EVIDENCE", request=base_native_request(name, arguments))
    if name in {"read_network", "load_skill", "inspect_evidence"}:
        return _ACTIONS[name][0](kind=name.upper(), request=base_native_request(name, arguments))
    if name == "check_claims":
        return EvaluateAction(kind="EVALUATE", claims=validate_arguments(FormalChecks, arguments).claims)
    model, _ = _ACTIONS[name]
    action = validate_arguments(model, arguments, kind=_KINDS.get(name, name.upper()))
    if isinstance(action, SubmitVerificationUpdate) and symptom_count <= 1:
        for index, judgment in enumerate(action.assessments):
            if "target_symptom_indices" in judgment.model_fields_set:
                raise tool_failure(
                    "SYMPTOM_SELECTOR_UNAVAILABLE", f"assessments[{index}].target_symptom_indices",
                    "Use claims_causal_effect to declare the effect on the single reported "
                    "symptom.",
                    stage="TOOL_ARGUMENT_VALIDATION",
                )
    return action


def check_verification_batch(actions: tuple[VerificationAction, ...]) -> None:
    updates = [action for action in actions if isinstance(action, SubmitVerificationUpdate)]
    reports = [action for action in actions if isinstance(action, ReportVerification)]
    reads = [action for action in actions if isinstance(action, (ReadCliAction, ReadNetworkAction))
             or isinstance(action, InspectEvidenceAction) and action.request.operation in {
                 "search", "list_observations", "inspect", "read", "get_reasoning_graph",
             }]
    archive_queries = sum(isinstance(action, InspectEvidenceAction) for action in reads)
    if len(updates) > 1 or len(reports) > 1 or (
        reports and len(actions) != len(updates) + 1
    ) or (len(actions) > 1 and not reports and (
        len(reads) > 4 or len(updates) + len(reads) != len(actions)
        or (archive_queries > 1 and archive_queries != len(actions))
    )):
        raise tool_failure(
            "INVALID_VERIFICATION_BATCH", "tool_calls",
            "Use load_skill alone. Use up to four independent reads. Multiple archive queries "
            "form an archive-only batch. An update may accompany existing independent actions, "
            "and REPORT may accompany an update.",
        )
    if reports:
        aliases = {row.ref for row in updates[0].assessments} if updates else set()
        if any(ref.startswith("local:") and ref not in aliases for ref in reports[0].assessment_refs):
            raise tool_failure(
                "UNKNOWN_REPORT_LOCAL_REF", "assessment_refs",
                "Use a committed Assessment ID or an Assessment alias from this response.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
