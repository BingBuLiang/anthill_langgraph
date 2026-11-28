"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from json import dumps
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.diagnosis import (
    AlternativeJudgment,
    CandidateInterpretation,
    CliReadProposal,
    ContradictionJudgment,
    DecisionBasis,
    DiagnosisDecisionProposal,
    DiagnosisReadProposal,
    FaultAnchor,
    SkillLoadProposal,
)
from anthill.contracts.enums import DiagnosisDecision, NextAction
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.goals import (
    AssessmentTier,
    CausalScope,
    EvidenceAssessment,
    ProposalText,
    VerificationGoalProposal,
    VerificationPurpose,
    VerificationReport,
    _validate_goal_fields,
    validate_assessment_scope_fields,
)
from anthill.contracts.scopes import (
    CandidateDomainProposal,
    InvestigationTarget,
    ScopeExpansionRequest,
)
from anthill.contracts.scoping import ScopingGoal
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.hypothesis_verification.tool import VerificationCall


class HypothesisUpdate(StrictModel):
    ref: ProposalText = Field(max_length=64)
    mechanism: ProposalText | None = Field(default=None, max_length=600)
    rationale: ProposalText | None = Field(default=None, max_length=800)
    investigation_priority: Literal["PRIMARY", "COMPETING", "DEPRIORITIZED"] | None = None
    finding_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8,
        description=(
            "Current Findings that support this hypothesis. When updating this list, "
            "cite the complete support set. Use conflicting_findings for counterevidence."
        ),
    )
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    knowledge_refs: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    interpretation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    fault_targets: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=4,
        description=(
            "Structured attribution targets: the devices this hypothesis names as the "
            "candidate root cause. Distinct from finding_refs (evidence sources) and from "
            "the mechanism prose. Only devices in this field are subject to the "
            "excluded-fault-target admission check; an excluded device may still appear as "
            "an evidence source, propagation node, or dependency in finding_refs or prose."
        ),
    )
    explanation_status: Literal["ADEQUATE", "INCOMPLETE", "INSUFFICIENT", "CHALLENGED"] | None = (
        None
    )
    # Retain legacy caller compatibility. The model-facing contract uses finding_refs.
    supported_findings: Annotated[tuple[ProposalText, ...], SkipJsonSchema()] = Field(
        default=(), max_length=8,
    )
    conflicting_findings: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=8,
        description=(
            "Findings that counter this mechanism or one of its core preconditions "
            "($WEAKENS$ / the X dimension, §5.3/5.4). By nature usually OUTSIDE "
            "finding_refs (counter-evidence is not support); the Host verifies they are "
            "current available Findings. A CONTRADICTED explanation_status requires at "
            "least one conflicting_finding."
        ),
    )
    unresolved_preconditions: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=8,
        description=(
            "Preconditions / user-propositions this mechanism requires but which are NOT "
            "yet met or verified (the A/U dimensions, §5.3 REQUIRES). These are honest "
            "gaps, not excuses; they feed the next Verification Goal or an "
            "explanation_status of INCOMPLETE/INSUFFICIENT."
        ),
    )
    necessary_unknown_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8,
        description="Critical Unknown IDs that must be resolved for this mechanism to conclude.",
    )
    most_specific_localization: ProposalText | None = Field(
        default=None,
        max_length=200,
        description=(
            "The most specific localization this explanation defends (the L dimension, "
            "§5.4): fault domain -> device -> configuration object -> configuration "
            "entry. Plain descriptive text; the Host does not interpret it."
        ),
    )
    alternative_to: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=4,
        description=(
            "Refs of competing candidate explanations this hypothesis explicitly sets "
            "itself against ($ALTERNATIVE_TO$, §5.3). Two hypotheses may both be checked; "
            "declaring competition does NOT assert mutual exclusion and does NOT assert "
            "co-occurrence. Used by the Host to audit whether the decisive evidence "
            "actually discriminates them."
        ),
    )

    @model_validator(mode="after")
    def unique_fault_targets(self) -> Self:
        if len(set(self.fault_targets)) != len(self.fault_targets):
            raise PydanticCustomError(
                "diagnosis_unique_fault_targets", "fault_targets must be unique",
                {"field": "fault_targets"},
            )
        return self


