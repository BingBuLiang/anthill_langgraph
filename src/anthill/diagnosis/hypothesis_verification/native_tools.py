"""Provider functions for one authorized verification assignment."""

from collections.abc import Collection


from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.diagnosis import CliReadProposal
from anthill.contracts.goals import (
    InspectEvidenceAction,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    ReportVerification,
    RequestDiscoveryAction,
    RequestVerificationScope,
    VerificationAction,
    VerificationAssignment,
)
from anthill.diagnosis.agents.native_tools import (
    ClaimAction,
    RelateAction,
    base_native_request,
    base_native_tool,
    cognition_action,
    compact_schema,
    function_tool,
    observe_request,
    observe_tool,
    tool_failure,
    validate_arguments,
)


_ACTIONS = {
    "claim": (ClaimAction, ClaimAction.__doc__),
    "relate": (RelateAction, RelateAction.__doc__),
    "look": (InspectEvidenceAction, ""),
    "learn": (LoadSkillAction, "Use newly loaded guidance in a later response."),
    "request_discovery": (RequestDiscoveryAction, "Request scoped discovery of missing structure."),
    "request_scope": (RequestVerificationScope, "Request additional devices within the parent Case authority."),
    "report": (
        ReportVerification,
        "Report your independent assessment of the assigned proposition when the material supports a judgment "
        "or material gaps remain unresolved. Cite delivered evidence or eligible claims in basis_refs and "
        "list material gaps in unresolved. "
        "A completed assessment may be PROVISIONAL or UNDETERMINED. "
        "Use null when you have no evaluation.",
    ),
}
_KINDS = {"report": "REPORT_VERIFICATION", "request_scope": "REQUEST_VERIFICATION_SCOPE",
          "look": "INSPECT_EVIDENCE", "learn": "LOAD_SKILL"}


def _action_tool(name: str, model: type, description: str) -> dict:
    if name in {"learn", "look"}:
        return base_native_tool(name, diagnosis=True)
    tool = function_tool(name, model, description, "kind")
    tool["function"]["parameters"] = compact_schema(
        tool["function"]["parameters"],
        description_limit=0 if name == "request_discovery" else None,
    )
    return tool


def verification_native_tools(
    assignment: VerificationAssignment,
    *,
    discovery: bool,
    evidence: bool,
    raw_text_available: bool = True,
    closing: bool = False,
    network_reads: bool = True,
    read_operations: Collection[str] | None = None,
    scope_expansion: bool = False,
) -> list[dict]:
    names = set(_ACTIONS)
    tools = []
    if closing:
        names = {"report"}
    else:
        operations = assignment.observation_operations if read_operations is None else read_operations
        if network_reads and operations:
            tools.append(observe_tool(cli="READ_CLI" in operations, structured=bool(set(operations) - {"READ_CLI"})))
        if not discovery:
            names.discard("request_discovery")
        if not scope_expansion:
            names.discard("request_scope")
        if not evidence or not raw_text_available:
            names.discard("look")
    tools.extend(
        _action_tool(name, model, description)
        for name, (model, description) in _ACTIONS.items() if name in names
    )
    if evidence and not closing:
        tools.append(base_native_tool("explore", diagnosis=True))
    return tools


def verification_native_action(
    name: str, arguments: dict, *, raw_text_available: bool = True,
) -> VerificationAction:
    if name == "observe":
        request = observe_request(arguments)
        if isinstance(request, CliReadProposal):
            return ReadCliAction(kind="READ_CLI", request=request)
        return ReadNetworkAction(kind="READ_NETWORK", request=request)
    if name == "explore":
        return InspectEvidenceAction(kind="INSPECT_EVIDENCE", request=base_native_request(name, arguments))
    if name in {"learn", "look"}:
        return _ACTIONS[name][0](
            kind=_KINDS[name], request=base_native_request(name, arguments, allow_raw=raw_text_available),
        )
    if name in {"claim", "relate"}:
        return cognition_action(name, arguments)
    model, _ = _ACTIONS[name]
    return validate_arguments(model, arguments, kind=_KINDS.get(name, name.upper()))


def check_verification_batch(actions: tuple[VerificationAction, ...]) -> None:
    updates = [action for action in actions if isinstance(action, SubmitClaims)]
    reports = [action for action in actions if isinstance(action, ReportVerification)]
    reads = [action for action in actions if isinstance(
        action, (ReadCliAction, ReadNetworkAction, InspectEvidenceAction, LoadSkillAction),
    )]
    if len(updates) > 1 or len(reports) > 1 or (
        reports and len(actions) != 1
    ) or (len(actions) > 1 and not reports and (
        len(reads) > 5 or len(updates) + len(reads) != len(actions)
    )):
        raise tool_failure(
            "INVALID_VERIFICATION_BATCH", "tool_calls",
            "Use up to five independent investigations and at most one cognition update. "
            "Submit REPORT, scope expansion, and discovery requests separately.",
        )
