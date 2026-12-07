"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from json import dumps, loads
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator
from pydantic_core import PydanticCustomError, to_json

from anthill.case.orchestration.report_admission import report_matches_delivery, report_wire
from anthill.case.orchestration.explanation_graph import decisive_finding_ids
from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.contracts.context_pack import ContextPack, EpochMatch, HypothesisBasis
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
from anthill.contracts.evidence_access import EvidenceAction, EvidenceQuote
from anthill.contracts.goals import (
    CausalScope,
    EvidenceAssessment,
    ProposalText,
    ScopingProposal,
    VerificationCliRead,
    VerificationGoalProposal,
    VerificationPurpose,
    VerificationReport,
)
from anthill.contracts.scopes import (
    CandidateDomainProposal,
    InvestigationTarget,
    ScopeExpansionRequest,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import compact_model_context
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import ModelDelivery, StructuredModel, invoke_with_delivery
from anthill.diagnosis.hypothesis_verification.planner import (
    _compact_assessment_records,
)
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS

TERMINAL_TOOL_GUIDANCE = (
    "Call one exposed terminal tool. Use abstain when the available assessments "
    "and configuration grounding cannot support a conclusion."
)


def _expose_native_actions(
    current: dict,
    delivery: ModelDelivery,
    tools: list[dict],
    *,
    replanning: bool,
    settle_delivery: bool,
) -> None:
    """Publish one action menu for initial dispatch, retry and final preparation."""
    from anthill.diagnosis.general_diagnosis.native_tools import diagnosis_native_tools

    tools[:] = diagnosis_native_tools(current)
    current["available_tools"] = [tool["function"]["name"] for tool in tools]
    terminal = current["final_turn"]
    current["execution_phase"] = "TERMINAL_ONLY" if terminal else "INVESTIGATION"
    if terminal:
        delivery.allow_pool_batch = False
        current.pop("call_combinations", None)
        current.pop("formal_verification_operations", None)
        decision = current["decision_input"]
        decision.pop("action_availability", None)
        decision.pop("stalled_investigations", None)
        progress = decision.get("investigation_progress", {})
        progress.pop("conditional_paths", None)
        progress.pop("guidance", None)
        for key in (
            "available_capabilities", "capability_transparency", "skill_catalog",
            "evidence_access_options", "authorized_investigation",
        ):
            current["context_pack"].pop(key, None)
        current["required_next_action"] = TERMINAL_TOOL_GUIDANCE
        return
    current["call_combinations"] = (
        "Use one action. Up to four independent Pool queries may share a "
        "response, optionally with one reasoning update. A reasoning update "
        "may instead accompany one terminal decision. Physical reads, skills, "
        "verification and delegation must each be proposed alone."
        if delivery.allow_pool_batch else "Use one tool call per response."
    )
    if replanning:
        current["required_next_action"] = (
            "The previous rounds made no observable progress. Choose a different "
            "applicable path from decision_input or finish with abstain."
        )
    if settle_delivery:
        current["required_next_action"] = (
            "The prior action is awaiting confirmed delivery. Continue if this "
            "request supplies new material. Otherwise use a terminal tool."
        )


def _compact_verification_feedback(
    feedback: object, applicable: Collection[str] | None = None,
    directional: Collection[str] = (),
) -> object:
    if not isinstance(feedback, VerificationReport):
        return feedback
    if feedback.report_ref is not None:
        return report_wire(feedback)
    result = feedback.model_dump(mode="json", exclude_defaults=True, include={
        "goal_id", "assignment_ref", "goal_question", "status", "stop_reason",
        "closing_reason", "interaction_error",
        "unresolved_conditions", "limitations", "current_finding_refs", "evidence_reason_codes",
        "decision_impact", "agent_reported", "cognition_refs", "goal_analysis",
        "unresolved_unknown_refs", "reused_goal_ref", "reason_codes",
    })
    result["execution_outcome"] = feedback.execution_outcome
    for issue in feedback.reference_issues:
        if issue.code == "STALE_VERIFICATION_HYPOTHESIS":
            result["reference_issue"] = {"field_path": issue.field, "code": issue.code,
                                         "next_step": issue.reference_source}
    current = set(feedback.current_assessment_refs)
    if applicable is not None:
        current.intersection_update(applicable)
    if feedback.agent_reported:
        current.intersection_update(feedback.reported_assessment_refs)
    records = [
        row.model_dump(mode="json", exclude_defaults=True)
        for row in feedback.accepted_assessments if row.assessment_id in current
    ]
    if records:
        result["accepted_assessments"] = _compact_assessment_records(records)
        for row in result["accepted_assessments"]:
            proposal = row["proposal"]
            if isinstance(argument := row.get("argument"), dict):
                row["argument"] = {
                    key: value for key, value in argument.items()
                    if key in {"subject_ref", "coverage", "mechanism_revision"}
                }
            sources = {}
            for field in ("span_refs", "evidence_refs", "finding_refs", "interpretation_refs", "knowledge_refs"):
                if refs := proposal.pop(field, None):
                    sources[field] = refs
            if refs := row.pop("grounding_span_refs", None):
                sources["grounding_span_refs"] = refs
            if sources:
                row["provenance_only"] = sources
        result["current_assessment_refs"] = [row["assessment_id"] for row in records]
        result["directional_assessment_refs"] = sorted(set(result["current_assessment_refs"]) & set(directional))
        result["citation_guidance"] = (
            "Use directional_assessment_refs for submit_reasoning_update supports or conflicts. "
            "Other current assessments can describe unresolved conditions or serve as neutral basis. "
            "Direct material and configuration anchors require your own authorized delivery."
        )
    if judgment := feedback.agent_assessment:
        view = judgment.model_dump(mode="json", exclude_defaults=True, include={
            "statement", "scope", "causal_scope", "status", "basis_assessment_refs",
            "explanation", "limitations", "reason_codes",
        })
        if not set(judgment.basis_assessment_refs) <= current:
            view.update(status=None, basis_assessment_refs=[])
            view.pop("explanation", None)
        result["agent_assessment"] = view
    return result


def _compact_diagnosis_view(pack_view: dict, decision_view: object = None) -> dict:
    compact_model_context(pack_view)
    if isinstance(rows := pack_view.get("evidence_summary"), list):
        pack_view["evidence_summary"] = [row for row in rows if (
            (row.get("fact") or {}).get("kind") not in ROUTE_PROJECTION_KINDS
        )]
    state = pack_view.get("epistemic_state")
    if isinstance(state, dict) and isinstance(hypotheses := state.get("hypotheses"), list):
        proposal_names = {"unresolved_preconditions": "unknowns", "alternative_to": "rivals"}
        state["hypotheses"] = [
            {proposal_names.get(key, key): value for key, value in item.items() if key != "assessment"}
            for item in hypotheses
        ]
        if isinstance(decision_view, dict) and isinstance(candidates := decision_view.get("hypotheses"), list):
            candidate_refs = [
                item["ref"] for item in candidates if isinstance(item, dict) and "ref" in item
            ]
            if set(candidate_refs) == {row.get("ref") for row in state["hypotheses"]}:
                decision_view.pop("hypotheses")
            else:
                decision_view["hypotheses"] = [{"ref": ref} for ref in candidate_refs]
    if isinstance(state, dict):
        unknowns = state.get("critical_unknowns")
        if isinstance(unknowns, list):
            necessary = {
                ref for hypothesis in state.get("hypotheses", ()) for ref in hypothesis.get("necessary_unknown_refs", ())
            }
            pending = {
                row["question_ref"] for row in (decision_view or {}).get("investigation_focus", {}).get(
                    "pending_question_results", ()
                )
            } if isinstance(decision_view, dict) else set()
            state["critical_unknowns"] = [
                {key: value for key, value in item.items() if key in {
                    "ref", "question", "disposition", "answer", "answer_basis_refs",
                    "supersedes_ref", "superseded_by",
                }} if isinstance(item, dict) and item.get("disposition") == "ANSWERED"
                else {key: value for key, value in item.items() if key != "question_id"}
                if isinstance(item, dict) else item
                for item in unknowns
                if not isinstance(item, dict) or item.get("disposition") != "DROPPED"
                or item.get("ref") in necessary | pending
            ]
    questions = state.get("critical_unknowns", ()) if isinstance(state, dict) else ()
    results = [pack_view.get("question_result"), *(row.get("latest_investigation")
               for row in questions if isinstance(row, dict))]
    for result in results:
        if isinstance(result, dict) and isinstance(link := result.get("link"), dict):
            link.pop("question_id", None)
    return _compact_config_evidence(pack_view)


def _compact_reasoning_graph(pack_view: dict, report: object) -> None:
    """Keep the reasoning and citations while avoiding duplicate REPORT and graph payloads."""
    graph = pack_view.get("reasoning_graph")
    if not isinstance(graph, dict):
        return
    reported = set(report.get("current_assessment_refs", ())) if isinstance(report, dict) else set()
    for node in graph.get("nodes", ()):
        if node["kind"] != "assessment_record":
            continue
        payload = node["payload"]
        if node["id"] in reported:
            payload.pop("proposal", None)
        elif isinstance(proposal := payload.get("proposal"), dict):
            payload["proposal"] = {
                field: value for field, value in proposal.items() if value is not None and value != []
            }
    graph["edges"] = [
        {
            field: value for field, value in edge.items()
            if field not in {"source_kind", "target_kind", "producer_ref", "produced_at_revision"}
            and value is not None and value != []
        }
        for edge in graph.get("edges", ())
    ]


def _compact_config_evidence(pack_view: dict) -> dict:
    """Compact only the model view; each group can reconstruct its original rows."""
    rows = pack_view.get("evidence_summary")
    if not isinstance(rows, list):
        return pack_view
    by_source: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if (isinstance(row, dict) and row.get("origin") == "EXPLICIT_CONFIG"
                and isinstance(row.get("observation_id"), str)
                and row["observation_id"] and isinstance(row.get("fact"), dict)):
            by_source.setdefault(row["observation_id"], []).append(index)

    replacements: dict[int, dict] = {}
    removed: set[int] = set()
    for indices in by_source.values():
        if len(indices) < 2:
            continue
        members = [rows[index] for index in indices]
        first = members[0]
        common = {
            key: value for key, value in first.items()
            if key not in {"evidence_id", "coverage", "fact"}
            and all(key in row and dumps(row[key], sort_keys=True) == dumps(value, sort_keys=True)
                    for row in members[1:])
        }
        common_fact = {
            key: value for key, value in first["fact"].items()
            if all(key in row["fact"] and dumps(row["fact"][key], sort_keys=True)
                   == dumps(value, sort_keys=True) for row in members[1:])
        }
        if common_fact:
            common["fact"] = common_fact
        entries = []
        for row in members:
            entry = {
                key: value for key, value in row.items() if key not in common and key != "fact"
            }
            fact = {key: value for key, value in row["fact"].items() if key not in common_fact}
            if fact or not common_fact:
                entry["fact"] = fact
            entries.append(entry)
        group = {"group_type": "shared_config_evidence", "common": common, "evidence": entries}
        if len(dumps(group, ensure_ascii=False)) >= len(dumps(members, ensure_ascii=False)):
            continue
        replacements[indices[0]] = group
        removed.update(indices[1:])
    if not replacements:
        return pack_view
    compacted = {**pack_view,
        "evidence_summary_format": (
            "For shared_config_evidence, each evidence entry is a separate citable record. "
            "Combine common fields with the entry; merge common.fact with entry.fact. "
            "Entries share one observation, not independent observations."
        ),
        "evidence_summary": [
            replacements.get(index, row) for index, row in enumerate(rows) if index not in removed
        ],
    }
    return compacted if len(dumps(compacted, ensure_ascii=False)) < len(
        dumps(pack_view, ensure_ascii=False)
    ) else pack_view


class Hypothesis(StrictModel):
    """Host state for an accepted hypothesis revision."""
    supports: tuple[HypothesisBasis, ...] = ()
    conflicts: tuple[HypothesisBasis, ...] = ()
    ref: ProposalText = Field(max_length=64)
    mechanism: ProposalText | None = Field(default=None, max_length=600)
    rationale: ProposalText | None = Field(default=None, max_length=800)
    investigation_priority: Literal["PRIMARY", "COMPETING", "DEPRIORITIZED", "STOPPED"] | None = None
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    knowledge_refs: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    interpretation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=24)
    interpretation_revisions: tuple[tuple[str, int], ...] = ()
    bind_interpretation_refs: tuple[str, ...] = ()
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    fault_targets: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=10,
        description=(
            "Structured attribution targets: the devices this hypothesis names as the "
            "candidate root cause. Distinct from evidence sources and from "
            "the mechanism prose. Only devices in this field are subject to the "
            "excluded-fault-target admission check; an excluded device may still appear as "
            "an evidence source, propagation node, or dependency in evidence references or prose."
        ),
    )
    explanation_status: Literal["ADEQUATE", "INCOMPLETE", "INSUFFICIENT", "CONTRADICTED"] | None = (
        None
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


    assessment: Literal["PROPOSED", "RETAINED", "WEAKENED", "STRENGTHENED", "SUPPORTED"] | None = None
    evidence_assessment: EvidenceAssessment | None = None


class HypothesisUpdate(StrictModel):
    ref: ProposalText = Field(
        max_length=64,
        description="Use a committed hypothesis ref to revise it, or a new ref with mechanism and rationale to create it.",
    )
    evidence_assessment: EvidenceAssessment | None = Field(
        default=None,
        description=(
            "Omit to keep the current applicable assessment, or leave a new hypothesis unassessed. "
            "Null clears the assessment. UNDETERMINED records an evaluation with no directional result. "
            "SUPPORTED, REFUTED and PROVISIONAL require applicable evidence. Changing the mechanism "
            "or fault targets detaches the previous assessment and its basis."
        ),
    )
    mechanism: ProposalText | None = Field(default=None, max_length=600)
    rationale: ProposalText | None = Field(
        default=None, max_length=800,
        description="Required for a new hypothesis; omit to retain the rationale of an existing hypothesis. Null is invalid.",
    )
    investigation_priority: Literal["PRIMARY", "COMPETING", "DEPRIORITIZED", "STOPPED"] | None = None
    fault_targets: tuple[ProposalText, ...] = Field(default=(), max_length=10)
    supports: tuple[HypothesisBasis, ...] = Field(default=(), max_length=8)
    conflicts: tuple[HypothesisBasis, ...] = Field(default=(), max_length=8)
    unknowns: tuple[ProposalText, ...] = Field(
        default=(), max_length=8,
        description="Unresolved conditions for this hypothesis. Omit to retain the current list. An empty list clears it.",
    )
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    necessary_question_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    rivals: tuple[ProposalText, ...] = Field(
        default=(), max_length=4,
        description="Refs of competing hypotheses. Omit to retain the current list. An empty list clears it.",
    )

    @model_validator(mode="after")
    def unique_fault_targets(self) -> Self:
        if len(set(self.fault_targets)) != len(self.fault_targets):
            raise PydanticCustomError(
                "diagnosis_unique_fault_targets", "fault_targets must be unique",
                {"field": "fault_targets"},
            )
        return self


class HypothesisAdmissionIssue(StrictModel):
    """L4 structured rejection feedback for hypothesis admission."""

    code: Literal[
        "EXCLUDED_FAULT_TARGET",
        "DENIED_READ_TARGET",
        "DENIED_OPERATION",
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
    supersedes_ref: ProposalText | None = Field(
        default=None, max_length=64,
        description="Optional existing question ref replaced by this new, distinct ref. Question semantics and associated hypotheses or targets are immutable under an existing ref.",
    )


class QuestionDisposition(StrictModel):
    question_ref: ProposalText | None = Field(
        default=None, max_length=64,
        description="Existing question ref or a question declared in this turn. If omitted, the delivered active result's question is used; without one, a sole newly declared question can be inferred for OPEN or ANSWERED.",
    )
    outcome: Literal["ANSWERED", "OPEN", "NOT_APPLICABLE", "NO_CHANGE", "DROPPED"] = Field(
        description="ANSWERED requires an answer and current delivered basis; a failed or rejected active result cannot support it. OPEN retains a gap; DROPPED closes an unneeded question. NO_CHANGE and NOT_APPLICABLE require a delivered result and do not change the question disposition.",
    )
    reason: ProposalText = Field(max_length=600)
    answer: ProposalText | None = Field(default=None, max_length=600)
    basis_refs: tuple[ProposalText | EvidenceQuote, ...] = Field(
        default=(), max_length=8,
        description=(
            "Cite a normalized fact, retained span, exact raw source and quote, current finding, "
            "or applicable direct report basis."
        ),
    )

    @model_validator(mode="after")
    def answered_has_basis(self) -> Self:
        if self.outcome == "ANSWERED" and (not self.answer or not self.basis_refs):
            raise PydanticCustomError(
                "diagnosis_answered_requires_basis",
                "outcome=ANSWERED requires both non-empty answer and non-empty basis_refs.",
                {"field": "basis_refs"},
            )
        return self


class RecordReasoningAction(StrictModel):
    """Journal marker for a cognition-only turn."""

    kind: Literal["SUBMIT_REASONING_UPDATE"] = "SUBMIT_REASONING_UPDATE"


class InterpretationUpdate(StrictModel):
    ref: ProposalText = Field(max_length=64)
    statement: ProposalText = Field(max_length=1200)
    basis_refs: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)
    hypothesis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    relation_to_hypothesis: Literal["INDICATES", "COUNTERINDICATES"] | None = None
    target_objects: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    knowledge_refs: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    unresolved_preconditions: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    supersedes_ref: ProposalText | None = Field(default=None, max_length=64)


class SubmitReasoningUpdate(StrictModel):
    """Commit new or revised reasoning together. Use local:<name> for new entities and committed refs for edits."""

    interpretations: tuple[InterpretationUpdate, ...] = Field(default=(), max_length=8)
    hypotheses: tuple[HypothesisUpdate, ...] = Field(default=(), max_length=4)
    questions: tuple[CriticalUnknown, ...] = Field(default=(), max_length=6)
    question_updates: tuple[QuestionDisposition, ...] = Field(default=(), max_length=6)

    @model_validator(mode="after")
    def check_delta(self) -> Self:
        collections = (self.interpretations, self.hypotheses, self.questions)
        if not any((*collections, self.question_updates)):
            raise PydanticCustomError("empty_reasoning_update", "Supply a non-empty reasoning update.")
        refs = [row.ref for rows in collections for row in rows]
        if len(refs) != len(set(refs)):
            raise PydanticCustomError("diagnosis_duplicate_ref", "Declare each ref at most once.")
        return self


class ReadNetworkDiagnosisAction(StrictModel):
    kind: Literal["READ_NETWORK"] = "READ_NETWORK"
    request: DiagnosisReadProposal


class ReadCliDiagnosisAction(StrictModel):
    kind: Literal["READ_CLI"] = "READ_CLI"
    request: CliReadProposal


class InspectEvidenceDiagnosisAction(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"] = "INSPECT_EVIDENCE"
    request: EvidenceAction


class LoadSkillDiagnosisAction(StrictModel):
    kind: Literal["LOAD_SKILL"] = "LOAD_SKILL"
    request: SkillLoadProposal


class DelegateScopingAction(StrictModel):
    """Delegate unresolved structural knowledge needed for a diagnostic decision to Scoping."""

    kind: Literal["DELEGATE_SCOPING"] = "DELEGATE_SCOPING"
    goal: ScopingProposal
    question_ref: ProposalText | None = Field(
        default=None, max_length=64,
        description="Optional live persistent question ref from this case or declared in this turn. The delegation objective is separate.",
    )


class VerificationPremise(StrictModel):
    mode: Literal["premise"]
    question: ProposalText
    related_hypotheses: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    purpose: VerificationPurpose = VerificationPurpose.DISCOVER_DEPENDENCY
    causal_scope: CausalScope | None = None


class FullMechanism(StrictModel):
    mode: Literal["full_mechanism"]
    hypothesis: ProposalText
    investigation_focus: ProposalText | None = Field(default=None, max_length=600)


class _VerificationRequest(StrictModel):
    goal: Annotated[VerificationPremise | FullMechanism, Field(discriminator="mode")]
    targets: tuple[InvestigationTarget, ...] = Field(min_length=1, max_length=4)
    question_ref: ProposalText | None = Field(default=None, max_length=64)
    parent_goal_ref: ProposalText | None = Field(default=None, max_length=64)
    conclusion_scope: ProposalText | None = None


class VerifyOpenAction(_VerificationRequest):
    """Delegate a premise or a single committed mechanism for independent in-depth investigation."""

    kind: Literal["VERIFY_OPEN"] = "VERIFY_OPEN"
    expected_decision_impact: ProposalText = Field(
        default="Determine how this result affects the current diagnosis.", max_length=600,
    )
    evidence_refs: tuple[ProposalText, ...] | None = Field(default=None, max_length=12)
    cli_reads: tuple[VerificationCliRead, ...] = Field(default=(), max_length=4)
    object_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class VerifyFormalAction(_VerificationRequest):
    """Delegate a premise or mechanism requiring an authorized deterministic operation."""

    kind: Literal["VERIFY_FORMAL"] = "VERIFY_FORMAL"
    requested_operation: ProposalText = Field(max_length=80)


class ReviseScopeAction(StrictModel):
    kind: Literal["REVISE_SCOPE"] = "REVISE_SCOPE"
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
        base_revision: int,
    ) -> ScopeExpansionRequest:
        return ScopeExpansionRequest(
            request_id=request_id,
            goal_id=goal_id,
            case_id=case_id,
            current_scope_ref=current_scope_ref,
            base_revision=base_revision,
            proposed_targets=self.proposed_targets,
            candidate_domains=self.candidate_domains,
            rationale=self.rationale,
            supporting_evidence_refs=self.supporting_evidence_refs,
        )


class ConcludeAction(StrictModel):
    """Submit a formal grounded RCA conclusion for Host C1-C5 admission."""

    kind: Literal["CONCLUDE"] = "CONCLUDE"
    selected_hypotheses: tuple[ProposalText, ...] = Field(
        min_length=1,
        description="Refs of selected hypotheses, including existing hypotheses from prior turns; do not resubmit unchanged hypotheses solely to conclude.",
    )
    anchors: tuple[FaultAnchor, ...] = Field(min_length=1)
    report_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    causal_adequacy: DecisionBasis
    explained_symptoms: tuple[ProposalText, ...] = Field(min_length=1)
    alternatives: tuple[AlternativeJudgment, ...] = ()
    contradictions: tuple[ContradictionJudgment, ...] = ()

    def to_decision_proposal(
        self, *, case_revision: int, scope_revision: int, evidence_version: str,
    ) -> DiagnosisDecisionProposal:
        return DiagnosisDecisionProposal(
            decision=DiagnosisDecision.CONCLUDE,
            case_revision=case_revision,
            scope_revision=scope_revision,
            evidence_version=evidence_version,
            selected_hypotheses=self.selected_hypotheses,
            report_refs=self.report_refs,
            anchors=self.anchors,
            causal_adequacy=self.causal_adequacy,
            explained_symptoms=self.explained_symptoms,
            alternatives=self.alternatives,
            contradictions=self.contradictions,
        )


class AbstainAction(StrictModel):
    """Stop diagnosis with an explicit grounded limitation and optional follow-up."""

    kind: Literal["ABSTAIN"] = "ABSTAIN"
    reason: ProposalText = Field(description="Summarize the unresolved limitation and why it blocks a grounded conclusion.")
    blocking_unknown_refs: tuple[ProposalText, ...] = ()
    follow_up: ProposalText | None = None


DiagnosisAction = Annotated[
    ReadNetworkDiagnosisAction
    | RecordReasoningAction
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
    "SUBMIT_REASONING_UPDATE": NextAction.SUBMIT_REASONING_UPDATE,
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
        return self


class DiagnosisTurn(_DiagnosisTurnBase):
    """Host-resolved diagnosis turn after binding hypothesis updates."""

    hypotheses: tuple[Hypothesis, ...] = Field(default=(), max_length=4)
    decision_proposal: DiagnosisDecisionProposal | None = None
    verification_goal: VerificationGoalProposal | None = None


class DiagnosisProposal(_DiagnosisTurnBase):
    """Structured proposals used by the Host and deterministic model fixtures."""

    hypotheses: tuple[HypothesisUpdate, ...] = Field(default=(), max_length=4)


VerifyHypothesis = Callable[[VerifyOpenAction | VerifyFormalAction], Awaitable[VerificationReport]]
ReviewScope = Callable[[ScopeExpansionRequest], Awaitable[str]]
ReviewTurn = Callable[[DiagnosisAction | DiagnosisProposal, int, str | None], JsonValue | None]


@dataclass(frozen=True, slots=True)
class DiagnosisStop:
    code: str
    reason: str
    decision: DiagnosisDecision = DiagnosisDecision.ABSTAIN
    failure_stage: str | None = None
    interaction_error: str | None = None


def hypothesis_basis_sets(
    context: ContextPack, delivered_findings: Collection[str] | None,
    evidence_refs: Collection[str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    visible_findings = set(decisive_finding_ids(context.finding_summary))
    available_findings = {
        ref for ref in visible_findings
        if delivered_findings is None or ref in delivered_findings
    }
    visible_evidence = set(evidence_refs) if evidence_refs is not None else {
        row.evidence_id for row in context.evidence_summary
        if row.active and row.epoch_match is not EpochMatch.MISMATCH
        and (delivered_findings is None or row.evidence_id in delivered_findings)
    }
    return visible_findings, available_findings, visible_evidence


def invalid_hypothesis_basis(
    refs: Collection[str], visible_findings: set[str],
    available_findings: set[str], visible_evidence: set[str],
) -> set[str]:
    refs = set(refs)
    return ((refs - available_findings - visible_evidence)
            | (refs & (visible_findings - available_findings))
            | (refs & available_findings & visible_evidence))


def unavailable_hypothesis_basis(
    proposal: DiagnosisProposal, context: ContextPack,
    delivered_findings: Collection[str] | None,
    evidence_refs: Collection[str] | None = None,
) -> dict[str, list[str]]:
    if not proposal.hypotheses:
        return {}
    sets = hypothesis_basis_sets(context, delivered_findings, evidence_refs)
    result = {}
    for hypothesis in proposal.hypotheses:
        refs = {ref for item in (*hypothesis.supports, *hypothesis.conflicts)
                for ref in item.basis_ids}
        invalid = invalid_hypothesis_basis(refs, *sets) - {
            row.span_id for row in getattr(context, "retained_spans", ())
            if delivered_findings is None or row.span_id in delivered_findings
        }
        if invalid:
            result[hypothesis.ref] = sorted(invalid)
    return result


MAX_CONSECUTIVE_REJECTIONS = 6


class GeneralDiagnosisAgent:
    def __init__(
        self, model: StructuredModel, *, max_turns: int | None = None,
        first_action_batch: bool = True,
        capabilities: CapabilityRegistry | None = None,
    ) -> None:
        self._model = model
        definition = AgentRoleRegistry.from_package().get("diagnosis.general")
        self._instructions = definition.instructions
        self._max_turns = definition.max_turns if max_turns is None else max_turns
        self._first_action_batch = first_action_batch
        self._capabilities = capabilities

    async def run(
        self,
        *,
        context_pack: Callable[[], ContextPack],
        verify_hypothesis: Callable[[object], Awaitable[object]] | None = None,
        verification_operations: frozenset[str] = frozenset(),
        revise_scope: ReviewScope,
        review_turn: ReviewTurn,
        required_stop: Callable[[], str | None],
        try_replan: Callable[[ContextPack], bool] = lambda _: False,
        awaiting_progress_delivery: Callable[[], bool] = lambda: False,
        read_network: Callable[[DiagnosisReadProposal], Awaitable[None]] | None = None,
        read_cli: Callable[[CliReadProposal], Awaitable[None]] | None = None,
        load_skill: Callable[[SkillLoadProposal], None] | None = None,
        inspect_evidence: Callable[[EvidenceAction], None] | None = None,
        delegate_scoping: Callable[[ScopingProposal], Awaitable[None]] | None = None,
        evidence_input: Callable[[], dict[str, JsonValue] | None] = lambda: None,
        evidence_delivered: Callable[[dict, str, tuple[dict, ...]], None] = lambda *_: None,
        evidence_prepare: Callable[[dict, str, Callable[[dict], bool], list[dict]], dict] | None = None,
        evidence_dispatch: Callable[[dict, str, tuple[dict, ...]], None] = lambda *_: None,
        execute_pool_batch: Callable[
            [tuple[tuple[str, str, InspectEvidenceDiagnosisAction], ...], int, str], list[dict]
        ] | None = None,
        review_reasoning: Callable[
            [SubmitReasoningUpdate | ProposeHypotheses | ReviseHypothesis | SubmitClaims,
             int, str | None, tuple[str, str], bool],
            tuple[dict[str, str], JsonValue | None],
        ] | None = None,
        review_native_decision: Callable[
            [ConcludeAction | AbstainAction, int, str | None, tuple[str, str], Mapping[str, str]],
            JsonValue | None,
        ] | None = None,
        review_native_action: Callable[
            [DiagnosisAction, int, str | None, tuple[str, str]], JsonValue | None
        ] | None = None,
        reasoning_receipt: Callable[[], dict[str, JsonValue]] = dict,
        action_receipt: Callable[[DiagnosisAction], dict[str, JsonValue]] = lambda _: {},
        committed_hypothesis_refs: Callable[[], list[str]] = list,
        delivered_hypothesis_findings: Callable[[], Collection[str] | None] = lambda: None,
        current_hypothesis_evidence: Callable[[], Collection[str] | None] = lambda: None,
        decision_input: Callable[[ContextPack], JsonValue] = lambda _: None,
        record_correction: Callable[[dict[str, JsonValue]], None] = lambda _: None,
        record_tool_arguments: Callable[[dict[str, JsonValue]], None] = lambda _: None,
        record_tool_batch: Callable[[dict[str, JsonValue]], None] = lambda _: None,
    ) -> DiagnosisStop:
        previous: DiagnosisProposal | None = None
        native = getattr(self._model, "supports_native_tools", None)
        if native is None:
            native = callable(getattr(self._model, "propose_tools", None))
        native_exchange: list[dict] = []
        feedback: str | None = None
        admission_feedback: JsonValue | None = None
        correction: dict[str, JsonValue] | None = None
        correction_history: list[dict[str, JsonValue]] = []
        repeat_counts: Counter[frozenset[str]] = Counter()
        consecutive_rejections = 0
        closing_after_rejection: str | None = None
        remaining_calls = getattr(self._model, "remaining_calls", lambda: None)
        remaining_seconds = getattr(self._model, "remaining_seconds", lambda: None)
        replanning = False
        settle_delivery = False

        def reject(
            revision: int, details: tuple[dict[str, JsonValue], ...], reason: str,
            stop_code: str | None, *, action_kind: str | None = None,
            candidate_key: str | None = None,
        ) -> DiagnosisStop | None:
            nonlocal consecutive_rejections, correction, admission_feedback, closing_after_rejection
            consecutive_rejections += 1
            signature = frozenset(
                dumps([action_kind, candidate_key, *(item.get(key) for key in (
                    "stage", "error_type", "field_path", "constraint",
                    "hypothesis_ref", "value",
                )), [
                    (entry.get("field_path"), entry.get("invalid_refs"))
                    for entry in (item.get("invalid_fields") or []) if isinstance(entry, dict)
                ]], sort_keys=True)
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
            exhausted = repeated or consecutive_rejections >= MAX_CONSECUTIVE_REJECTIONS
            recovery_call = replanning or settle_delivery
            closing = (
                native and (exhausted or recovery_call) and stop_code is None
                and remaining is not None
                and remaining > 0 and revision + 1 < self._max_turns
            )
            retryable = (
                not recovery_call and not repeated
                and consecutive_rejections < MAX_CONSECUTIVE_REJECTIONS
                and stop_code is None and remaining != 0
                and all(item.get("retryable", True) is not False for item in details)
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
                **({"closing_reason": "NO_PROGRESS" if recovery_call else
                    "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"} if closing else {}),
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
                            f"The submitted {action_kind} failed repeatedly ({code}). "
                            "Change the candidate or obtain the missing support. "
                            "Choose another available action or ABSTAIN if needed."
                        ),
                    }
            correction_history.append(correction)
            del correction_history[:-2]
            record_correction(correction)
            if retryable:
                return None
            if closing:
                closing_after_rejection = str(correction["closing_reason"])
                return None
            if stop_code is not None:
                return DiagnosisStop(
                    "LLM_CALL_BUDGET_EXHAUSTED" if stop_code == "LLM_LAST_CALL" and remaining == 0
                    else stop_code, reason,
                    interaction_error=str(details[0].get("code") or details[0].get("error_type")
                                          or "TERMINAL_ACTION_REJECTED"),
                )
            if exhausted:
                return DiagnosisStop("DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason)
            if remaining == 0:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", reason)
            return DiagnosisStop(stop_code or (
                "DIAGNOSIS_HOST_ADMISSION_FAILED"
                if any(item.get("responsibility") == "HOST" for item in details)
                else "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
            ), reason)

        for revision in range(self._max_turns):
            pack = context_pack()
            unavailable = (
                unavailable_hypothesis_basis(
                    previous, pack, delivered_hypothesis_findings(), current_hypothesis_evidence(),
                )
                if previous else {}
            )
            stop_code = closing_after_rejection or required_stop()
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
            awaiting_material = awaiting_progress_delivery()
            settle_delivery = (
                closing_after_rejection is None and stop_code == "NO_PROGRESS"
                and remaining is not None and remaining >= 2 and revision + 1 < self._max_turns
                and awaiting_material
            )
            replanning = (
                not settle_delivery and closing_after_rejection is None
                and stop_code == "NO_PROGRESS"
                and remaining is not None and remaining >= 2 and revision + 1 < self._max_turns
                and try_replan(pack)
            )
            if replanning or settle_delivery:
                stop_code = None
            invocation = f"diagnosis:{revision}"
            evidence_feedback = evidence_input()
            if evidence_feedback is not None:
                pack = pack.model_copy(update={"evidence_access_feedback": evidence_feedback})
            try:
                payload = {
                        "decision_input": decision_input(pack),
                        "remaining_llm_calls": remaining,
                        "remaining_case_seconds": seconds,
                        "remaining_supervisor_turns": self._max_turns - revision,
                        "context_pack": pack.model_dump(
                            mode="json", exclude_defaults=True,
                            exclude={
                                "epistemic_state": {
                                    "critical_unknowns": {"__all__": {"questions"}},
                                    "hypotheses": {"__all__": {"audits", "revisions"}},
                                },
                            },
                        ),
                        "diagnosis_revision": revision,
                        "final_turn": stop_code is not None,
                        **({"replanning": True} if replanning else {}),
                        "required_stop": stop_code,
                        "unavailable_hypothesis_basis": unavailable,
                        "feedback": feedback,
                        "admission_feedback": admission_feedback,
                        "admission_correction": correction,
                        "admission_correction_history": list(correction_history),
                        "committed_hypothesis_refs": committed_hypothesis_refs(),
                        "formal_verification_operations": sorted(verification_operations),
                    }
                project = getattr(self._model, "project_payload", lambda value: value)
                managed = getattr(self._model, "manages_model_delivery", False)
                tools: list[dict] = []

                def prepare(
                    wire: object, fits: Callable[[object], bool], *,
                    awaiting: bool = awaiting_material, request_pack: ContextPack = pack,
                    request_tools: list[dict] = tools,
                ) -> object:
                    nonlocal stop_code, replanning, settle_delivery
                    assert evidence_prepare is not None
                    if isinstance(wire, list):
                        tool_payloads = {
                            index: loads(message["content"]) for index, message in enumerate(wire)
                            if message["role"] == "tool"
                        }

                        def encode(current: dict) -> list:
                            messages = list(wire)
                            for index, result in tool_payloads.items():
                                messages[index] = {**wire[index], "content": to_json(project(result)).decode()}
                            messages[-1] = {**wire[-1], "content": to_json(project(current)).decode()}
                            return messages

                        current = evidence_prepare(
                            loads(wire[-1]["content"]), delivery.invocation,
                            lambda candidate: fits(encode(candidate)), list(tool_payloads.values()),
                        )
                        if awaiting and not awaiting_progress_delivery() and not stop_code:
                            # The real selection found no deliverable Assignment material.
                            # Apply the original stop/recovery rule before sending any request.
                            settle_delivery = False
                            stop_code = required_stop()
                            if stop_code == "NO_PROGRESS" and try_replan(request_pack):
                                replanning = current["replanning"] = True
                                stop_code = None
                            if stop_code:
                                current.update(final_turn=True, required_stop=stop_code)
                                omitted = current.pop("evidence_working_set", ())
                                current["remaining_after_planned_dispatch"]["MODEL_RAW_BYTES"] += (
                                    sum(len(row["text"].encode()) for row in omitted)
                                )
                            _expose_native_actions(
                                current,
                                delivery,
                                request_tools,
                                replanning=replanning,
                                settle_delivery=settle_delivery,
                            )
                        return encode(current)
                    assert isinstance(wire, dict)
                    return project(evidence_prepare(
                        wire, delivery.invocation, lambda candidate: fits(project(candidate)), [],
                    ))

                def confirm(current: dict, results: tuple[dict, ...], call_id: str) -> None:
                    nonlocal feedback
                    evidence_delivered(current, call_id, results)
                    sent = current.get("feedback")
                    if isinstance(feedback, VerificationReport) and isinstance(sent, dict):
                        if (
                            report_matches_delivery(feedback, sent) if feedback.report_ref
                            else sent.get("goal_id") == feedback.goal_id
                        ):
                            feedback = None

                pool_calls = ()
                reasoning_call = None
                receipts = {}
                calls: list[dict] = []
                selected_index = 0
                delivery = ModelDelivery(
                    "diagnosis.general", invocation, confirm,
                    allow_pool_batch=(
                        self._first_action_batch and execute_pool_batch is not None and stop_code is None
                    ),
                    max_retries=0 if replanning or settle_delivery else None,
                    prepare=prepare if evidence_prepare is not None else None,
                    on_dispatch=lambda current, results, call_id: evidence_dispatch(current, call_id, results),
                )

                def retry(
                    wire: object, attempt: int, dispatch: ModelDelivery = delivery,
                    base: str = invocation, request_tools: list[dict] = tools,
                ) -> object:
                    nonlocal stop_code
                    dispatch.invocation = f"{base}:retry:{attempt}"
                    if not isinstance(wire, list):
                        return wire
                    current = loads(wire[-1]["content"])
                    calls_left = remaining_calls()
                    current["remaining_llm_calls"] = calls_left
                    current["remaining_case_seconds"] = remaining_seconds()
                    availability = (current.get("decision_input") or {}).get(
                        "action_availability", {},
                    )
                    if calls_left is not None and calls_left <= 2 and "VERIFY_OPEN" in availability:
                        availability["VERIFY_OPEN"]["available"] = False
                    if calls_left == 1 and stop_code is None:
                        stop_code = "LLM_LAST_CALL"
                        dispatch.allow_pool_batch = False
                        current.update(
                            final_turn=True, required_stop=stop_code,
                            execution_phase="TERMINAL_ONLY",
                            required_next_action=TERMINAL_TOOL_GUIDANCE,
                        )
                        current.pop("call_combinations", None)
                    # The retried payload carries its investigation guidance from preparation.
                    _expose_native_actions(current, dispatch, request_tools,
                                           replanning=False, settle_delivery=False)
                    return [*wire[:-1], {**wire[-1], "content": to_json(current).decode()}]

                if evidence_prepare is not None:
                    delivery.retry = retry
                if native:
                    from anthill.diagnosis.general_diagnosis.native_tools import (
                        POOL_BATCH_LIMIT,
                        diagnosis_native_actions,
                        independent_pool_query,
                    )
                    payload["context_pack"] = _compact_diagnosis_view(
                        payload["context_pack"], payload["decision_input"],
                    )
                    inputs = payload["decision_input"]
                    applicable = (
                        inputs.pop("current_hva_assessment_ids", None)
                        if isinstance(inputs, dict) else None
                    )
                    directional = inputs.pop("directional_hva_assessment_ids", ()) if isinstance(inputs, dict) else ()
                    critiques = (
                        inputs.pop("verification_goal_critiques", ()) if isinstance(inputs, dict) else ()
                    )
                    payload["feedback"] = _compact_verification_feedback(
                        payload["feedback"], applicable, directional,
                    )
                    if isinstance(report := payload["feedback"], dict) and (
                        matching := [
                            row for row in critiques if row["goal_id"] == report.get("goal_id")
                        ]
                    ):
                        report["goal_critiques"] = matching
                    _compact_reasoning_graph(payload["context_pack"], payload["feedback"])
                    _expose_native_actions(payload, delivery, tools, replanning=replanning,
                                           settle_delivery=settle_delivery)
                    current_message = {"role": "user", "content": to_json(project(payload)).decode()}
                    messages = [*native_exchange, current_message]
                    if not managed and delivery.prepare is not None:
                        messages = delivery.prepare(messages, lambda _: True)
                        delivery.dispatch(messages)
                    message = await invoke_with_delivery(
                        self._model.propose_tools(
                            "diagnosis.general", self._instructions, messages, tools,
                        ),
                        delivery, messages, managed=managed, native=True,
                    )
                    native_exchange = []
                    from anthill.diagnosis.agents.native_tools import (
                        rejected_exchange,
                        skipped_native_calls,
                        tool_calls,
                        tool_failure,
                        tool_result,
                    )
                    calls = tool_calls(message)
                    try:
                        if awaiting_material and not replanning and (
                            delivery_stop := required_stop()
                        ) is not None:
                            if any(
                                call["function"]["name"] not in {"conclude", "abstain"}
                                for call in calls
                            ):
                                raise tool_failure(
                                    delivery_stop, "tool_calls",
                                    "Delivery did not restore the investigation.",
                                )
                            stop_code = delivery_stop
                        actions = diagnosis_native_actions(
                            calls, tools,
                            audit=lambda data, dispatch=delivery: record_tool_arguments({
                                "invocation": dispatch.invocation, **data,
                            }), first_action=self._first_action_batch,
                            case_id=pack.case_id, capabilities=self._capabilities,
                            allow_pool_queries=delivery.allow_pool_batch,
                        )
                    except ModelCallFailed as exc:
                        native_exchange = rejected_exchange("Previous diagnosis action.", message, calls, exc)
                        raise
                    pool = []
                    for index, (call, action) in enumerate(zip(calls, actions, strict=True)):
                        call_id, name = call["id"], call["function"]["name"]
                        if isinstance(action, (SubmitReasoningUpdate, ProposeHypotheses, ReviseHypothesis, SubmitClaims)):
                            reasoning_call = index, call_id, action
                        elif independent_pool_query(action):
                            pool.append((call_id, name, action))
                    if pool and delivery.allow_pool_batch and (
                        len(pool) == len(actions) > 1
                        or reasoning_call is not None and len(pool) + 1 == len(actions)
                    ):
                        pool_calls = tuple(pool[:POOL_BATCH_LIMIT])
                        receipts.update({
                            call_id: {
                                "call_id": call_id, "tool": name, "status": "SKIPPED",
                                "executed": False, "code": "POOL_BATCH_LIMIT",
                            }
                            for call_id, name, _ in pool[POOL_BATCH_LIMIT:]
                        })
                    elif reasoning_call is not None:
                        selected_index = 1 - reasoning_call[0] if len(actions) == 2 else reasoning_call[0]
                        turn = actions[selected_index]
                    else:
                        turn = actions[0]
                        skipped = skipped_native_calls(calls)
                        receipts.update({row["call_id"]: row for row in skipped})
                        if skipped:
                            record_tool_batch({
                                "role": "diagnosis.general", "invocation": delivery.invocation,
                                "selected_call_id": calls[0]["id"], "skipped": skipped,
                            })
                    native_exchange = [
                        {"role": "user", "content": "Previous diagnosis action."}, message,
                        *(tool_result(call["id"], receipts.get(call["id"], {})) for call in calls),
                    ]
                else:
                    if not managed and delivery.prepare is not None:
                        payload = delivery.prepare(payload, lambda _: True)
                        delivery.dispatch([{"role": "user", "content": to_json(payload)}])
                    turn = await invoke_with_delivery(
                        self._model.propose(
                            "diagnosis.general", self._instructions, payload, DiagnosisProposal,
                        ),
                        delivery, project(payload), managed=managed,
                    )
            except BudgetExceeded:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            except ModelCallFailed as exc:
                if str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                    if stop_code is not None and remaining_calls() == 0:
                        record_correction({
                            "diagnosis_revision": revision, "retryable": False,
                            "remaining_llm_calls": 0, "detail": list(exc.detail),
                        })
                        return DiagnosisStop(
                            ("LLM_CALL_BUDGET_EXHAUSTED"
                             if stop_code == "LLM_LAST_CALL" else stop_code),
                            "The terminal response failed admission on the last model call.",
                            interaction_error=exc.code,
                        )
                    admission_feedback = None if native_exchange else f"Correct the previous action. {exc}"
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
                return DiagnosisStop(exc.code, str(exc), failure_stage=exc.stage)
            local_refs = {}
            reasoning_issue = None
            if reasoning_call is not None:
                index, call_id, delta = reasoning_call
                if review_reasoning is None:
                    raise RuntimeError("Reasoning admission is unavailable")
                local_refs, reasoning_issue = review_reasoning(
                    delta, revision, stop_code, (delivery.invocation, call_id), bool(pool_calls),
                )
                if isinstance(reasoning_issue, str):
                    reasoning_issue = {"code": reasoning_issue.partition(":")[0], "reason": reasoning_issue}
                receipts[call_id] = {
                    "call_id": call_id, "tool": calls[index]["function"]["name"],
                    "status": "ADMITTED" if reasoning_issue is None else "REJECTED",
                    "executed": False, "committed": reasoning_issue is None,
                    **({"local_refs": local_refs, **reasoning_receipt()}
                       if reasoning_issue is None else {
                        "issue": reasoning_issue, "code": reasoning_issue.get("code"),
                    }),
                }
                if reasoning_issue is not None:
                    receipts.update({
                        call["id"]: {
                            "call_id": call["id"], "tool": call["function"]["name"],
                            "status": "SKIPPED", "executed": False, "code": "REASONING_REJECTED",
                        }
                        for call in calls if call["id"] != call_id and not pool_calls
                    })
                    turn = RecordReasoningAction()
                    selected_index = index

            if pool_calls:
                assert execute_pool_batch is not None
                results = execute_pool_batch(pool_calls, revision, delivery.invocation)
                receipts.update({row["call_id"]: row for row in results})

            if pool_calls or reasoning_call is not None:
                for index, call in enumerate(calls):
                    if call["id"] in receipts:
                        native_exchange[index + 2] = tool_result(call["id"], receipts[call["id"]])

            if pool_calls or reasoning_call is not None and len(calls) > 1:
                if pool_calls or reasoning_issue is not None:
                    results = [receipts[call["id"]] for call in calls]
                    record_tool_batch({
                        "role": "diagnosis.general", "invocation": delivery.invocation,
                        "policy": "HOST_ORDERED_POOL_BATCH" if reasoning_call is None else "COGNITION_FIRST",
                        "response_calls": len(calls), "executed": sum(row["executed"] for row in results),
                        "rejected": sum(row["status"] == "REJECTED" for row in results),
                        "skipped": [row for row in results if row["status"] == "SKIPPED"],
                        "results": results,
                    })
            if pool_calls and reasoning_issue is None:
                previous = feedback = admission_feedback = correction = None
                if consecutive_rejections:
                    record_correction({
                        "diagnosis_revision": revision, "consecutive_rejections": 0, "accepted": True,
                    })
                    correction_history.clear()
                    consecutive_rejections = 0
                    repeat_counts.clear()
                continue

            if isinstance(turn, (SubmitReasoningUpdate, ProposeHypotheses, ReviseHypothesis, SubmitClaims)):
                turn = RecordReasoningAction()
            action = turn.action if isinstance(turn, DiagnosisProposal) else turn
            if reasoning_issue is not None or isinstance(action, RecordReasoningAction) and reasoning_call is not None:
                admission_feedback = reasoning_issue
            elif native and isinstance(action, (ConcludeAction, AbstainAction)) and review_native_decision is not None:
                admission_feedback = review_native_decision(
                    action, revision, stop_code, (delivery.invocation, calls[selected_index]["id"]), local_refs,
                )
            elif native and review_native_action is not None:
                admission_feedback = review_native_action(
                    action, revision, stop_code, (delivery.invocation, calls[selected_index]["id"]),
                )
            else:
                admission_feedback = review_turn(turn, revision, stop_code)
            if native_exchange and not (reasoning_call is not None and isinstance(action, RecordReasoningAction)):
                call_id = calls[selected_index]["id"]
                receipt = {
                    "status": "rejected" if admission_feedback is not None else "admitted",
                    "executed": False,
                    "committed": admission_feedback is None,
                    "code": admission_feedback.get("code") if isinstance(admission_feedback, dict) else None,
                    **({"issue": admission_feedback} if admission_feedback is not None else {}),
                }
                native_exchange[selected_index + 2] = tool_result(call_id, receipt)
                if reasoning_call is not None:
                    receipts[call_id] = {
                        **receipt, "call_id": call_id, "tool": calls[selected_index]["function"]["name"],
                        "status": receipt["status"].upper(), "executed": False,
                        **({"issue": admission_feedback} if admission_feedback is not None else {}),
                    }
                    record_tool_batch({
                        "role": "diagnosis.general", "invocation": delivery.invocation,
                        "policy": "COGNITION_FIRST", "response_calls": len(calls),
                        "results": [receipts[call["id"]] for call in calls],
                    })
            if admission_feedback is not None:
                issue = admission_feedback if isinstance(admission_feedback, dict) else {}
                reason = str(issue.get("reason", admission_feedback))
                code = str(issue.get("code", reason.partition(":")[0]))
                admission_feedback = {
                    **issue, "code": code, "reason": reason, "committed": False,
                    "committed_hypothesis_refs": committed_hypothesis_refs(),
                    "resubmission": (
                        "Submit a revised proposal. A permitted read can be proposed on its own."
                        if stop_code is None else "Submit a grounded CONCLUDE or ABSTAIN."
                    ),
                }
                detail: dict[str, JsonValue] = {
                    **issue,
                    "stage": issue.get("stage", "HOST_ADMISSION"), "error_type": code,
                    "field_path": issue.get("field_path", "$"),
                    "constraint": issue.get("constraint", issue.get("constraints", code)),
                    "message": reason[:240], "retryable": issue.get("retryable", True),
                    "hypothesis_ref": issue.get(
                        "hypothesis_ref", issue.get("rejected_hypothesis_refs", issue.get("owner_ref")),
                    ),
                    "value": issue.get("value", issue.get("rejected_fault_targets", issue.get("invalid_refs"))),
                }
                candidate_key = None
                if isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)):
                    candidate_key = dumps(action.request.model_dump(
                        mode="json", include={"device", "operation", "scope", "args", "command"},
                    ), sort_keys=True)
                if isinstance(action, (VerifyOpenAction, VerifyFormalAction, DelegateScopingAction)):
                    candidate_key = dumps(action.model_dump(
                        mode="json", include={"question_ref", "hypothesis_refs", "targets"},
                    ), sort_keys=True)
                if isinstance(action, ConcludeAction):
                    candidate = action
                    candidate_key = dumps({
                        "hypotheses": sorted(candidate.selected_hypotheses),
                        "anchors": sorted(
                            (anchor.hypothesis_ref, anchor.kind, anchor.device, anchor.localization,
                             anchor.evidence_ref, anchor.destination or "")
                            for anchor in candidate.anchors
                        ),
                        "basis": sorted(candidate.causal_adequacy.evidence_refs),
                        "symptoms": sorted(candidate.explained_symptoms),
                        "alternatives": sorted(
                            (row.hypothesis_ref, row.disposition, row.anchor_evidence_ref or "",
                             sorted(row.evidence_refs))
                            for row in candidate.alternatives
                        ),
                        "contradictions": sorted(
                            (row.disposition, sorted(row.finding_refs),
                             sorted(row.evidence_refs))
                            for row in candidate.contradictions
                        ),
                    }, sort_keys=True)
                if stop := reject(
                    revision, (detail,), reason, stop_code, action_kind=action.kind,
                    candidate_key=candidate_key,
                ):
                    return stop
                continue
            if consecutive_rejections:
                record_correction({
                    "diagnosis_revision": revision, "consecutive_rejections": 0,
                    "accepted": True,
                })
                correction = None
                correction_history.clear()
                consecutive_rejections = 0
                repeat_counts.clear()
            previous = turn if isinstance(turn, DiagnosisProposal) else None
            if isinstance(action, ConcludeAction):
                return DiagnosisStop("CONCLUDE", "Host accepted the diagnosis.",
                                     DiagnosisDecision.CONCLUDE)
            if isinstance(action, (VerifyOpenAction, VerifyFormalAction)):
                if verify_hypothesis is None:
                    raise RuntimeError("Verification dispatcher is unavailable")
                feedback = await verify_hypothesis(action)
            elif isinstance(action, ReviseScopeAction):
                feedback = await revise_scope(action.to_scope_expansion_request(
                    request_id=f"scope-req:{pack.case_id}:{revision}",
                    goal_id=f"diagnosis:{pack.case_id}", case_id=pack.case_id,
                    current_scope_ref=pack.investigation_scope.scope_id,
                    base_revision=pack.investigation_scope.revision,
                ))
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
            elif isinstance(action, RecordReasoningAction):
                feedback = None
            elif isinstance(action, AbstainAction):
                return DiagnosisStop(stop_code or "ABSTAIN", action.reason)
            if native_exchange and reasoning_call is None:
                native_exchange[selected_index + 2]["content"] = to_json({
                    "status": "admitted", "executed": True, "committed": True,
                    **action_receipt(action),
                    **({
                        "goal_id": feedback.goal_id, "assignment_ref": feedback.assignment_ref,
                        "status": (
                            "REUSED" if feedback.reused_goal_ref else feedback.execution_outcome
                        ),
                        "executed": not feedback.reused_goal_ref
                        and not feedback.assignment_ref.startswith("unissued:"),
                        "code": feedback.stop_reason,
                    } if isinstance(feedback, VerificationReport) else {}),
                }).decode()
        return DiagnosisStop("SUPERVISOR_TURN_LIMIT", "Supervisor turn limit reached.")