class Hypothesis(HypothesisUpdate):
    """Host state for an accepted hypothesis revision."""

    mechanism: ProposalText = Field(max_length=600)
    rationale: ProposalText = Field(max_length=800)
    explanation_status: Literal["ADEQUATE", "INCOMPLETE", "INSUFFICIENT", "CONTRADICTED"] | None = None
    assessment: Literal["PROPOSED", "RETAINED", "WEAKENED", "STRENGTHENED", "SUPPORTED"] | None = None
    evidence_assessment: EvidenceAssessment | None = None
    assessment_basis_refs: tuple[ProposalText, ...] = ()


class HypothesisAdmissionIssue(StrictModel):
    """L4 structured rejection feedback for hypothesis admission."""

    code: Literal[
        "EXCLUDED_FAULT_TARGET",
        "DENIED_READ_TARGET",
        "DENIED_OPERATION",
        "NON_INDEPENDENT_SOURCE",
    ]
    rejected_hypothesis_refs: tuple[str, ...] = ()
    rejected_fault_targets: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    reason: str = Field(max_length=1200)
    retryable: bool = True


class CriticalUnknown(StrictModel):
    ref: ProposalText = Field(max_length=64)
    question: ProposalText = Field(max_length=600)
    hypothesis_refs: tuple[ProposalText, ...] = Field(min_length=1, max_length=4)
    investigation_value: ProposalText | None = Field(default=None, max_length=400)
    target_objects: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    supersedes_ref: ProposalText | None = Field(default=None, max_length=64)


class QuestionDisposition(StrictModel):
    question_ref: ProposalText | None = Field(default=None, max_length=64)
    outcome: Literal["ANSWERED", "OPEN", "NOT_APPLICABLE", "NO_CHANGE", "DROPPED"]
    reason: ProposalText = Field(max_length=600)
    answer: ProposalText | None = Field(default=None, max_length=600)
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def answered_has_basis(self) -> Self:
        if self.outcome == "ANSWERED" and (not self.answer or not self.basis_refs):
            raise PydanticCustomError(
                "diagnosis_answered_requires_basis",
                "outcome=ANSWERED requires both non-empty answer and non-empty basis_refs.",
                {"field": "basis_refs"},
            )
        return self


class ReadNetworkDiagnosisAction(StrictModel):
    kind: Literal["READ_NETWORK"] = "READ_NETWORK"
    request: DiagnosisReadProposal
    investigate_question: ProposalText | None = Field(default=None, max_length=64)


class ReadCliDiagnosisAction(StrictModel):
    kind: Literal["READ_CLI"] = "READ_CLI"
    request: CliReadProposal
    investigate_question: ProposalText | None = Field(default=None, max_length=64)


