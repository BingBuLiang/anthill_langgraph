"""Native functions for one authorized verification assignment."""

from collections.abc import Collection
from typing import Self

from pydantic import Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from anthill.case.orchestration.verification_admission import policy_binding_discovery
from anthill.contracts.base import StrictModel
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    CausalScope,
    ClaimProposal,
    DirectAssessment,
    DiscoverBindingAction,
    EvaluateAction,
    InspectEvidenceAction,
    LoadSkillAction,
    PremiseRole,
    ProposalText,
    ReadCliAction,
    ReadNetworkAction,
    ReportAction,
    RequestDiscoveryAction,
    RetryObligationAction,
    RivalDisposition,
    RivalRelation,
    StopAction,
    VerificationAssignment,
    VerificationReferenceIssue,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    argument_failure,
    base_native_request,
    base_native_tool,
    compact_schema,
    function_tool,
    tool_failure,
    validate_arguments,
)


class EvaluationIntent(DirectAssessment):
    """Evaluate the assigned Goal, state a local proposition, or revise an admitted premise."""

    explanation: ProposalText = Field(
        description="Required for each assessment. Explain how the cited basis bears on this specific judgment and what limits the inference.",
    )
    statement: ProposalText | None = None
    premise_ref: ProposalText | None = Field(
        default=None, description="A current premise or assessment ID from this assignment.",
    )
    premise_role: PremiseRole | None = None
    conclusion_scope: ProposalText | None = None
    causal_scope: CausalScope | None = None
    rival_relation: RivalRelation | None = None
    rival_disposition: RivalDisposition | None = None
    addresses_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def target(self) -> Self:
        local_fields = {
            name for name in self.model_fields_set - DirectAssessment.model_fields.keys()
            if getattr(self, name)
        }
        if self.statement and self.premise_ref:
            raise PydanticCustomError(
                "verification_assessment_target_conflict",
                "Use statement for a new local proposition or premise_ref for a revision. Omit the other.",
                {"field": "premise_ref"},
            )
        if local_fields and not (self.statement or self.premise_ref):
            raise PydanticCustomError(
                "verification_assessment_local_target_required",
                "Supply statement for a local proposition, or omit local scope and rival fields to assess the assigned Goal.",
                {"field": "statement"},
            )
        if self.premise_ref and local_fields - {"premise_ref"}:
            raise PydanticCustomError(
                "verification_assessment_revision_scope",
                "With premise_ref, omit local scope, role, rival and addresses_refs fields. The existing identity and scope apply.",
                {"field": "premise_ref"},
            )
        return self

    def bind(self, admitted: tuple[AssessmentRecord, ...]) -> DirectAssessment | AssessmentPremise:
        common = self.model_dump(include=set(DirectAssessment.model_fields))
        if self.premise_ref:
            record = next((
                row for row in admitted if self.premise_ref in {row.premise_id, row.assessment_id}
            ), None)
            if record is None:
                raise tool_failure(
                    "UNKNOWN_PREMISE_REF", "premise_ref",
                    "Use a current premise or assessment ID from this assignment.",
                    stage="TOOL_ARGUMENT_VALIDATION",
                )
            if record.direct_goal_answer:
                return DirectAssessment.model_validate(common)
            local = record.proposal.model_dump(include={
                "statement", "conclusion_scope", "causal_scope", "premise_role",
                "rival_relation", "rival_disposition", "addresses_refs",
            })
            return AssessmentPremise.model_validate({**local, **common})
        if self.statement is None:
            return DirectAssessment.model_validate(common)
        return AssessmentPremise.model_validate({
            **common,
            **self.model_dump(exclude={"premise_ref"}, exclude_none=True),
        })


class EvaluationBatch(StrictModel):
    """Open assessments and optional independent formal checker proposals."""

    assessments: list[EvaluationIntent] = Field(default_factory=list, max_length=16)
    claims: list[ClaimProposal] = Field(
        default_factory=list, max_length=16,
        description="Optional formal checker proposals. Use assessments for open local judgments.",
    )

ReportIntent = ReportAction[EvaluationIntent]


def bind_report(
    arguments: dict, admitted: tuple[AssessmentRecord, ...],
) -> StopAction:
    """Validate each new judgment and summary field without discarding sibling judgments."""
    summary = {}
    issues = []
    for name in ("reason", "decision_impact", "unresolved_conditions", "limitations"):
        if name not in arguments:
            continue
        try:
            field = validate_arguments(ReportIntent, {name: arguments[name]}, kind="STOP")
        except ModelCallFailed as failure:
            issues.extend(_report_issues(failure, "report"))
        else:
            summary[name] = getattr(field, name)
    if arguments.keys() - (ReportIntent.model_fields.keys() - {"kind"}):
        issues.append(VerificationReferenceIssue(
            field="report", code="UNDECLARED_REPORT_FIELDS", invalid_refs=(),
            reference_source="Use assessments, reason, unresolved_conditions, limitations or decision_impact. The Host records execution status.",
        ))
    rows = arguments.get("assessments", [])
    if not isinstance(rows, list) or len(rows) > 16:
        issues.append(_invalid_assessment_array())
        rows = []
    return StopAction(
        kind="STOP", assessments=_bind_assessments(rows, admitted),
        report_issues=tuple(issues), **summary,
    )


