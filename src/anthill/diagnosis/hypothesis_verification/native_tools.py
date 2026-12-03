"""Native functions for one authorized verification assignment."""

from typing import Self

from pydantic import Field, model_validator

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
    RequestDiscoveryAction,
    RetryObligationAction,
    RivalDisposition,
    RivalRelation,
    StopAction,
    VerificationAssignment,
)
from anthill.diagnosis.agents.native_tools import (
    base_native_request, base_native_tool, compact_schema, function_tool, tool_failure,
    validate_arguments,
)


class EvaluationIntent(DirectAssessment):
    """Evaluate the assigned Goal, state a local proposition, or revise an admitted premise."""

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
        local_fields = self.model_fields_set - DirectAssessment.model_fields.keys()
        if self.statement and self.premise_ref:
            raise ValueError("Choose either statement or premise_ref.")
        if local_fields and not (self.statement or self.premise_ref):
            raise ValueError("Local assessment fields require statement or premise_ref.")
        if self.premise_ref and local_fields != {"premise_ref"}:
            raise ValueError("Retain the existing premise identity and scope when using premise_ref.")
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
                "rival_relation", "addresses_refs",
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

    @model_validator(mode="after")
    def require_work(self) -> Self:
        if not (self.assessments or self.claims):
            raise ValueError("Supply at least one assessment or formal checker proposal.")
        return self


class ReportIntent(StopAction):
    assessments: list[EvaluationIntent] = Field(
        default_factory=list, max_length=16,
        description="Optional final overall or local judgments using the same references as evaluate.",
    )


_ACTIONS = {
    "read_network": (ReadNetworkAction, "Acquire an authorized structured observation."),
    "read_cli": (ReadCliAction, "Acquire an authorized read-only CLI observation."),
    "inspect_evidence": (InspectEvidenceAction, "Find material, inspect an Evidence, Observation, Span or Assessment ref, or read a raw archive range."),
    "load_skill": (LoadSkillAction, "Discover or load a relevant skill."),
    "evaluate": (EvaluationBatch, "Commit an evidence-backed local judgment when it is ready, even if other conditions remain open. Cite delivered basis and its polarity. A necessary condition can reference an earlier assessments[n] in this batch."),
    "discover_binding": (DiscoverBindingAction, "Resolve an authorized policy binding."),
    "retry_obligation": (RetryObligationAction, "Retry an eligible formal obligation."),
    "request_discovery": (RequestDiscoveryAction, "Request Scoping to discover missing structure within this assignment."),
    "report": (ReportIntent, "Return the work completed, remaining gaps, and optional final grounded evaluations."),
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
) -> list[dict]:
    if closing:
        model, description = _ACTIONS["report"]
        return [_action_tool("report", model, description)]
    names = set(_ACTIONS)
    if not network_reads:
        names.difference_update({"read_network", "read_cli"})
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
    if name in {"evaluate", "report"}:
        from pydantic import ValidationError

        from anthill.diagnosis.agents.native_tools import argument_failure

        if name == "report":
            batch = validate_arguments(ReportIntent, arguments, kind="STOP")
        else:
            batch = validate_arguments(EvaluationBatch, arguments)
        try:
            if isinstance(batch, ReportIntent):
                return StopAction(
                    kind="STOP", reason=batch.reason, decision_impact=batch.decision_impact,
                    assessment=batch.assessment,
                    assessments=[item.bind(admitted) for item in batch.assessments],
                )
            return EvaluateAction(
                kind="EVALUATE", claims=batch.claims,
                assessments=[item.bind(admitted) for item in batch.assessments],
            )
        except ValidationError as exc:
            raise argument_failure(exc, type(batch).model_json_schema()) from None
    model, _ = _ACTIONS[name]
    return validate_arguments(model, arguments, kind="STOP" if name == "report" else name.upper())