class InspectEvidenceDiagnosisAction(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"] = "INSPECT_EVIDENCE"
    request: EvidenceAction
    investigate_question: ProposalText | None = Field(default=None, max_length=64)


class LoadSkillDiagnosisAction(StrictModel):
    kind: Literal["LOAD_SKILL"] = "LOAD_SKILL"
    request: SkillLoadProposal


class DelegateScopingAction(StrictModel):
    kind: Literal["DELEGATE_SCOPING"] = "DELEGATE_SCOPING"
    goal: ScopingGoal
    investigate_question: ProposalText | None = Field(default=None, max_length=64)


class ReviseScopeAction(StrictModel):
    kind: Literal["REVISE_SCOPE"] = "REVISE_SCOPE"
    base_revision: int = Field(strict=True, ge=0)
    proposed_targets: tuple[InvestigationTarget, ...] = ()
    candidate_domains: tuple[CandidateDomainProposal, ...] = ()
    rationale: ProposalText
    supporting_evidence_refs: tuple[ProposalText, ...] = ()

    @model_validator(mode="after")
    def has_something_to_revise(self) -> Self:
        if not self.proposed_targets and not self.candidate_domains:
            raise PydanticCustomError(
                "diagnosis_scope_revision_empty",
                "Supply at least one proposed_targets or candidate_domains entry for REVISE_SCOPE.",
                {"field": "proposed_targets"},
            )
        return self

    def to_scope_expansion_request(
        self,
        *,
        request_id: str,
        goal_id: str,
        case_id: str,
        current_scope_ref: str,
    ) -> ScopeExpansionRequest:
        return ScopeExpansionRequest(
            request_id=request_id,
            goal_id=goal_id,
            case_id=case_id,
            current_scope_ref=current_scope_ref,
            base_revision=self.base_revision,
            proposed_targets=self.proposed_targets,
            candidate_domains=self.candidate_domains,
            rationale=self.rationale,
            supporting_evidence_refs=self.supporting_evidence_refs,
        )


class VerifyOpenAction(StrictModel):
    """Delegate an open proposition, comparison, or causal assessment to the Verifier."""

    kind: Literal["VERIFY_OPEN"] = "VERIFY_OPEN"
    question: ProposalText
    targets: tuple[InvestigationTarget, ...] = Field(min_length=1, max_length=4)
    purpose: VerificationPurpose = VerificationPurpose.CONFIRM_MECHANISM
    hypothesis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    critical_unknown_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    object_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    finding_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    expected_decision_impact: ProposalText = "Determine whether the targeted proposition holds."
    parent_goal_ref: ProposalText | None = None
    assessment_tier: AssessmentTier | None = None
    assessment_scope: ProposalText | None = None
    causal_scope: CausalScope | None = None
    assessment_conjuncts: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    investigate_question: ProposalText | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_open_goal(self) -> Self:
        validate_assessment_scope_fields(
            assessment_tier=self.assessment_tier,
            assessment_scope=self.assessment_scope,
            causal_scope=self.causal_scope,
            assessment_conjuncts=self.assessment_conjuncts,
        )
        _validate_goal_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
            critical_unknown_refs=self.critical_unknown_refs,
            object_refs=self.object_refs,
            evidence_refs=self.evidence_refs,
            span_refs=self.span_refs,
            finding_refs=self.finding_refs,
            parent_goal_ref=self.parent_goal_ref,
        )
        return self

    def to_verification_call(self) -> VerificationCall:
        return VerificationCall(
            goal=VerificationGoalProposal(
                question=self.question,
                purpose=self.purpose,
                hypothesis_refs=self.hypothesis_refs,
                critical_unknown_refs=self.critical_unknown_refs,
                object_refs=self.object_refs,
                span_refs=self.span_refs,
                evidence_refs=self.evidence_refs,
                finding_refs=self.finding_refs,
                expected_decision_impact=self.expected_decision_impact,
                parent_goal_ref=self.parent_goal_ref,
                assessment_tier=self.assessment_tier,
                assessment_scope=self.assessment_scope,
                causal_scope=self.causal_scope,
                assessment_conjuncts=self.assessment_conjuncts,
            ),
            requested_operation=None,
            targets=self.targets,
        )


class VerifyFormalAction(StrictModel):
    """Delegate formal predicate and exact-target verification to the Verifier."""

    kind: Literal["VERIFY_FORMAL"] = "VERIFY_FORMAL"
    requested_operation: ProposalText = Field(max_length=80)
    targets: tuple[InvestigationTarget, ...] = Field(min_length=1, max_length=4)
    question: ProposalText
    purpose: VerificationPurpose = VerificationPurpose.DISCOVER_DEPENDENCY
    hypothesis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    critical_unknown_refs: tuple[ProposalText, ...] = Field(min_length=1, max_length=4)
    object_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    finding_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    route_input_finding_ref: ProposalText | None = None
    route_input_evidence_ref: ProposalText | None = None
    expected_decision_impact: ProposalText = "Formally verify the specified predicate and targets."
    parent_goal_ref: ProposalText | None = None
    investigate_question: ProposalText | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_formal_goal(self) -> Self:
        _validate_goal_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
            critical_unknown_refs=self.critical_unknown_refs,
            object_refs=self.object_refs,
            evidence_refs=self.evidence_refs,
            span_refs=self.span_refs,
            finding_refs=self.finding_refs,
            parent_goal_ref=self.parent_goal_ref,
        )
        return self

    def to_verification_call(self) -> VerificationCall:
        return VerificationCall(
            goal=VerificationGoalProposal(
                question=self.question,
                purpose=self.purpose,
                hypothesis_refs=self.hypothesis_refs,
                critical_unknown_refs=self.critical_unknown_refs,
                object_refs=self.object_refs,
                span_refs=self.span_refs,
                evidence_refs=self.evidence_refs,
                finding_refs=self.finding_refs,
                expected_decision_impact=self.expected_decision_impact,
                parent_goal_ref=self.parent_goal_ref,
                route_input_finding_ref=self.route_input_finding_ref,
                route_input_evidence_ref=self.route_input_evidence_ref,
            ),
            requested_operation=self.requested_operation,
            targets=self.targets,
        )