def _invalid_assessment_array() -> VerificationReferenceIssue:
    return VerificationReferenceIssue(
        field="action.assessments", code="INVALID_ASSESSMENT_ARRAY", invalid_refs=(),
        reference_source="Supply an array of at most 16 judgments.",
    )


def _bind_assessments(
    rows: list, admitted: tuple[AssessmentRecord, ...],
) -> list[DirectAssessment | AssessmentPremise | VerificationReferenceIssue]:
    assessments = []
    for index, row in enumerate(rows):
        try:
            assessments.append(EvaluationIntent.model_validate(row).bind(admitted))
        except ValidationError as exc:
            failure = argument_failure(exc, EvaluationIntent.model_json_schema())
            assessments.append(_report_issues(failure, f"action.assessments[{index}]")[0])
        except ModelCallFailed as failure:
            assessments.append(_report_issues(failure, f"action.assessments[{index}]")[0])
    return assessments


def _report_issues(failure: ModelCallFailed, prefix: str) -> tuple[VerificationReferenceIssue, ...]:
    return tuple(
        VerificationReferenceIssue(
            field=prefix if issue["field_path"] == "$" else f'{prefix}.{issue["field_path"]}',
            code=str(issue["error_type"]), invalid_refs=(), reference_source=str(issue["message"]),
        )
        for issue in failure.detail
    )


_ACTIONS = {
    "read_network": (ReadNetworkAction, "Acquire an authorized structured observation."),
    "read_cli": (ReadCliAction, "Acquire an authorized read-only CLI observation."),
    "inspect_evidence": (InspectEvidenceAction, "Find material, inspect an Evidence, Observation, Span or Assessment ref, or read a raw archive range."),
    "load_skill": (LoadSkillAction, "Discover or load a relevant skill."),
    "evaluate": (EvaluationBatch, "Submit ready local or overall judgments together. Cite delivered basis and its polarity. A necessary condition can reference an earlier assessments[n] in this batch."),
    "discover_binding": (DiscoverBindingAction, "Resolve an authorized policy binding."),
    "retry_obligation": (RetryObligationAction, "Retry an eligible formal obligation."),
    "request_discovery": (RequestDiscoveryAction, "Request Scoping to discover missing structure within this assignment."),
    "report": (ReportIntent, "Return completed work and gaps. Use the same assessments items as evaluate, including an explanation on each item."),
}


def _action_tool(name: str, model: type, description: str) -> dict:
    if name in {"read_network", "load_skill", "inspect_evidence"}:
        return base_native_tool(name)
    tool = function_tool(name, model, description, "kind")
    schema = compact_schema(tool["function"]["parameters"])
    # These formal objects carry extensive domain documentation for humans.
    for ref, description in {
        "AtomicClaim": "Typed assertion submitted to a deterministic checker.",
        "ObjectRef": "Network object type and its identifying keys.",
        "ClaimScope": "The device and optional routing scope of the assertion.",
    }.items():
        if ref in schema.get("$defs", {}):
            schema["$defs"][ref]["description"] = description
    tool["function"]["parameters"] = schema
    return tool


def verification_native_tools(
    assignment: VerificationAssignment, *, formal: bool, discovery: bool, evidence: bool,
    closing: bool = False, network_reads: bool = True,
    read_operations: Collection[str] | None = None,
) -> list[dict]:
    if closing:
        model, description = _ACTIONS["report"]
        return [_action_tool("report", model, description)]
    names = set(_ACTIONS)
    if not network_reads:
        names.difference_update({"read_network", "read_cli"})
    operations = assignment.observation_operations if read_operations is None else read_operations
    if not set(operations) - {"READ_CLI"}:
        names.discard("read_network")
    if "READ_CLI" not in operations:
        names.discard("read_cli")
    if not discovery:
        names.discard("request_discovery")
    if not formal:
        names.discard("retry_obligation")
    if not policy_binding_discovery(assignment):
        names.discard("discover_binding")
    if not evidence:
        names.discard("inspect_evidence")
    tools = [
        _action_tool(name, model, description)
        for name, (model, description) in _ACTIONS.items() if name in names
    ]
    if evidence:
        tools.append(base_native_tool("query_topology"))
    return tools


def verification_native_action(
    name: str, arguments: dict, *, admitted: tuple[AssessmentRecord, ...] = (),
):
    if name == "query_topology":
        return InspectEvidenceAction(kind="INSPECT_EVIDENCE", request=base_native_request(name, arguments))
    if name in {"read_network", "load_skill", "inspect_evidence"}:
        return _ACTIONS[name][0](kind=name.upper(), request=base_native_request(name, arguments))
    if name == "report":
        return bind_report(arguments, admitted)
    if name == "evaluate":
        envelope = {key: value for key, value in arguments.items() if key != "assessments"}
        batch = validate_arguments(EvaluationBatch, envelope)
        rows = arguments.get("assessments", [])
        if not isinstance(rows, list) or len(rows) > 16:
            issue = _invalid_assessment_array()
            raise tool_failure(issue.code, issue.field, issue.reference_source,
                               stage="TOOL_ARGUMENT_VALIDATION")
        try:
            return EvaluateAction(
                kind="EVALUATE", claims=batch.claims,
                assessments=_bind_assessments(rows, admitted),
            )
        except ValidationError as exc:
            raise argument_failure(exc, type(batch).model_json_schema()) from None
    model, _ = _ACTIONS[name]
    return validate_arguments(model, arguments, kind=name.upper())