class ConcludeAction(StrictModel):
    """Submit a formal grounded RCA conclusion for Host C1-C5 admission."""

    kind: Literal["CONCLUDE"] = "CONCLUDE"
    case_revision: int = Field(ge=0)
    scope_revision: int = Field(ge=0)
    evidence_version: ProposalText
    selected_hypotheses: tuple[ProposalText, ...] = Field(min_length=1)
    anchors: tuple[FaultAnchor, ...] = Field(min_length=1)
    causal_adequacy: DecisionBasis
    explained_symptoms: tuple[ProposalText, ...] = Field(min_length=1)
    alternatives: tuple[AlternativeJudgment, ...] = ()
    contradictions: tuple[ContradictionJudgment, ...] = ()

    def to_decision_proposal(self) -> DiagnosisDecisionProposal:
        return DiagnosisDecisionProposal(
            decision=DiagnosisDecision.CONCLUDE,
            case_revision=self.case_revision,
            scope_revision=self.scope_revision,
            evidence_version=self.evidence_version,
            selected_hypotheses=self.selected_hypotheses,
            anchors=self.anchors,
            causal_adequacy=self.causal_adequacy,
            explained_symptoms=self.explained_symptoms,
            alternatives=self.alternatives,
            contradictions=self.contradictions,
        )


class AbstainAction(StrictModel):
    """Stop diagnosis with an explicit grounded limitation and optional follow-up."""

    kind: Literal["ABSTAIN"] = "ABSTAIN"
    reason: ProposalText = Field(max_length=1200)
    blocking_unknown_refs: tuple[ProposalText, ...] = ()
    follow_up: ProposalText | None = None


DiagnosisAction = Annotated[
    ReadNetworkDiagnosisAction
    | ReadCliDiagnosisAction
    | InspectEvidenceDiagnosisAction
    | LoadSkillDiagnosisAction
    | DelegateScopingAction
    | ReviseScopeAction
    | VerifyOpenAction
    | VerifyFormalAction
    | ConcludeAction
    | AbstainAction,
    Field(discriminator="kind"),
]

_NEXT_ACTION_BY_KIND = {
    "VERIFY_OPEN": NextAction.VERIFY,
    "VERIFY_FORMAL": NextAction.VERIFY,
    "REVISE_SCOPE": NextAction.REVISE_SCOPE,
    "READ_NETWORK": NextAction.READ_NETWORK,
    "READ_CLI": NextAction.READ_CLI,
    "LOAD_SKILL": NextAction.LOAD_SKILL,
    "INSPECT_EVIDENCE": NextAction.INSPECT_EVIDENCE,
    "DELEGATE_SCOPING": NextAction.DELEGATE_SCOPING,
    "CONCLUDE": NextAction.NONE,
    "ABSTAIN": NextAction.NONE,
}


class _DiagnosisTurnBase(StrictModel):
    candidate_interpretations: tuple[CandidateInterpretation, ...] = Field(default=(), max_length=8)
    critical_unknowns: tuple[CriticalUnknown, ...] = Field(default=(), max_length=6)
    question_dispositions: tuple[QuestionDisposition, ...] = Field(default=(), max_length=6)
    action: DiagnosisAction

    @property
    def next_action(self) -> NextAction:
        return _NEXT_ACTION_BY_KIND[self.action.kind]

    @property
    def decision(self) -> DiagnosisDecision:
        if isinstance(self.action, ConcludeAction):
            return DiagnosisDecision.CONCLUDE
        if isinstance(self.action, AbstainAction):
            return DiagnosisDecision.ABSTAIN
        return DiagnosisDecision.CONTINUE

    @property
    def stop_reason(self) -> str | None:
        return self.action.reason if isinstance(self.action, AbstainAction) else None

    @property
    def investigate_question(self) -> str | None:
        return getattr(self.action, "investigate_question", None)

    @property
    def verify_call(self) -> VerificationCall | None:
        if isinstance(self.action, (VerifyOpenAction, VerifyFormalAction)):
            return self.action.to_verification_call()
        return None

    @property
    def decision_proposal(self) -> DiagnosisDecisionProposal | None:
        if isinstance(self.action, ConcludeAction):
            return self.action.to_decision_proposal()
        return None

    @model_validator(mode="after")
    def validate_refs(self) -> Self:
        for field, items in (
            ("hypotheses", getattr(self, "hypotheses", ())),
            ("candidate_interpretations", self.candidate_interpretations),
            ("critical_unknowns", self.critical_unknowns),
        ):
            if len({item.ref for item in items}) != len(items):
                raise PydanticCustomError(
                    "diagnosis_duplicate_ref", "Use unique refs in this collection.",
                    {"field": field},
                )
        for index, hypothesis in enumerate(getattr(self, "hypotheses", ())):
            if len(set(hypothesis.finding_refs)) != len(hypothesis.finding_refs):
                raise PydanticCustomError(
                    "diagnosis_duplicate_finding_ref", "Use unique Finding refs.",
                    {"field": f"hypotheses[{index}].finding_refs"},
                )
        return self


class DiagnosisTurn(_DiagnosisTurnBase):
    """Host-resolved diagnosis turn after binding hypothesis updates."""

    hypotheses: tuple[Hypothesis, ...] = Field(default=(), max_length=4)


class DiagnosisProposal(_DiagnosisTurnBase):
    """Model-facing single-turn proposal: Semantic Revision + Single Action."""

    hypotheses: tuple[HypothesisUpdate, ...] = Field(default=(), max_length=4)


VerifyHypothesis = Callable[[VerificationCall], Awaitable[VerificationReport]]
ReviewScope = Callable[[ReviseScopeAction], Awaitable[str]]
ReviewTurn = Callable[[DiagnosisProposal, int, str | None], JsonValue | None]


@dataclass(frozen=True, slots=True)
class DiagnosisStop:
    code: str
    reason: str
    decision: DiagnosisDecision = DiagnosisDecision.ABSTAIN


MAX_CONSECUTIVE_REJECTIONS = 6


class GeneralDiagnosisAgent:
    def __init__(self, model: StructuredModel, *, max_turns: int | None = None) -> None:
        self._model = model
        definition = AgentRoleRegistry.from_package().get("diagnosis.general")
        self._instructions = definition.instructions
        self._max_turns = definition.max_turns if max_turns is None else max_turns

    async def run(
        self,
        *,
        context_pack: Callable[[], ContextPack],
        verify_hypothesis: VerifyHypothesis,
        revise_scope: ReviewScope,
        review_turn: ReviewTurn,
        required_stop: Callable[[], str | None],
        verification_operations: frozenset[str],
        read_network: Callable[[DiagnosisReadProposal], Awaitable[None]] | None = None,
        read_cli: Callable[[CliReadProposal], Awaitable[None]] | None = None,
        load_skill: Callable[[SkillLoadProposal], None] | None = None,
        inspect_evidence: Callable[[EvidenceAction], None] | None = None,
        delegate_scoping: Callable[[ScopingGoal], Awaitable[None]] | None = None,
        evidence_input: Callable[[], dict[str, JsonValue] | None] = lambda: None,
        evidence_delivered: Callable[[object, str], None] = lambda *_: None,
        carry_evidence: Callable[
            [dict[str, JsonValue] | None, str], list[dict[str, JsonValue]]
        ] = lambda *_: [],
        committed_hypothesis_refs: Callable[[], list[str]] = list,
        decision_input: Callable[[ContextPack], JsonValue] = lambda _: None,
        record_correction: Callable[[dict[str, JsonValue]], None] = lambda _: None,
    ) -> DiagnosisStop:
        previous: DiagnosisProposal | None = None
        feedback: VerificationReport | str | None = None
        admission_feedback: JsonValue | None = None
        correction: dict[str, JsonValue] | None = None
        repeat_counts: Counter[frozenset[str]] = Counter()
        consecutive_rejections = 0
        remaining_calls = getattr(self._model, "remaining_calls", lambda: None)
        remaining_seconds = getattr(self._model, "remaining_seconds", lambda: None)

        def reject(
            revision: int, details: tuple[dict[str, JsonValue], ...], reason: str,
            stop_code: str | None, *, action_kind: str | None = None,
        ) -> DiagnosisStop | None:
            nonlocal consecutive_rejections, correction, admission_feedback
            consecutive_rejections += 1
            signature = frozenset(
                dumps([action_kind, *(item.get(key) for key in (
                    "stage", "error_type", "field_path", "constraint",
                    "hypothesis_ref", "value", "message",
                ))], sort_keys=True)
                for item in details
            )
            prior_repeats = repeat_counts[signature]
            repeat_counts[signature] += 1
            # Recoverable HOST_ADMISSION action rejections (except ABSTAIN, which has no
            # pivot target) allow a 2nd attempt / explicit action-switch warning before aborting.
            max_repeats = (
                2
                if action_kind is not None
                and action_kind != "ABSTAIN"
                and all(item.get("stage") == "HOST_ADMISSION" for item in details)
                else 1
            )
            repeated = prior_repeats >= max_repeats
            remaining = remaining_calls()
            retryable = (
                not repeated and consecutive_rejections < MAX_CONSECUTIVE_REJECTIONS
                and stop_code is None and remaining != 0
            )
            action_blocked = retryable and max_repeats > 1 and prior_repeats >= 1
            correction = {
                "diagnosis_revision": revision,
                "consecutive_rejections": consecutive_rejections,
                "repeated": repeated,
                "retryable": retryable,
                "remaining_corrections": max(
                    0, MAX_CONSECUTIVE_REJECTIONS - consecutive_rejections,
                ) if retryable else 0,
                "remaining_llm_calls": remaining,
                "detail": list(details),
            }
            if action_blocked and action_kind is not None:
                outcome_label = (
                    "CONCLUDE_BLOCKED_ON_CURRENT_STATE"
                    if action_kind == "CONCLUDE"
                    else "ACTION_BLOCKED_ON_CURRENT_STATE"
                )
                correction["action_outcome"] = outcome_label
                correction["blocked_action"] = action_kind
                if isinstance(admission_feedback, dict):
                    code = str(admission_feedback.get("code", "REJECTED"))
                    admission_feedback = {
                        **admission_feedback,
                        "action_outcome": outcome_label,
                        "blocked_action": action_kind,
                        "next_step_guidance": (
                            f"{action_kind} failed repeatedly ({code}) on the current unchanged state. "
                            "Switch to another legal action (VERIFY_FORMAL, VERIFY_OPEN, "
                            "INSPECT_EVIDENCE, READ_NETWORK, DELEGATE_SCOPING) or choose ABSTAIN."
                        ),
                    }
            record_correction(correction)
            if retryable:
                return None
            if repeated or consecutive_rejections >= MAX_CONSECUTIVE_REJECTIONS:
                return DiagnosisStop("DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason)
            if remaining == 0:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", reason)
            return DiagnosisStop(stop_code or "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason)

        for revision in range(self._max_turns):
            pack = context_pack()
            visible_findings = {item.finding.finding_id for item in pack.finding_summary}
            unavailable = (
                {
                    hypothesis.ref: sorted(set(hypothesis.finding_refs) - visible_findings)
                    for hypothesis in previous.hypotheses
                    if set(hypothesis.finding_refs) - visible_findings
                }
                if previous
                else {}
            )
            stop_code = required_stop()
            if stop_code is None and revision == self._max_turns - 1:
                stop_code = "SUPERVISOR_TURN_LIMIT"
            remaining = remaining_calls()
            if remaining == 0:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            seconds = remaining_seconds()
            if seconds == 0:
                return DiagnosisStop("LLM_CASE_DEADLINE", "Diagnosis deadline reached.")
            if remaining == 1 and stop_code is None:
                stop_code = "LLM_LAST_CALL"
            evidence_feedback = evidence_input()
            if evidence_feedback is not None:
                pack = pack.model_copy(update={"evidence_access_feedback": evidence_feedback})
            try:
                carried = carry_evidence(evidence_feedback, f"diagnosis:{revision}")
                turn = await self._model.propose(
                    "diagnosis.general",
                    self._instructions,
                    {
                        "decision_input": decision_input(pack),
                        **({"previously_delivered_windows": carried} if carried else {}),
                        "remaining_llm_calls": remaining,
                        "remaining_case_seconds": seconds,
                        "remaining_supervisor_turns": self._max_turns - revision,
                        "context_pack": pack.model_dump(
                            mode="json", exclude_defaults=True,
                            exclude={
                                "epistemic_state": {
                                    "critical_unknowns": {"__all__": {"questions", "resolutions"}},
                                    "hypotheses": {"__all__": {"audits", "revisions"}},
                                },
                            },
                        ),
                        "diagnosis_revision": revision,
                        "final_turn": stop_code is not None,
                        "required_stop": stop_code,
                        "evaluation_context_ref": f"eval:{pack.case_id}",
                        "verification_operations": sorted(
                            item.operation
                            for item in pack.available_capabilities
                            if item.operation in verification_operations
                        ),
                        "previous_turn": previous.model_dump(
                            mode="json", exclude_unset=True,
                            exclude={"critical_unknowns", "question_dispositions", "hypotheses"},
                        ) if previous else None,
                        "unavailable_hypothesis_findings": unavailable,
                        "feedback": feedback,
                        "admission_feedback": admission_feedback,
                        "admission_correction": correction,
                        "committed_hypothesis_refs": committed_hypothesis_refs(),
                    },
                    DiagnosisProposal,
                )
            except BudgetExceeded:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            except ModelCallFailed as exc:
                if str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                    admission_feedback = f"Repair the previous proposal. {exc}"
                    details = exc.detail or ({
                        "stage": "MODEL_SCHEMA_VALIDATION", "error_type": "INVALID_MODEL_OUTPUT",
                        "field_path": "$", "constraint": "output_schema",
                        "message": "Follow the output schema.", "retryable": True,
                    },)
                    if stop := reject(revision, details, str(exc), stop_code):
                        return stop
                    continue
                if str(exc) == "LLM_CASE_DEADLINE":
                    return DiagnosisStop("LLM_CASE_DEADLINE", "Diagnosis deadline reached.")
                return DiagnosisStop("SUPERVISOR_MODEL_FAILED", str(exc))
            evidence_delivered(evidence_feedback, f"diagnosis:{revision}")
            admission_feedback = review_turn(turn, revision, stop_code)
            if admission_feedback is not None:
                issue = admission_feedback if isinstance(admission_feedback, dict) else {}
                reason = str(issue.get("reason", admission_feedback))
                code = str(issue.get("code", reason.partition(":")[0]))
                detail: dict[str, JsonValue] = {
                    "stage": "HOST_ADMISSION", "error_type": code,
                    "field_path": issue.get("field_path", "$"),
                    "constraint": issue.get("constraint", issue.get("constraints", code)),
                    "message": reason[:240], "retryable": True,
                    "hypothesis_ref": issue.get(
                        "hypothesis_ref", issue.get("rejected_hypothesis_refs"),
                    ),
                    "value": issue.get("value", issue.get("rejected_fault_targets")),
                }
                if stop := reject(revision, (detail,), reason, stop_code, action_kind=turn.action.kind):
                    return stop
                continue
            if consecutive_rejections:
                record_correction({
                    "diagnosis_revision": revision, "consecutive_rejections": 0,
                    "accepted": True,
                })
                correction = None
                consecutive_rejections = 0
                repeat_counts.clear()
            previous = turn
            action = turn.action
            if isinstance(action, ConcludeAction):
                return DiagnosisStop("CONCLUDE", "Host accepted the diagnosis.",
                                     DiagnosisDecision.CONCLUDE)
            if isinstance(action, (VerifyOpenAction, VerifyFormalAction)):
                feedback = await verify_hypothesis(action.to_verification_call())
            elif isinstance(action, ReviseScopeAction):
                feedback = await revise_scope(action)
            elif isinstance(action, ReadNetworkDiagnosisAction):
                if read_network is None:
                    raise RuntimeError("Diagnosis read dispatcher is unavailable")
                await read_network(action.request)
                feedback = None
            elif isinstance(action, ReadCliDiagnosisAction):
                if read_cli is None:
                    raise RuntimeError("Diagnosis CLI read dispatcher is unavailable")
                await read_cli(action.request)
                feedback = None
            elif isinstance(action, LoadSkillDiagnosisAction):
                if load_skill is None:
                    raise RuntimeError("Skill loader dispatcher is unavailable")
                load_skill(action.request)
                feedback = None
            elif isinstance(action, InspectEvidenceDiagnosisAction):
                if inspect_evidence is None:
                    raise RuntimeError("Evidence access dispatcher is unavailable")
                inspect_evidence(action.request)
                feedback = None
            elif isinstance(action, DelegateScopingAction):
                if delegate_scoping is None:
                    raise RuntimeError("Scoping dispatcher is unavailable")
                await delegate_scoping(action.goal)
                feedback = None
            elif isinstance(action, AbstainAction):
                unavailable = isinstance(feedback, VerificationReport) and (
                    feedback.stop_reason == "UNSUPPORTED"
                )
                return DiagnosisStop(
                    stop_code or ("CAPABILITY_UNAVAILABLE" if unavailable else "ABSTAIN"),
                    action.reason,
                )
        return DiagnosisStop("SUPERVISOR_TURN_LIMIT", "Supervisor turn limit reached.")
